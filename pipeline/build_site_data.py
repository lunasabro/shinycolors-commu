"""data/*.yaml と sprites/registry.json から公開サイト用の data.json を作る。

使い方:
  python -m pipeline.build_site_data [--wiki work/wiki.json] [--today 2026-12-30] [-o data.json]
      [--preserve-updated-if-unchanged]

scripts/build_data.py の置き換え。Excel も前回の行データも使わない。
前回の data.json から引き継ぐのは meta の wiki 反映日（--wiki がないとき）と、
--preserve-updated-if-unchanged を付けたときの更新日だけ。

画像（img）の決め方:
  1. curation.yaml の image_url
  2. カード行は link、シナリオ行は image_url
  3. image_url のないイベントは、--wiki があれば報酬カード（実装日±3日・登場アイドル）の画像
いずれも sprites/registry.json を引く。
"""
import argparse
import datetime
import sys
from pathlib import Path

from .models import (DATA_DIR, ROOT, best_match, dump_json, image_of, iso, load_json, load_master, load_yaml,
                     people_of, split_tags, to_date)

COLS = ["id", "tags", "kind", "rarity", "name", "date", "must", "coll", "img", "episodes"]
CARD_KINDS = ("プロデュースアイドル", "サポートアイドル")
SCENARIO_KINDS = ("イベントシナリオ", "プロデュースシナリオ")
EVENT = "イベントシナリオ"
REGISTRY_PATH = ROOT / "sprites" / "registry.json"
DATA_JSON = ROOT / "data.json"
WIKI_KEYS = (("support_wiki", "support_reflect"), ("produce_wiki", "produce_reflect"))


# ---- 読み込みと検査 ----------------------------------------------------------
def _load_items(path, kinds):
    """cards.yaml / scenarios.yaml を読み、各項目を検査して形をそろえる。"""
    items = load_yaml(path)
    if not isinstance(items, list) or not items:
        raise ValueError(f"一覧がないか空です: {path}")
    out = []
    for n, x in enumerate(items, 1):
        where = f"{path.name} の{n}件目"
        if not isinstance(x, dict) or not x.get("id") or x.get("name") in (None, ""):
            raise ValueError(f"{where}: id と name が必要です: {x!r}")
        if x.get("kind") not in kinds:
            raise ValueError(f"{where}（{x['id']}）: 種別が不正です: {x.get('kind')!r}")
        out.append(dict(x, name=str(x["name"]), date=iso(x.get("date")), tags=split_tags(x.get("tags"))))
    return out


def _load_registry(path):
    """registry.json を読み、すべての画像がシートの範囲内を指していることを確かめる。"""
    registry = load_json(path)
    if not registry or not registry.get("sheets") or not registry.get("images"):
        raise ValueError(f"registry.json がないか空です: {path}")
    sheets, cols = registry["sheets"], registry["cols"]
    for url, (sheet, index) in registry["images"].items():
        if sheet not in sheets or not 0 <= index < sheets[sheet] * cols:
            raise ValueError(f"registry.json の画像がシートの範囲外です: {url} → {[sheet, index]}")
    missing = [s for s in sheets if not (path.parent / "sheets" / f"{s}.webp").is_file()]
    if missing:
        raise FileNotFoundError(f"シート画像がありません: {missing}")
    return registry


# ---- 画像 ------------------------------------------------------------------
def _reward_resolver(wiki, cards, idols, units, card_image):
    """イベント行 → 報酬カードの画像（なければ None）を返す関数。"""
    rewards = [dict(name=c["name"], idol=c["idol"], rarity=c.get("rarity"), date=to_date(c["date"]))
               for c in wiki.get("cards", []) if c.get("kind") == "S" and c.get("get") == "シナリオ" and c.get("date")]

    def resolve(event):
        if not event["date"]:
            return None
        day, people = to_date(event["date"]), people_of(event["tags"], idols, units=units)
        near = [r for r in rewards if abs((r["date"] - day).days) <= 3]
        if people:
            near = [r for r in near if r["idol"] in people]
        # 日付が近い順、同じなら SSR を先に。画像が引ける最初の候補を使う
        near.sort(key=lambda r: (abs((r["date"] - day).days), r["rarity"] != "SSR", r["idol"], r["name"]))
        for r in near:
            pool = [c for c in cards if r["idol"] in c["tags"]]
            card = best_match(r["name"], pool, lambda c: c["name"])
            img = card_image(card) if card else None
            if img:
                return img
        return None

    return resolve


# ---- 本体 ------------------------------------------------------------------
def build_site_data(*, data_dir=DATA_DIR, registry_path=REGISTRY_PATH, wiki=None, today=None,
                    prev=None, preserve_updated=False, keep_event_images=False):
    """data.json の内容を作る。戻り値は (data, report)。ファイルは書かない。

    wiki は fetch_wiki の結果、prev は前回の data.json の内容（どちらもなくてよい）。
    keep_event_images は wiki を取得できなかったとき用で、報酬カードから引くイベント画像を prev から引き継ぐ。
    """
    data_dir, registry_path = Path(data_dir), Path(registry_path)
    master = load_master(data_dir / "master.yaml")
    cards = _load_items(data_dir / "cards.yaml", CARD_KINDS)
    scenarios = _load_items(data_dir / "scenarios.yaml", SCENARIO_KINDS)
    curation = load_yaml(data_dir / "curation.yaml", {})
    episodes_map = load_yaml(data_dir / "episodes.yaml", {})
    registry = _load_registry(registry_path)
    images = registry["images"]
    report = dict(rows=0, images=0, episode_entries=0, episodes=0, event_from_reward=0, event_no_image=[],
                  unregistered_urls=[], orphan_curation=[])

    ids = set()
    for x in cards + scenarios:
        if x["id"] in ids:
            raise ValueError(f"ID が重複しています: {x['id']}")
        ids.add(x["id"])
    report["orphan_curation"] = sorted(k for k in curation if k not in ids)

    def lookup(url, item_id):
        img = image_of(images, url)
        if url and img is None:
            report["unregistered_urls"].append(f"{item_id}: {url}")
        return img

    def card_image(card):
        curated = (curation.get(card["id"]) or {}).get("image_url")
        return image_of(images, curated) or image_of(images, card.get("link"))

    idols = {t for c in cards for t in c["tags"]}
    reward_image = _reward_resolver(wiki or {}, cards, idols, master["units"], card_image)

    prev_images = {}
    if keep_event_images and prev and "id" in prev["cols"]:
        i_id, i_img = prev["cols"].index("id"), prev["cols"].index("img")
        prev_images = {r[i_id]: r[i_img] for r in prev["rows"]}

    rows = []
    for x in cards + scenarios:
        cur = curation.get(x["id"]) or {}
        is_card = x["kind"] in CARD_KINDS
        tags = split_tags(cur["tags_override"]) if "tags_override" in cur else x["tags"]
        coll = split_tags(cur["coll_override"] if "coll_override" in cur else x.get("coll"))
        must = cur.get("must")
        if must is not None and (type(must) is not int or not 1 <= must <= 5):
            raise ValueError(f"curation.yaml の must は 1〜5 の整数にしてください: {x['id']}: {must!r}")

        img = lookup(cur.get("image_url"), x["id"])
        if not img:
            own = x.get("link" if is_card else "image_url")
            # カードの link は画像の登録前でも普通なので、未登録として報告するのはシナリオだけ
            img = image_of(images, own) if is_card else lookup(own, x["id"])
            if not img and not own and x["kind"] == EVENT:
                img = reward_image(dict(x, tags=tags)) or prev_images.get(x["id"])
                if img:
                    report["event_from_reward"] += 1
        if not img and x["kind"] == EVENT:
            report["event_no_image"].append(x["id"])

        entry = episodes_map.get(x["id"])
        episodes = [[e["ep"], e["label"], e["title"]] for e in entry["episodes"]] if entry else []
        if episodes:
            report["episode_entries"] += 1
            report["episodes"] += len(episodes)

        row = dict(id=x["id"], tags=tags, kind=x["kind"], rarity=x.get("rarity") or "", name=x["name"],
                   date=x["date"], must=must, coll=coll, img=img, episodes=episodes)
        rows.append([row[c] for c in COLS])

    if not rows:
        raise ValueError("行が0件のため、data.json を作りません")
    # date 降順、同じ日は id 昇順（安定ソート）
    i_id, i_date, i_img = COLS.index("id"), COLS.index("date"), COLS.index("img")
    rows.sort(key=lambda r: r[i_id])
    rows.sort(key=lambda r: r[i_date], reverse=True)
    report["rows"] = len(rows)
    report["images"] = sum(1 for r in rows if r[i_img])

    prev_meta = (prev or {}).get("meta", {})
    meta = {"updated": (to_date(today) or datetime.date.today()).isoformat()}
    for key, source in WIKI_KEYS:
        meta[key] = (wiki or {}).get(source) or prev_meta.get(key, "")
    meta["sheets"] = registry["sheets"]
    meta["units"] = master["units"]
    meta["idol_colors"] = master["idol_colors"]
    meta["unit_logos"] = {u: [v["file"], v["aspect"]] for u, v in master["unit_logos"].items()}
    meta["collections"] = master["collections"]
    data = {"meta": meta, "cols": COLS, "rows": rows}

    # 更新日以外がすべて前回と同じなら、前回の更新日のままにする
    if preserve_updated and prev_meta.get("updated"):
        same = dict(data, meta=dict(meta, updated=prev_meta["updated"]))
        if same == prev:
            data = same
    return data, report


def main(argv=None):
    sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m pipeline.build_site_data")
    ap.add_argument("--wiki", help="fetch_sources の wiki.json（反映日とイベント報酬の画像に使う）")
    ap.add_argument("--today", help="meta.updated に入れる日付（既定: 今日）")
    ap.add_argument("-o", "--out", default=str(DATA_JSON))
    ap.add_argument("--preserve-updated-if-unchanged", dest="preserve", action="store_true",
                    help="更新日以外に差分がなければ、前回の更新日を残す")
    a = ap.parse_args(argv)

    wiki = None
    if a.wiki:
        wiki = load_json(a.wiki)
        if not wiki or not wiki.get("cards"):
            ap.error(f"wiki のキャッシュがないか空です: {a.wiki}")
    out = Path(a.out)
    # 別の場所に試しに出力するときは、公開中の data.json から引き継ぐ
    prev = load_json(out if out.exists() else DATA_JSON)

    data, report = build_site_data(wiki=wiki, today=a.today, prev=prev, preserve_updated=a.preserve)
    dump_json(data, out, compact=True)

    print(f"rows={report['rows']} images={report['images']} event_from_reward={report['event_from_reward']} "
          f"updated={data['meta']['updated']}")
    print(f"エピソード登録: カード/シナリオ {report['episode_entries']}件 / 総話数 {report['episodes']}話")
    for label, key in (("画像のないイベント", "event_no_image"),
                       ("registry.json にない画像 URL", "unregistered_urls"),
                       ("対応する行がない curation", "orphan_curation")):
        if report[key]:
            print(f"警告: {label}: {len(report[key])}件")
            for x in report[key]:
                print(f"  {x}")


if __name__ == "__main__":
    main()
