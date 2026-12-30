"""照合 DB への正解フレーム登録。

使い方:
  python -m matcher.ingest images --parent-id ID [--ep ep01] [--replace] [--no-ocr] PATH...
  python -m matcher.ingest jsonl records.jsonl
  python -m matcher.ingest stats
  python -m matcher.ingest delete --parent-id ID [--ep ep01]

jsonl は 1 行 1 フレーム。parent_id 以外は省略できる（本文か画像のどちらかは必要）。
image_path の相対パスは jsonl ファイルのあるフォルダが基準。
  {"parent_id": "...", "ep": "ep01", "ep_title": "...", "seq": 1,
   "speaker": "櫻木真乃", "text": "...", "image_path": "shots/001.png"}

全体の共通指定: --db PATH（サブコマンドの後ろに書く）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from PIL import Image

from .features import FeatureExtractor, VisualFeatureExtractor
from .layout import make_thumbnail_webp
from .ocr import OcrBackend, extract_text_and_speaker, get_ocr_backend
from .search import CatalogLookup
from .store import DEFAULT_DB, MatcherStore

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
_JSONL_KEYS = {"parent_id", "ep", "ep_title", "seq", "speaker", "text", "image_path"}


class IngestError(ValueError):
    """入力の誤り。DB は変更していない。"""


# ---------------------------------------------------------------- 補助


def _natural_key(path: Path):
    """shot2 が shot10 より前になる並び順。"""
    return [(1, int(p), "") if p.isdecimal() else (0, 0, p)
            for p in re.split(r"(\d+)", path.name.lower())]


def collect_images(paths) -> list[Path]:
    """ファイルは指定順、フォルダは中の画像を名前順（数字は数値順）に並べる。"""
    found: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            inside = [p for p in path.iterdir()
                      if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
            if not inside:
                raise IngestError(f"画像がないフォルダです: {path}")
            found += sorted(inside, key=_natural_key)
        elif path.is_file():
            if path.suffix.lower() not in IMAGE_SUFFIXES:
                raise IngestError(f"対応していない形式です: {path}")
            found.append(path)
        else:
            raise IngestError(f"ファイルがありません: {path}")
    return found


def _check_parent(catalog: CatalogLookup, parent_id: str, allow_unknown: bool) -> None:
    if not parent_id:
        raise IngestError("parent_id は必須です")
    if not allow_unknown and not catalog.has(parent_id):
        raise IngestError(
            f"カタログにない ID です: {parent_id}（登録するには --allow-unknown-id）"
        )


def _image_fields(path: Path, extractor: FeatureExtractor, backend: OcrBackend | None) -> dict:
    """画像から特徴・サムネイル（backend があれば話者名と本文も）を作る。"""
    with Image.open(path) as opened:
        image = opened.convert("RGB")
    features = extractor.extract_all(image)
    fields = {
        "bg_vec": features["bg"],
        "chara_vec": features["chara"],
        "scene_vec": features["scene"],
        "thumb_webp": make_thumbnail_webp(image),
        "source_path": str(path.resolve()),
    }
    if backend is not None:
        read = extract_text_and_speaker(features["regions"], backend)
        fields.update(speaker=read["speaker"], text=read["text"])
    return fields


def _last_seq(store: MatcherStore, parent_id: str, ep: str) -> int:
    row = store.conn.execute(
        "SELECT MAX(seq) FROM frames WHERE parent_id = ? AND ep = ?", (parent_id, ep)
    ).fetchone()
    return row[0] or 0


# ---------------------------------------------------------------- 投入


def ingest_images(
    store: MatcherStore,
    paths,
    parent_id: str,
    ep: str = "",
    ep_title: str = "",
    ocr: bool = True,
    replace: bool = False,
    allow_unknown_id: bool = False,
    catalog: CatalogLookup | None = None,
    extractor: FeatureExtractor | None = None,
    ocr_backend: OcrBackend | None = None,
    progress=print,
) -> dict:
    """画像を 1 フレームずつ登録する。戻り値は {added, deleted, failed, with_text}。

    replace は同じ parent_id と ep のフレームを入れ替える（ep="" は話が不明の分だけ）。
    読めない画像があるとき、replace なら何も変更せず、そうでなければ飛ばして続ける。
    """
    catalog = catalog or CatalogLookup()
    extractor = extractor or VisualFeatureExtractor()
    _check_parent(catalog, parent_id, allow_unknown_id)
    files = collect_images(paths)

    backend = None
    if ocr:
        backend = ocr_backend or get_ocr_backend()
        if backend.name == "null":
            progress("警告: OCR エンジンがないため、本文と話者名は空で登録します")
            backend = None

    known = catalog.episode(parent_id, ep)
    if ep and catalog.has(parent_id) and not known["label"] and not known["title"]:
        progress(f"注意: episodes.yaml にない話です: {parent_id} {ep}")
    ep_title = ep_title or known["title"]

    seq = 0 if replace else _last_seq(store, parent_id, ep)
    records, failed = [], []
    for number, path in enumerate(files, 1):
        try:
            fields = _image_fields(path, extractor, backend)
        except (OSError, ValueError, Image.DecompressionBombError) as e:
            failed.append(str(path))
            progress(f"[{number}/{len(files)}] 失敗: {path.name}: {e}")
            continue
        seq += 1
        records.append(dict(parent_id=parent_id, ep=ep, ep_title=ep_title, seq=seq, **fields))
        read = fields.get("text", "").replace("\n", " ")
        note = f"{fields.get('speaker') or '-'}「{read[:30]}」" if backend else "視覚特徴のみ"
        progress(f"[{number}/{len(files)}] {path.name}: {note}")

    if replace and failed:
        raise IngestError(f"{len(failed)} 件を読めないため、入れ替えを中止しました")
    deleted = store.delete_by_parent(parent_id, ep=ep) if replace and records else 0
    added = store.add_frames_bulk(records) if records else 0
    return {
        "added": added,
        "deleted": deleted,
        "failed": failed,
        "with_text": sum(1 for r in records if r.get("text")),
    }


def ingest_jsonl(
    store: MatcherStore,
    jsonl_path,
    allow_unknown_id: bool = False,
    catalog: CatalogLookup | None = None,
    extractor: FeatureExtractor | None = None,
    progress=print,
) -> dict:
    """JSONL を一括登録する。1 行でも不正なら全件登録しない。"""
    catalog = catalog or CatalogLookup()
    extractor = extractor or VisualFeatureExtractor()
    jsonl_path = Path(jsonl_path)
    try:
        lines = jsonl_path.read_text(encoding="utf-8-sig").split("\n")
    except (OSError, UnicodeError) as e:
        raise IngestError(f"JSONL を読めません: {e}") from e

    rows = [(number, line) for number, line in enumerate(lines, 1) if line.strip()]
    records, errors = [], []
    for count, (number, line) in enumerate(rows, 1):
        try:
            item = json.loads(line)
            if not isinstance(item, dict):
                raise IngestError("オブジェクトではありません")
            unknown = set(item) - _JSONL_KEYS
            if unknown:
                raise IngestError(f"未知の項目です: {', '.join(sorted(unknown))}")
            parent_id = str(item.get("parent_id") or "")
            _check_parent(catalog, parent_id, allow_unknown_id)
            ep = str(item.get("ep") or "")
            record = {
                "parent_id": parent_id,
                "ep": ep,
                "ep_title": str(item.get("ep_title") or catalog.episode(parent_id, ep)["title"]),
                "seq": int(item.get("seq") or 0),
                "speaker": str(item.get("speaker") or ""),
                "text": str(item.get("text") or ""),
            }
            if item.get("image_path"):
                path = jsonl_path.parent / str(item["image_path"])  # 絶対パスはそのまま
                record.update(_image_fields(path, extractor, None))
            elif not record["text"]:
                raise IngestError("text か image_path が必要です")
            records.append(record)
        except (OSError, ValueError, TypeError, Image.DecompressionBombError) as e:
            errors.append(f"{number} 行目: {e}")
        if count % 100 == 0 or count == len(rows):
            progress(f"[{count}/{len(rows)}] 確認済み（エラー {len(errors)} 件）")

    if errors:
        shown = "\n".join(errors[:20])
        raise IngestError(f"{len(errors)} 行にエラーがあるため登録しません\n{shown}")
    added = store.add_frames_bulk(records) if records else 0
    return {
        "added": added,
        "with_image": sum(1 for r in records if "bg_vec" in r),
        "with_text": sum(1 for r in records if r["text"]),
    }


# ---------------------------------------------------------------- CLI


def format_stats(stats: dict) -> str:
    return (
        f"フレーム {stats['frames']}（視覚特徴あり {stats['with_visual']} / 本文あり {stats['with_text']}）\n"
        f"カード {stats['cards']} / シナリオ {stats['scenarios']} / 親 ID 計 {stats['parents']}"
        f" / 話 {stats['episodes']}"
    )


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=str(DEFAULT_DB))
    ap = argparse.ArgumentParser(prog="python -m matcher.ingest", description="照合 DB への登録")
    sub = ap.add_subparsers(dest="command", required=True)

    images = sub.add_parser("images", parents=[common], help="スクリーンショットを登録")
    images.add_argument("paths", nargs="+", help="画像ファイルまたはフォルダ")
    images.add_argument("--parent-id", required=True)
    images.add_argument("--ep", default="", help="例: ep01")
    images.add_argument("--ep-title", default="", help="省略時は episodes.yaml から補う")
    images.add_argument("--ocr", action=argparse.BooleanOptionalAction, default=True)
    images.add_argument("--replace", action="store_true", help="同じ親・話の登録を入れ替える")
    images.add_argument("--allow-unknown-id", action="store_true")

    jsonl = sub.add_parser("jsonl", parents=[common], help="JSONL を一括登録")
    jsonl.add_argument("file")
    jsonl.add_argument("--allow-unknown-id", action="store_true")

    sub.add_parser("stats", parents=[common], help="DB の統計")

    delete = sub.add_parser("delete", parents=[common], help="登録を削除")
    delete.add_argument("--parent-id", required=True)
    delete.add_argument("--ep", help="省略すると、その親の全話を削除")
    return ap


def main(argv=None) -> int:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
    ap = _parser()
    a = ap.parse_args(argv)
    if a.command in ("stats", "delete") and not Path(a.db).is_file():
        ap.error(f"DB がありません: {a.db}")

    try:
        with MatcherStore(a.db) as store:
            if a.command == "images":
                s = ingest_images(
                    store, a.paths, a.parent_id, ep=a.ep, ep_title=a.ep_title, ocr=a.ocr,
                    replace=a.replace, allow_unknown_id=a.allow_unknown_id,
                )
                print(f"登録 {s['added']}件（本文あり {s['with_text']}件） / 削除 {s['deleted']}件 / "
                      f"失敗 {len(s['failed'])}件")
                if s["failed"]:
                    return 1
            elif a.command == "jsonl":
                s = ingest_jsonl(store, a.file, allow_unknown_id=a.allow_unknown_id)
                print(f"登録 {s['added']}件（画像あり {s['with_image']}件 / 本文あり {s['with_text']}件）")
            elif a.command == "delete":
                print(f"削除 {store.delete_by_parent(a.parent_id, ep=a.ep)}件")
            print(format_stats(store.stats()))
    except IngestError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
