"""現行の総覧 Excel などから data/cards.yaml・scenarios.yaml・curation.yaml を作る（移行用）。

使い方:
  python -m pipeline.migrate_from_excel [xlsx_path] [--no-migrate-commu-index]

xlsx_path の既定は、リポジトリの1つ上の「シャニマスコミュ総覧.xlsx」。
読み込むもの: カード一覧シート、data.json、sprites/registry.json、scripts/overrides.json、commu_index.json
「あらすじ・メモ」列は移行しない。

注意: data/*.yaml は上書きする。移行後に YAML を手で直した場合は、再実行しないこと。
"""
import argparse
import collections
import sys
from pathlib import Path

from .models import (DATA_DIR, ROOT, dump_json, dump_yaml, image_of, iso, load_json, load_master, make_id,
                     normalize_title, split_tags)

SHEET = "カード一覧"
DEFAULT_XLSX = ROOT.parent / "シャニマスコミュ総覧.xlsx"
CARD_KINDS = ("プロデュースアイドル", "サポートアイドル")
SCENARIO_KINDS = ("イベントシナリオ", "プロデュースシナリオ")

# Excel の列（1始まり）。7列目の「あらすじ・メモ」は読まない
COL = dict(tags=1, kind=2, rarity=3, name=4, date=5, must=6, coll=8, link=9)

# 旧キーが複数の行に一致するとき、コミュのタイトルから持ち主を決める
TITLE_OWNER = {
    "公園の歌声": "櫻木真乃",
    "ありのままで": "櫻木真乃",
    "自信のありか": "櫻木真乃",
}


def read_rows(xlsx):
    try:
        import openpyxl
    except ImportError:
        sys.exit("openpyxl が必要です: pip install openpyxl")
    wb = openpyxl.load_workbook(xlsx)
    if SHEET not in wb.sheetnames:
        sys.exit(f"シート「{SHEET}」がありません: {wb.sheetnames}")
    ws = wb[SHEET]

    rows = []
    for r in range(2, ws.max_row + 1):
        v = {k: ws.cell(r, c).value for k, c in COL.items()}
        if not any([v["tags"], v["kind"], v["name"]]):
            continue
        cell = ws.cell(r, COL["link"])
        link = cell.hyperlink.target if cell.hyperlink else ""
        if not link and str(v["link"] or "").startswith("http"):
            link = str(v["link"]).strip()
        try:
            date = iso(v["date"])
        except ValueError as e:
            sys.exit(f"{r}行目: {e}")
        rows.append(dict(
            row=r,
            tags=split_tags(v["tags"]),
            kind=str(v["kind"] or "").strip(),
            rarity=str(v["rarity"] or "").strip(),
            raw_name="" if v["name"] is None else str(v["name"]),
            date=date,
            must=v["must"],
            coll=split_tags(v["coll"]),
            link=link or "",
        ))
    return rows


def parse_must(v):
    """必読度。1〜5 の整数なら int、それ以外は None。"""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return int(n) if n.is_integer() and 1 <= n <= 5 else None


def row_key(kind, tags, name, date):
    """Excel の行と data.json の行を突き合わせるキー。"""
    return (kind, tuple(tags), normalize_title(name), date)


def data_json_images(data):
    """data.json の行キー → 画像 [シート, 番号]。"""
    if not data:
        return {}
    c = {k: i for i, k in enumerate(data["cols"])}
    return {
        row_key(r[c["kind"]], r[c["tags"]], r[c["name"]], r[c["date"]]): r[c["img"]]
        for r in data["rows"] if r[c["img"]]
    }


def override_urls(overrides, images):
    """overrides.json の「種別|名前|実装日」→ 画像 URL（名前の表記は統一する）。"""
    out = {}
    for key, url in (overrides or {}).get("event_images", {}).items():
        kind, rest = key.split("|", 1)
        name, date = rest.rsplit("|", 1)
        if image_of(images, url) is None:
            print(f"警告: overrides.json の URL が registry.json にありません: {key}")
            continue
        out[(kind, normalize_title(name), date)] = url
    return out


def slot_urls(images, preferred):
    """registry.json の images の逆引き。優先順: overrides の URL → brilliant の URL → 最初の URL。"""
    preferred = set(preferred)
    by_slot = collections.defaultdict(list)
    for url, slot in images.items():
        by_slot[tuple(slot)].append(url)
    for url in preferred:  # overrides 側の URL が %エンコード違いで登録されている場合にも拾う
        slot = image_of(images, url)
        if url not in by_slot[tuple(slot)]:
            by_slot[tuple(slot)].append(url)

    def rank(url):
        return (url not in preferred, "brilliant" not in url)

    return {slot: min(urls, key=rank) for slot, urls in by_slot.items()}


def build(rows, master, data, registry, overrides):
    images = registry["images"]
    prev_img = data_json_images(data)
    ov = override_urls(overrides, images)
    urls = slot_urls(images, ov.values())

    cards, scenarios, curation = [], [], {}
    sources = collections.defaultdict(list)  # id → Excel の行番号
    stats = dict(wing=0, image_url=0, unresolved=[], card_image_lost=[], bad_must=[], no_date=[])

    for r in rows:
        kind, name = r["kind"], normalize_title(r["raw_name"])
        if kind not in CARD_KINDS + SCENARIO_KINDS:
            sys.exit(f"{r['row']}行目: 未知の種別です: {kind!r}")
        if name != r["raw_name"]:
            stats["wing"] += 1
        if not r["date"]:
            stats["no_date"].append(r["row"])
        rid = make_id(kind, r["tags"], r["date"], name, master=master)
        sources[rid].append(r["row"])
        old_img = prev_img.get(row_key(kind, r["tags"], name, r["date"]))

        if kind in CARD_KINDS:
            item = dict(id=rid, kind=kind, rarity=r["rarity"], name=name, date=r["date"], tags=r["tags"])
            if r["coll"]:
                item["coll"] = r["coll"]
            if r["link"]:
                item["link"] = r["link"]
            cards.append(item)
            # カードの画像は link から引く。引けないのに data.json には画像がある行は知らせる
            if old_img and image_of(images, r["link"]) is None:
                stats["card_image_lost"].append(rid)
        else:
            item = dict(id=rid, kind=kind, name=name, date=r["date"], tags=r["tags"])
            url = ov.get((kind, name, r["date"]))
            if not url and old_img:
                url = urls.get(tuple(old_img))
                if not url:
                    stats["unresolved"].append(rid)
            if url:
                item["image_url"] = url
                stats["image_url"] += 1
            scenarios.append(item)

        if r["must"] not in (None, ""):
            must = parse_must(r["must"])
            if must is None:
                stats["bad_must"].append(f"{r['row']}行目: {r['must']!r}")
            else:
                curation[rid] = {"must": must}

    dups = {rid: ns for rid, ns in sources.items() if len(ns) > 1}
    if dups:
        for rid, ns in sorted(dups.items()):
            print(f"ID が重複しています: {rid}（Excel の {ns} 行目）")
        sys.exit("ID が重複しているため、何も書き出さずに終了します。")

    for items in (cards, scenarios):  # date 降順、同じ日は id 昇順（安定ソート）
        items.sort(key=lambda x: x["id"])
        items.sort(key=lambda x: x["date"], reverse=True)
    curation = dict(sorted(curation.items()))
    return cards, scenarios, curation, stats


def migrate_commu_index(index, items):
    """commu_index.json の「種別|名前|実装日」キーを ID に書き換える。移行済みのキーはそのまま。"""
    ids = {x["id"] for x in items}
    by_old = collections.defaultdict(list)
    for x in items:
        by_old[(x["kind"], x["name"], x["date"])].append(x)

    result = dict(converted=0, already=0, missing=[], ambiguous={})
    for e in index["entries"]:
        key = e["key"]
        if key in ids:
            result["already"] += 1
            continue
        parts = key.split("|")
        cand = by_old.get((parts[0], normalize_title("|".join(parts[1:-1])), parts[-1]), []) if len(parts) >= 3 else []
        if not cand:
            result["missing"].append(key)
            continue
        chosen = cand[0]
        if len(cand) > 1:
            owner = TITLE_OWNER.get(e.get("title", ""))
            owned = [x for x in cand if owner and x["tags"][:1] == [owner]]
            if owned:
                chosen = owned[0]
                how = "タイトルで判定"
            else:
                chosen = sorted(cand, key=lambda x: x["id"])[0]
                how = "先頭を採用。要確認"
            result["ambiguous"][(key, e.get("title", ""))] = (len(cand), chosen["id"], how)
        e["key"] = chosen["id"]
        result["converted"] += 1
    return result


def main():
    # 端末の文字コードで表せない文字（☆など）があっても止まらないようにする
    sys.stdout.reconfigure(errors="replace")

    ap = argparse.ArgumentParser(prog="python -m pipeline.migrate_from_excel")
    ap.add_argument("xlsx", nargs="?", default=str(DEFAULT_XLSX))
    ap.add_argument("--migrate-commu-index", dest="commu", action="store_true", default=True,
                    help="commu_index.json のキーを ID に書き換える（既定）")
    ap.add_argument("--no-migrate-commu-index", dest="commu", action="store_false")
    a = ap.parse_args()

    if not Path(a.xlsx).is_file():
        sys.exit(f"Excel が見つかりません: {a.xlsx}")

    master = load_master()
    registry = load_json(ROOT / "sprites" / "registry.json")
    if not registry:
        sys.exit("sprites/registry.json がありません。")
    data = load_json(ROOT / "data.json")
    if not data:
        print("警告: data.json がないため、シナリオの画像は overrides.json の分しか復元できません。")
    overrides = load_json(ROOT / "scripts" / "overrides.json", {})

    cards, scenarios, curation, stats = build(read_rows(a.xlsx), master, data, registry, overrides)

    index_path = ROOT / "commu_index.json"
    index = load_json(index_path) if a.commu else None
    moved = migrate_commu_index(index, cards + scenarios) if index else None

    dump_yaml(cards, DATA_DIR / "cards.yaml")
    dump_yaml(scenarios, DATA_DIR / "scenarios.yaml")
    dump_yaml(curation, DATA_DIR / "curation.yaml")
    if moved and moved["converted"]:
        dump_json(index, index_path, compact=True)

    print("---- 移行サマリ ----")
    print(f"cards.yaml      : {len(cards)}件")
    print(f"scenarios.yaml  : {len(scenarios)}件")
    print("ID 重複         : 0件")
    print(f"image_url 復元  : {stats['image_url']}件（カード以外）")
    print(f"必読度          : {len(curation)}件")
    print(f"W.I.N.G 正規化  : {stats['wing']}件")
    if moved:
        print(f"commu_index     : 変換 {moved['converted']}件 / 移行済み {moved['already']}件 / "
              f"対応なし {len(moved['missing'])}件")
        for (key, title), (n, rid, how) in moved["ambiguous"].items():
            print(f"警告: 旧キーが{n}件に一致: {key}「{title}」→ {rid}（{how}）")
        for key in moved["missing"]:
            print(f"警告: 対応する行がないためキーを変えていません: {key}")
    else:
        print("commu_index     : 変更なし")
    for label, items in (("registry.json から URL を逆引きできないシナリオ画像", stats["unresolved"]),
                         ("link から画像を引けないカード（data.json には画像あり）", stats["card_image_lost"]),
                         ("必読度が 1〜5 でないため除外", stats["bad_must"]),
                         ("実装日がない行（Excel の行番号）", stats["no_date"])):
        if items:
            print(f"警告: {label}: {len(items)}件")
            for x in items:
                print(f"  {x}")


if __name__ == "__main__":
    main()
