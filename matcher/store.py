"""照合用フレームの SQLite ストレージ（全文検索とベクトルの一括読み込み）。

全文検索は、正規化した本文を 3-gram に分けて FTS5 に入れる。FTS5 がない
SQLite では LIKE 検索に切り替える。
"""

from __future__ import annotations

import datetime
import re
import sqlite3
import unicodedata
from pathlib import Path

import numpy as np

from pipeline.models import ROOT

from .features import DIM, bytes_to_vec, vec_to_bytes

DEFAULT_DB = ROOT / "work" / "matcher.db"
PENDING_PREFIX = "_pending:"  # どの親のコミュか決まっていないセッションの parent_id

# LIKE では "_" が任意の 1 文字になるので、前方一致は substr で調べる
_IS_PENDING = f"substr(parent_id, 1, {len(PENDING_PREFIX)}) = '{PENDING_PREFIX}'"

# ひらがな・カタカナ（長音を含む）・漢字（々〆〇と拡張領域を含む）・英数以外
_DROP = re.compile(
    r"[^0-9a-z\u3005-\u3007\u3041-\u3096\u309d\u309e\u30a1-\u30fa\u30fc-\u30fe"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]+"
)
_MAX_QUERY_GRAMS = 256  # OCR が長いゴミを返してもクエリが膨らまないようにする

_VEC_COLUMNS = ("bg_vec", "chara_vec", "scene_vec")
_INSERT_COLUMNS = (
    "parent_id", "ep", "ep_title", "seq", "speaker", "text", "text_norm", "grams_text",
    *_VEC_COLUMNS, "thumb_webp", "source_path", "created_at",
)
_INSERT_SQL = (
    f"INSERT INTO frames ({', '.join(_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join('?' * len(_INSERT_COLUMNS))})"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id   TEXT NOT NULL,
    ep          TEXT NOT NULL DEFAULT '',
    ep_title    TEXT NOT NULL DEFAULT '',
    seq         INTEGER NOT NULL DEFAULT 0,
    speaker     TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    text_norm   TEXT NOT NULL DEFAULT '',
    grams_text  TEXT NOT NULL DEFAULT '',
    bg_vec      BLOB,
    chara_vec   BLOB,
    scene_vec   BLOB,
    thumb_webp  BLOB,
    source_path TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_frames_parent_ep ON frames (parent_id, ep);
CREATE INDEX IF NOT EXISTS idx_frames_speaker ON frames (speaker);
"""

_FTS_TABLE = """
CREATE VIRTUAL TABLE IF NOT EXISTS frames_fts USING fts5(
    grams_text, text_norm, speaker, content='frames', content_rowid='id'
)
"""

_TRIGGERS = {
    "frames_ai": """
CREATE TRIGGER IF NOT EXISTS frames_ai AFTER INSERT ON frames BEGIN
    INSERT INTO frames_fts (rowid, grams_text, text_norm, speaker)
    VALUES (new.id, new.grams_text, new.text_norm, new.speaker);
END
""",
    "frames_ad": """
CREATE TRIGGER IF NOT EXISTS frames_ad AFTER DELETE ON frames BEGIN
    INSERT INTO frames_fts (frames_fts, rowid, grams_text, text_norm, speaker)
    VALUES ('delete', old.id, old.grams_text, old.text_norm, old.speaker);
END
""",
    "frames_au": """
CREATE TRIGGER IF NOT EXISTS frames_au AFTER UPDATE ON frames BEGIN
    INSERT INTO frames_fts (frames_fts, rowid, grams_text, text_norm, speaker)
    VALUES ('delete', old.id, old.grams_text, old.text_norm, old.speaker);
    INSERT INTO frames_fts (rowid, grams_text, text_norm, speaker)
    VALUES (new.id, new.grams_text, new.text_norm, new.speaker);
END
""",
}


# ---------------------------------------------------------------- テキスト


def normalize_commu_text(s) -> str:
    """NFKC + 小文字にして、かな・漢字・英数だけを残す。"""
    if s is None:
        return ""
    return _DROP.sub("", unicodedata.normalize("NFKC", str(s)).lower())


def make_grams_list(s, n: int = 3) -> list[str]:
    """正規化した文字列の n-gram。n 文字未満なら全体を 1 個、空なら []。"""
    t = normalize_commu_text(s)
    if not t:
        return []
    if len(t) <= n:
        return [t]
    return [t[i:i + n] for i in range(len(t) - n + 1)]


def _vec_blob(v) -> bytes | None:
    if v is None:
        return None
    blob = bytes(v) if isinstance(v, (bytes, bytearray, memoryview)) else vec_to_bytes(v)
    if len(blob) != DIM * 4:
        raise ValueError(f"特徴ベクトルは {DIM} 次元の float32 が必要です（{len(blob)} バイト）")
    return blob


def _row_values(record: dict) -> tuple:
    """add_frame の引数と同じキーの dict を、INSERT の値の並びにする。"""
    unknown = set(record) - set(_INSERT_COLUMNS) - {"created_at"}
    if unknown:
        raise ValueError(f"未知の項目です: {', '.join(sorted(unknown))}")
    parent_id = str(record.get("parent_id") or "")
    if not parent_id:
        raise ValueError("parent_id は必須です")
    text = str(record.get("text") or "")
    thumb = record.get("thumb_webp")
    return (
        parent_id,
        str(record.get("ep") or ""),
        str(record.get("ep_title") or ""),
        int(record.get("seq") or 0),
        str(record.get("speaker") or ""),
        text,
        normalize_commu_text(text),  # 検索用の列は常に text から作る
        " ".join(make_grams_list(text)),
        *(_vec_blob(record.get(c)) for c in _VEC_COLUMNS),
        None if thumb is None else bytes(thumb),
        str(record.get("source_path") or ""),
        datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    )


# ---------------------------------------------------------------- ストア


class MatcherStore:
    def __init__(self, db_path=DEFAULT_DB, check_same_thread: bool = True):
        """check_same_thread=False にする場合、呼び出し側で排他すること。"""
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=check_same_thread)
        try:
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            with self.conn:
                self.conn.executescript(_SCHEMA)
            self.has_fts5 = self._init_fts()
        except BaseException:
            self.conn.close()
            raise

    def _init_fts(self) -> bool:
        existing = {
            r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        }
        try:
            with self.conn:
                self.conn.execute(_FTS_TABLE)
                self.conn.execute("SELECT rowid FROM frames_fts LIMIT 0")
                for sql in _TRIGGERS.values():
                    self.conn.execute(sql)
                # トリガがなかった間の行は索引にないので作り直す
                if not set(_TRIGGERS) <= existing:
                    self.conn.execute("INSERT INTO frames_fts (frames_fts) VALUES ('rebuild')")
            return True
        except sqlite3.OperationalError as e:
            if "fts5" not in str(e).lower():
                raise
            # FTS5 のある環境で作った DB でも書き込めるようにする
            with self.conn:
                for name in _TRIGGERS:
                    self.conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            return False

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "MatcherStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- 書き込み

    def add_frame(
        self, parent_id, ep="", ep_title="", seq: int | None = 0, speaker="", text="",
        bg_vec=None, chara_vec=None, scene_vec=None, thumb_webp=None, source_path="",
    ) -> int:
        """1 フレームを登録して id を返す。seq=None は同じ親・話の最大値 + 1 を採番する。"""
        values = list(_row_values(dict(
            parent_id=parent_id, ep=ep, ep_title=ep_title, seq=seq, speaker=speaker, text=text,
            bg_vec=bg_vec, chara_vec=chara_vec, scene_vec=scene_vec,
            thumb_webp=thumb_webp, source_path=source_path,
        )))
        with self.conn:
            if seq is None:
                # 採番と INSERT の間に他の接続が書けないよう、先に書き込みロックを取る
                self.conn.execute("BEGIN IMMEDIATE")
                values[_INSERT_COLUMNS.index("seq")] = self.conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 FROM frames WHERE parent_id = ? AND ep = ?",
                    values[:2],  # parent_id, ep
                ).fetchone()[0]
            return self.conn.execute(_INSERT_SQL, values).lastrowid

    def add_frames_bulk(self, records: list[dict]) -> int:
        """1 トランザクションで登録する。1 件でも不正なら全件登録しない。"""
        with self.conn:
            cur = self.conn.executemany(_INSERT_SQL, (_row_values(r) for r in records))
            return max(cur.rowcount, 0)

    def delete_by_parent(self, parent_id, ep=None) -> int:
        """ep=None は親の全話、ep="" は話が不明のフレームだけを消す。"""
        sql, args = "DELETE FROM frames WHERE parent_id = ?", [parent_id]
        if ep is not None:
            sql += " AND ep = ?"
            args.append(ep)
        with self.conn:
            return self.conn.execute(sql, args).rowcount

    def reassign_parent(self, old_parent_id: str, new_parent_id: str, ep: str = "",
                        ep_title: str = "") -> int:
        """old_parent_id の全フレームを別の親・話に付け替え、件数を返す。

        ep は指定値で上書きする。ep_title は空なら元の値を残す。seq は変えない。
        """
        if not new_parent_id:
            raise ValueError("new_parent_id は必須です")
        title = str(ep_title or "")
        with self.conn:
            return self.conn.execute(
                "UPDATE frames SET parent_id = ?, ep = ?, "
                "ep_title = CASE WHEN ? != '' THEN ? ELSE ep_title END WHERE parent_id = ?",
                (str(new_parent_id), str(ep or ""), title, title, old_parent_id),
            ).rowcount

    def update_frame(self, frame_id: int, parent_id=None, ep=None, ep_title=None,
                     speaker=None, text=None) -> bool:
        """指定した項目だけを更新する（None は変更しない）。対象がなければ False。"""
        if parent_id is not None and not str(parent_id):
            raise ValueError("parent_id は空にできません")
        fields = {
            name: str(value)
            for name, value in (("parent_id", parent_id), ("ep", ep), ("ep_title", ep_title),
                                ("speaker", speaker), ("text", text))
            if value is not None
        }
        if "text" in fields:  # 検索用の列も作り直す（FTS5 はトリガが追従する）
            fields["text_norm"] = normalize_commu_text(fields["text"])
            fields["grams_text"] = " ".join(make_grams_list(fields["text"]))
        if not fields:
            row = self.conn.execute("SELECT 1 FROM frames WHERE id = ?", (int(frame_id),))
            return row.fetchone() is not None
        sql = f"UPDATE frames SET {', '.join(f'{name} = ?' for name in fields)} WHERE id = ?"
        with self.conn:
            return self.conn.execute(sql, (*fields.values(), int(frame_id))).rowcount > 0

    def delete_frame(self, frame_id: int) -> bool:
        with self.conn:
            cur = self.conn.execute("DELETE FROM frames WHERE id = ?", (int(frame_id),))
            return cur.rowcount > 0

    # ---- 読み込み

    def search_frames(self, parent_id: str = "", q: str = "", limit: int = 50,
                      offset: int = 0, include_pending: bool = False) -> dict:
        """一覧表示用。新しい順の {total, items}。total は limit/offset を掛ける前の件数。

        q は台詞・話者・parent_id・話タイトルの部分一致（英字の大小は区別しない）。
        """
        where, args = [], []
        if not include_pending:
            where.append(f"NOT ({_IS_PENDING})")
        if parent_id:
            where.append("parent_id = ?")
            args.append(parent_id)
        if q:
            # LIKE と違い、instr は % や _ をそのまま文字として扱う
            columns = ("text", "speaker", "parent_id", "ep_title")
            where.append("(" + " OR ".join(f"instr(lower({c}), lower(?))" for c in columns) + ")")
            args.extend([q] * len(columns))
        condition = f" WHERE {' AND '.join(where)}" if where else ""
        total = self.conn.execute(f"SELECT COUNT(*) FROM frames{condition}", args).fetchone()[0]
        visual = " OR ".join(f"{c} IS NOT NULL" for c in _VEC_COLUMNS)
        rows = self.conn.execute(
            "SELECT id, parent_id, ep, ep_title, seq, speaker, text, "
            f"({visual}) AS has_visual, created_at FROM frames{condition} "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            [*args, max(int(limit), 0), max(int(offset), 0)],
        )
        return {
            "total": total,
            "items": [{**dict(r), "has_visual": bool(r["has_visual"])} for r in rows],
        }

    def list_frames(self, parent_id: str, ep: str | None = None, limit: int = 100) -> list[dict]:
        """親（と話）のフレームを seq, id 順で返す。ep=None は全話。"""
        sql = ("SELECT id, parent_id, ep, ep_title, seq, speaker, text, created_at "
               "FROM frames WHERE parent_id = ?")
        args: list = [parent_id]
        if ep is not None:
            sql += " AND ep = ?"
            args.append(ep)
        sql += " ORDER BY seq, id LIMIT ?"
        args.append(max(int(limit), 0))
        return [dict(r) for r in self.conn.execute(sql, args)]

    def list_pending_sessions(self) -> list[dict]:
        """未分類セッションを新しい順（最後に登録された順）に返す。"""
        rows = self.conn.execute(
            "SELECT id, parent_id, ep_title, speaker, created_at FROM frames "
            f"WHERE {_IS_PENDING} ORDER BY seq, id"
        ).fetchall()
        groups: dict[str, list] = {}
        for row in rows:
            groups.setdefault(row["parent_id"], []).append(row)

        sessions = []
        for parent_id, frames in sorted(
            groups.items(), key=lambda kv: max(r["id"] for r in kv[1]), reverse=True
        ):
            ids = [r["id"] for r in frames]
            last = len(ids) - 1
            samples = dict.fromkeys(ids[round(last * i / 3)] for i in range(4))
            sessions.append({
                "parent_id": parent_id,
                "session_id": parent_id[len(PENDING_PREFIX):],
                "count": len(ids),
                "first_frame_id": ids[0],
                "last_frame_id": ids[-1],
                "sample_frame_ids": list(samples),
                "ep_title_guess": next((r["ep_title"] for r in frames if r["ep_title"]), ""),
                "speakers": list(dict.fromkeys(r["speaker"] for r in frames if r["speaker"])),
                "created_at": min(r["created_at"] for r in frames),
            })
        return sessions

    def get_frame(self, frame_id) -> dict | None:
        """1 フレームの全列。ベクトルは ndarray（なければ None）。"""
        row = self.conn.execute("SELECT * FROM frames WHERE id = ?", (int(frame_id),)).fetchone()
        if row is None:
            return None
        frame = dict(row)
        for c in _VEC_COLUMNS:
            if frame[c] is not None:
                frame[c] = bytes_to_vec(frame[c])
        return frame

    def get_thumbnail(self, frame_id) -> bytes | None:
        row = self.conn.execute(
            "SELECT thumb_webp FROM frames WHERE id = ?", (int(frame_id),)
        ).fetchone()
        return None if row is None else row[0]

    def stats(self) -> dict:
        """parents の内訳は ID の種別コード（p/s はカード、ev/sc はシナリオ）で分ける。"""
        row = self.conn.execute("""
            SELECT
                COUNT(*) AS frames,
                COUNT(DISTINCT parent_id) AS parents,
                COUNT(DISTINCT CASE WHEN parent_id LIKE 'p:%' OR parent_id LIKE 's:%'
                                    THEN parent_id END) AS cards,
                COUNT(DISTINCT CASE WHEN parent_id LIKE 'ev:%' OR parent_id LIKE 'sc:%'
                                    THEN parent_id END) AS scenarios,
                COUNT(CASE WHEN bg_vec IS NOT NULL OR chara_vec IS NOT NULL
                                OR scene_vec IS NOT NULL THEN 1 END) AS with_visual,
                COUNT(CASE WHEN text_norm != '' THEN 1 END) AS with_text
            FROM frames
        """).fetchone()
        result = dict(row)
        result["episodes"] = self.conn.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT parent_id, ep FROM frames WHERE ep != '')"
        ).fetchone()[0]
        pending = self.conn.execute(
            f"SELECT COUNT(DISTINCT parent_id), COUNT(*) FROM frames WHERE {_IS_PENDING}"
        ).fetchone()
        result["pending_sessions"], result["pending_frames"] = pending[0], pending[1]
        return result

    def load_search_cache(self) -> dict:
        """全フレームのメタ情報と特徴行列を読む。

        meta[i]・ids[i]・各行列の i 行目は同じフレーム。ベクトルがない行はゼロで、
        has_bg などの bool 配列で区別できる。
        """
        meta_columns = ("id", "parent_id", "ep", "ep_title", "seq", "speaker", "text", "text_norm")
        sql = f"SELECT {', '.join(meta_columns + _VEC_COLUMNS)} FROM frames ORDER BY id"
        # 件数の確認と読み込みの間に他の接続が書いてもずれないよう、行を先に取り切る
        rows = self.conn.execute(sql).fetchall()
        n = len(rows)
        cache: dict = {
            "ids": np.array([r["id"] for r in rows], dtype=np.int64),
            "meta": [{c: r[c] for c in meta_columns} for r in rows],
        }
        for column in _VEC_COLUMNS:
            name = column.removesuffix("_vec")
            matrix = np.zeros((n, DIM), dtype=np.float32)
            present = np.zeros(n, dtype=bool)
            for i, r in enumerate(rows):
                if r[column] is not None:
                    matrix[i] = bytes_to_vec(r[column])
                    present[i] = True
            cache[f"{name}_matrix"] = matrix
            cache[f"has_{name}"] = present
        return cache

    def fts_candidates(self, query_text, limit=200) -> list[int]:
        """本文の 3-gram が 1 つ以上一致する frame_id を、一致の強い順に返す。

        正規化後 3 文字未満のクエリは部分一致で探す。
        """
        query = normalize_commu_text(query_text)
        limit = int(limit)
        if not query or limit <= 0:
            return []
        grams = list(dict.fromkeys(make_grams_list(query)))[:_MAX_QUERY_GRAMS]

        if len(query) >= 3 and self.has_fts5:
            match = "grams_text : (" + " OR ".join(f'"{g}"' for g in grams) + ")"
            sql = "SELECT rowid FROM frames_fts WHERE frames_fts MATCH ? ORDER BY rank LIMIT ?"
            return [r[0] for r in self.conn.execute(sql, (match, limit))]

        # 正規化後の文字列に % や _ は残らないので、LIKE のエスケープは不要
        score = " + ".join(["(text_norm LIKE ?)"] * len(grams))
        sql = (
            f"SELECT id FROM (SELECT id, {score} AS score FROM frames) "
            "WHERE score > 0 ORDER BY score DESC, id LIMIT ?"
        )
        args = [f"%{g}%" for g in grams] + [limit]
        return [r[0] for r in self.conn.execute(sql, args)]
