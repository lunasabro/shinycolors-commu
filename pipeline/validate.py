"""正本 YAML・スプライト・公開 JSON をまとめて検証する。

使い方:
  python -m pipeline.validate [--skip-data-json] [--strict] [--root DIR]

エラーが1件でもあれば終了コード 1。警告だけなら 0（--strict では 1）。
ファイルは書き換えない。
"""
import argparse
import collections
import datetime
import re
import sys
import unicodedata
from pathlib import Path

from .build_site_data import CARD_KINDS, COLS, SCENARIO_KINDS
from .fetch_episodes import STATE_FILE, STATE_STATUSES
from .models import ROOT, image_of, load_json, load_yaml, split_tags
from .sync_catalog import EXCLUDED_FILE

MASTER_KEYS = {"units": dict, "idol_colors": dict, "unit_logos": dict, "collections": list, "kinds": dict}
RARITIES = ("UR", "SSR", "SR", "R")
NO_RARITY_TAGS = ["七草はづき"]  # はづきのサポートカードだけはレアリティがない（空文字）
# (NFKC 後の文字列に対する正規表現, 正しい表記)
KNOWN_VARIANTS = ((re.compile(r"W\.I\.N\.G(?!\.)"), "W.I.N.G."),)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def check_row_drop(prev_count, new_count, max_drop_ratio=0.05):
    """行数が前回から max_drop_ratio を超えて減っていればエラー文、問題なければ None。"""
    if prev_count <= 0 or (prev_count - new_count) / prev_count <= max_drop_ratio:
        return None
    return (f"行数が急減しています: {prev_count} → {new_count}"
            f"（{(prev_count - new_count) / prev_count:.1%} 減、許容 {max_drop_ratio:.0%}）")


def _is_int(v):
    return type(v) is int  # bool は弾く


def _is_text(v):
    return isinstance(v, str) and bool(v.strip())


def _is_date(v):
    """YYYY-MM-DD の実在する日付か（YAML が date にした値も可）。"""
    if type(v) is datetime.date:
        return True
    if not isinstance(v, str) or not _DATE.fullmatch(v):
        return False
    try:
        datetime.date.fromisoformat(v)
    except ValueError:
        return False
    return True


class _Checker:
    def __init__(self, root):
        self.root = Path(root)
        self.errors = []
        self.warnings = []

    def error(self, message):
        self.errors.append(message)

    def warn(self, message):
        self.warnings.append(message)

    def load(self, relative, loader=load_yaml, required=True):
        """読めなければエラーを記録して None。任意のファイルは、ないだけなら何も記録しない。"""
        path = self.root / relative
        if not path.is_file():
            if required:
                self.error(f"{relative}: ファイルがありません")
            return None
        try:
            obj = loader(path)
        except Exception as e:  # 壊れた YAML / JSON、文字コード違いなど
            self.error(f"{relative}: 読み込めません（{type(e).__name__}: {e}）")
            return None
        if obj is None:
            self.error(f"{relative}: 中身が空です")
        return obj

    # ---- master.yaml -------------------------------------------------------
    def master(self):
        """型の正しいキーだけを持つ dict を返す。"""
        name = "data/master.yaml"
        master = self.load(name)
        if master is None:
            return {}
        if not isinstance(master, dict):
            self.error(f"{name}: 最上位はマッピングにしてください")
            return {}

        valid = {}
        for key, kind in MASTER_KEYS.items():
            if key not in master:
                self.error(f"{name}: 必須キー {key} がありません")
            elif not isinstance(master[key], kind):
                self.error(f"{name}: {key} は {kind.__name__} にしてください")
            else:
                valid[key] = master[key]
        # pipeline が使うキー
        for key, kind in (("gacha_to_coll", dict), ("brilliant_only_colls", list)):
            if not isinstance(master.get(key), kind):
                self.error(f"{name}: {key}（{kind.__name__}）がありません")

        for unit, members in valid.get("units", {}).items():
            if not isinstance(members, list) or not all(_is_text(m) for m in members):
                self.error(f"{name}: units.{unit} はアイドル名のリストにしてください")
            if "unit_logos" in valid and unit not in valid["unit_logos"]:
                self.error(f"{name}: unit_logos に {unit} がありません")
        for unit, logo in valid.get("unit_logos", {}).items():
            if not isinstance(logo, dict) or not _is_text(logo.get("file")) \
                    or not isinstance(logo.get("aspect"), (int, float)):
                self.error(f"{name}: unit_logos.{unit} には file と aspect が必要です")
            elif not (self.root / "assets" / "logos" / f"{logo['file']}.webp").is_file():
                self.error(f"{name}: ロゴがありません: assets/logos/{logo['file']}.webp（{unit}）")
        return valid

    # ---- cards.yaml / scenarios.yaml ---------------------------------------
    def records(self, name, master, is_card):
        """(読み込めた項目のリスト, 読み込めたか) を返す。"""
        items = self.load(name)
        if items is None:
            return [], False
        if not isinstance(items, list) or not items:
            self.error(f"{name}: 空でないリストにしてください")
            return [], False

        allowed_kinds = CARD_KINDS if is_card else SCENARIO_KINDS
        out = []
        for n, x in enumerate(items, 1):
            if not isinstance(x, dict):
                self.error(f"{name} の{n}件目: マッピングではありません: {x!r}")
                continue
            out.append(x)
            where = f"{name} の{n}件目（{x.get('id')}）"

            for key in ("id", "kind", "name"):
                if not _is_text(x.get(key)):
                    self.error(f"{where}: {key} は空でない文字列にしてください: {x.get(key)!r}")
            tags = x.get("tags")
            if not isinstance(tags, list) or not tags or not all(_is_text(t) for t in tags):
                self.error(f"{where}: tags は空でない文字列のリストにしてください: {tags!r}")
            if not _is_date(x.get("date")):
                self.error(f"{where}: date は YYYY-MM-DD の実在する日付にしてください: {x.get('date')!r}")

            kind = x.get("kind")
            if _is_text(kind):
                if "kinds" in master and kind not in master["kinds"]:
                    self.error(f"{where}: kind が master.yaml の kinds にありません: {kind}")
                elif kind not in allowed_kinds:
                    self.error(f"{where}: このファイルに置けない kind です: {kind}")
            no_rarity = x.get("rarity") == "" and tags == NO_RARITY_TAGS
            if is_card and x.get("rarity") not in RARITIES and not no_rarity:
                self.error(f"{where}: rarity は {'/'.join(RARITIES)} のどれかにしてください: {x.get('rarity')!r}")
            self.colls(where, x.get("coll"), master)

            for key in ("id", "name"):
                text = unicodedata.normalize("NFKC", str(x.get(key, "")))
                for pattern, correct in KNOWN_VARIANTS:
                    if pattern.search(text):
                        self.error(f"{where}: {key} に表記揺れがあります（正しくは {correct}）: {x.get(key)}")
        return out, True

    def colls(self, where, value, master):
        if value is None or "collections" not in master:
            return
        if not isinstance(value, (str, list)):
            self.error(f"{where}: coll はリストにしてください: {value!r}")
            return
        for c in split_tags(value):
            if c not in master["collections"]:
                self.error(f"{where}: coll が master.yaml の collections にありません: {c}")

    # ---- curation.yaml -----------------------------------------------------
    def curation(self, ids, master):
        name = "data/curation.yaml"
        if not (self.root / name).is_file():
            self.error(f"{name}: ファイルがありません")
            return {}
        try:
            curation = load_yaml(self.root / name, {})
        except Exception as e:
            self.error(f"{name}: 読み込めません（{type(e).__name__}: {e}）")
            return {}
        if not isinstance(curation, dict):
            self.error(f"{name}: 最上位はマッピングにしてください")
            return {}

        for key, value in curation.items():
            if ids is not None and key not in ids:
                self.error(f"{name}: 対応する行がない id です: {key}")
            if value is None:
                continue
            if not isinstance(value, dict):
                self.error(f"{name}: {key} の値はマッピングにしてください: {value!r}")
                continue
            if "must" in value and not (_is_int(value["must"]) and 1 <= value["must"] <= 5):
                self.error(f"{name}: {key} の must は 1〜5 の整数にしてください: {value['must']!r}")
            self.colls(f"{name}: {key}", value.get("coll_override"), master)
        return curation

    # ---- episodes.yaml -----------------------------------------------------
    def episodes(self, ids):
        """任意のファイル。ないか空なら {}。"""
        name = "data/episodes.yaml"
        try:
            episodes = load_yaml(self.root / name, {})
        except Exception as e:
            self.error(f"{name}: 読み込めません（{type(e).__name__}: {e}）")
            return {}
        if not isinstance(episodes, dict):
            self.error(f"{name}: 最上位はマッピングにしてください")
            return {}

        for key, entry in episodes.items():
            if ids is not None and key not in ids:
                self.error(f"{name}: 対応する行がない id です: {key}")
            items = entry.get("episodes") if isinstance(entry, dict) else None
            if not isinstance(items, list) or not items:
                self.error(f"{name}: {key} の episodes は空でないリストにしてください")
                continue
            seen = set()
            for n, e in enumerate(items, 1):
                where = f"{name}: {key} の{n}話目"
                if not isinstance(e, dict):
                    self.error(f"{where}: マッピングではありません: {e!r}")
                    continue
                if not _is_text(e.get("ep")):
                    self.error(f"{where}: ep は空でない文字列にしてください: {e.get('ep')!r}")
                elif e["ep"] in seen:
                    self.error(f"{where}: ep が重複しています: {e['ep']}")
                else:
                    seen.add(e["ep"])
                if not isinstance(e.get("label"), str):
                    self.error(f"{where}: label は文字列にしてください: {e.get('label')!r}")
                if not _is_text(e.get("title")):
                    self.error(f"{where}: title は空でない文字列にしてください: {e.get('title')!r}")
        return episodes

    # ---- excluded_cards.yaml / episodes_state.yaml ------------------------
    def excluded_cards(self):
        """任意のファイル。"""
        name = f"data/{EXCLUDED_FILE}"
        items = self.load(name, required=False)
        if items is None:
            return
        if not isinstance(items, list):
            self.error(f"{name}: 最上位はリストにしてください")
            return
        for n, x in enumerate(items, 1):
            where = f"{name} の{n}件目"
            if not isinstance(x, dict):
                self.error(f"{where}: マッピングではありません: {x!r}")
                continue
            for key in ("kind", "idol", "name", "date"):
                if not _is_text(x.get(key)):
                    self.error(f"{where}: {key} は空でない文字列にしてください: {x.get(key)!r}")

    def episodes_state(self):
        """任意のファイル。"""
        name = f"data/{STATE_FILE}"
        state = self.load(name, required=False)
        if state is None:
            return
        if not isinstance(state, dict):
            self.error(f"{name}: 最上位はマッピングにしてください")
            return
        for key, value in state.items():
            where = f"{name}: {key}"
            if not isinstance(value, dict):
                self.error(f"{where} の値はマッピングにしてください: {value!r}")
                continue
            if value.get("status") not in STATE_STATUSES:
                self.error(f"{where} の status は {'/'.join(STATE_STATUSES)} のどれかにしてください: "
                           f"{value.get('status')!r}")
            if not _is_date(value.get("checked")):
                self.error(f"{where} の checked は YYYY-MM-DD の実在する日付にしてください: {value.get('checked')!r}")

    # ---- sprites -----------------------------------------------------------
    def registry(self):
        """使える registry（sheets・images・cols）か None を返す。"""
        name = "sprites/registry.json"
        registry = self.load(name, load_json)
        if registry is None:
            return None
        if not (isinstance(registry, dict) and isinstance(registry.get("sheets"), dict)
                and isinstance(registry.get("images"), dict)
                and _is_int(registry.get("cols")) and registry["cols"] > 0):
            self.error(f"{name}: sheets・images・cols（正の整数）が必要です")
            return None
        tile = registry.get("tile")
        if not (isinstance(tile, list) and len(tile) == 2 and all(_is_int(v) and v > 0 for v in tile)):
            self.error(f"{name}: tile が不正です: {tile!r}")

        sheets_dir = self.root / "sprites" / "sheets"
        for sheet, rows in registry["sheets"].items():
            if not _is_int(rows) or rows <= 0:
                self.error(f"{name}: sheets.{sheet} の行数が不正です: {rows!r}")
            if not (sheets_dir / f"{sheet}.webp").is_file():
                self.error(f"{name}: シート画像がありません: sprites/sheets/{sheet}.webp")
        for path in sorted(sheets_dir.glob("*.webp")):
            if path.stem not in registry["sheets"]:
                self.warn(f"{name}: 登録されていないシート画像があります: sprites/sheets/{path.name}")
        for url, ref in registry["images"].items():
            if not self.valid_ref(ref, registry):
                self.error(f"{name}: 画像がシートの範囲外か形式が不正です: {url} → {ref!r}")
        return registry

    @staticmethod
    def valid_ref(ref, registry):
        """[シート名, 番号] がシートの範囲内か。"""
        if not (isinstance(ref, list) and len(ref) == 2 and isinstance(ref[0], str) and _is_int(ref[1])):
            return False
        rows = registry["sheets"].get(ref[0])
        return _is_int(rows) and 0 <= ref[1] < rows * registry["cols"]

    def image_urls(self, scenarios, curation, registry):
        """手で指定した画像 URL が未登録なら警告する（カードの link は登録前でも普通）。"""
        urls = [(x.get("id"), x.get("image_url")) for x in scenarios]
        urls += [(k, v.get("image_url")) for k, v in curation.items() if isinstance(v, dict)]
        for item_id, url in urls:
            if url and image_of(registry["images"], url) is None:
                self.warn(f"registry.json にない画像 URL: {item_id}: {url}")

    # ---- data.json ---------------------------------------------------------
    def data_json(self, ids, expected_rows, registry, has_episodes):
        name = "data.json"
        data = self.load(name, load_json, required=False)
        if data is None:
            return
        if not (isinstance(data, dict) and isinstance(data.get("cols"), list)
                and isinstance(data.get("rows"), list)):
            self.error(f"{name}: cols と rows のリストが必要です")
            return
        cols, rows = data["cols"], data["rows"]
        missing = [c for c in COLS if c not in cols]
        # エピソードが1件もないうちは、episodes 列を足す前に作った data.json も通す
        if not has_episodes and "episodes" in missing:
            missing.remove("episodes")
        if missing:
            self.error(f"{name}: 必須の列がありません: {', '.join(missing)}")
        if expected_rows is not None and len(rows) != expected_rows:
            self.error(f"{name}: 行数が正本と一致しません（data.json {len(rows)} / 正本 {expected_rows}）")

        seen = set()
        for n, values in enumerate(rows, 1):
            if not isinstance(values, list) or len(values) != len(cols):
                self.error(f"{name} の{n}行目: 列の数が cols と合いません")
                continue
            row = dict(zip(cols, values))
            where = f"{name} の{n}行目（{row.get('id', row.get('name'))}）"
            if "id" in row:
                item_id = row["id"]
                if not _is_text(item_id):
                    self.error(f"{where}: id が不正です: {item_id!r}")
                elif item_id in seen:
                    self.error(f"{where}: id が重複しています")
                else:
                    seen.add(item_id)
                    if ids is not None and item_id not in ids:
                        self.error(f"{where}: 正本にない id です")
            must = row.get("must")
            if must is not None and not (_is_int(must) and 1 <= must <= 5):
                self.error(f"{where}: must は null か 1〜5 にしてください: {must!r}")
            if "episodes" in row:
                episodes = row["episodes"]
                if not isinstance(episodes, list):
                    self.error(f"{where}: episodes はリストにしてください: {episodes!r}")
                else:
                    for e in episodes:
                        if not (isinstance(e, list) and len(e) == 3 and all(isinstance(v, str) for v in e)):
                            self.error(f"{where}: episodes の要素は [ep, label, title] の文字列にしてください: {e!r}")
            img = row.get("img")
            if img is not None and registry is not None and not self.valid_ref(img, registry):
                self.error(f"{where}: img がスプライトの範囲外か形式が不正です: {img!r}")

    # ---- commu_index.json --------------------------------------------------
    def commu_index(self, id_counts):
        name = "commu_index.json"
        index = self.load(name, load_json, required=False)
        if index is None:
            return
        entries = index.get("entries") if isinstance(index, dict) else None
        if not isinstance(entries, list):
            self.error(f"{name}: entries のリストが必要です")
            return
        bad = collections.Counter()
        for n, e in enumerate(entries, 1):
            key = e.get("key") if isinstance(e, dict) else None
            if not _is_text(key):
                self.error(f"{name} の{n}件目: key がありません")
            elif id_counts is not None and id_counts[key] != 1:
                bad[key] += 1
        # 1つの行に複数の項目があるので、同じ key はまとめて報告する
        for key, count in bad.items():
            self.error(f"{name}: key が正本の id に一意に一致しません: {key}（{count}件）")


def validate_all(root=ROOT, check_data_json=True):
    """root 以下を検証して (errors, warnings) を返す。"""
    c = _Checker(root)
    master = c.master()
    cards, cards_ok = c.records("data/cards.yaml", master, is_card=True)
    scenarios, scenarios_ok = c.records("data/scenarios.yaml", master, is_card=False)

    id_counts = collections.Counter(x["id"] for x in cards + scenarios if _is_text(x.get("id")))
    for item_id, count in id_counts.items():
        if count > 1:
            c.error(f"id が重複しています: {item_id}（{count}件）")
    # 正本が読めないときに、参照先がないというエラーを大量に出さない
    complete = cards_ok and scenarios_ok
    ids = set(id_counts) if complete else None

    curation = c.curation(ids, master)
    episodes = c.episodes(ids)
    c.excluded_cards()
    c.episodes_state()
    registry = c.registry()
    if registry is not None:
        c.image_urls(scenarios, curation, registry)
    if check_data_json:
        c.data_json(ids, len(cards) + len(scenarios) if complete else None, registry, bool(episodes))
    c.commu_index(id_counts if complete else None)
    return c.errors, c.warnings


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m pipeline.validate")
    ap.add_argument("--root", default=str(ROOT), help="リポジトリのルート")
    ap.add_argument("--skip-data-json", action="store_true", help="data.json を検証しない")
    ap.add_argument("--strict", action="store_true", help="警告もエラー扱いにする")
    a = ap.parse_args(argv)

    errors, warnings = validate_all(a.root, check_data_json=not a.skip_data_json)
    for message in errors:
        print(f"エラー: {message}")
    for message in warnings:
        print(f"警告: {message}")
    print(f"検証結果: エラー {len(errors)}件 / 警告 {len(warnings)}件")
    return 1 if errors or (a.strict and warnings) else 0


if __name__ == "__main__":
    sys.exit(main())
