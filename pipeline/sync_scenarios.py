"""wiki のイベント情報・コミュ実装順と AXE8 カードから data/scenarios.yaml を更新する。

使い方:
  python -m pipeline.sync_scenarios --dry-run                      # 取得して、書かずに報告
  python -m pipeline.sync_scenarios --cache-dir work --from-cache  # キャッシュから更新
  オプション: --window-days 60|all  --report report.json

既存の行は削除も書き換えもしない。行の追加と、空の image_url の補完だけを行う。
wiki が使えないときは、AXE8 区分のカードから A.X.E.8. の行だけを追加する。
"""
import argparse
import datetime
import sys
from pathlib import Path

from .fetch_sources import fetch_brilliant, fetch_wiki
from .models import (ROOT, best_match, dump_json, dump_yaml, image_of, iso, load_json, load_master, load_yaml,
                     make_id, norm, normalize_title, people_of, split_tags, to_date)

EVENT, SCENARIO = "イベントシナリオ", "プロデュースシナリオ"
SUPPORT = "サポートアイドル"
AXE8_COLL, AXE8_NAME = "AXE8", "A.X.E.8."
NEAR_DAYS = 3


def _key(name):
    name = normalize_title(name)
    return norm(name) or name.strip()


def _near(a, b):
    return abs((to_date(a) - to_date(b)).days) <= NEAR_DAYS


class _Context:
    """人物の展開と画像 URL の解決に使う情報。"""

    def __init__(self, wiki, cards, brilliant, registry_images, master):
        self.master = master
        self.units = master["units"]
        self.unit_of = {m: u for u, ms in self.units.items() for m in ms}
        self.cards = [dict(c, date=iso(c.get("date")), tags=split_tags(c.get("tags")),
                           coll=split_tags(c.get("coll"))) for c in cards]
        self.brilliant = brilliant or []
        self.images = registry_images or {}
        self.rewards = [c for c in (wiki or {}).get("cards", [])
                        if c.get("kind") == "S" and c.get("get") == "シナリオ" and c.get("date")]
        self.idols = {t for c in self.cards for t in c["tags"]} | set(self.unit_of)

    def people(self, tags):
        # カードを持たない人物（はづきさんなど）も、タグ同士の照合には含める
        tags = split_tags(tags)
        return people_of(tags, self.idols, units=self.units) | {t for t in tags if t not in self.units}

    def card_url(self, name, idol):
        """サポートカード 【name】idol の URL。画像が登録済みのものを優先する。なければ ""。"""
        card = best_match(name, [c for c in self.cards if c["kind"] == SUPPORT and idol in c["tags"]],
                          lambda c: c["name"])
        other = best_match(name, [b for b in self.brilliant
                                  if b.get("kind") == "S" and idol in b.get("idols", [])],
                           lambda b: b["name"])
        urls = [u for u in ((card or {}).get("link"), (other or {}).get("url")) if u]
        return next((u for u in urls if image_of(self.images, u) is not None), urls[0] if urls else "")

    def reward_url(self, date, tags, reward_name="", reward_idol=""):
        """イベントの報酬カードの URL。備考のカードがなければ、実装日の近いシナリオ入手カードから選ぶ。"""
        if reward_name and reward_idol:
            url = self.card_url(reward_name, reward_idol)
            if url:
                return url
        people = self.people(tags)
        near = [r for r in self.rewards if r["idol"] in people and _near(r["date"], date)]
        near.sort(key=lambda r: (abs((to_date(r["date"]) - to_date(date)).days),
                                 r.get("rarity") != "SSR", r["idol"], r["name"]))
        return next((u for u in (self.card_url(r["name"], r["idol"]) for r in near) if u), "")

    def axe8_cards(self):
        """AXE8 のカードを、日付順（同じ日はサポートが先）に返す。"""
        return sorted((c for c in self.cards if AXE8_COLL in c["coll"] and c["date"]),
                      key=lambda c: (c["date"], c["kind"] != SUPPORT, c["id"]))

    def axe8_url(self, date, tags):
        people = self.people(tags)
        return next((c["link"] for c in self.axe8_cards()
                     if c.get("link") and people & set(c["tags"]) and _near(c["date"], date)), "")

    def same_day_url(self, date, tags):
        """同じ日に実装された登場アイドルのカードの URL（AXE8、サポート、SSR の順）。"""
        people = self.people(tags)
        same = [c for c in self.cards if c["date"] == date and c.get("link") and people & set(c["tags"])]
        same.sort(key=lambda c: (AXE8_COLL not in c["coll"], c["kind"] != SUPPORT, c.get("rarity") != "SSR",
                                 c["id"]))
        return same[0]["link"] if same else ""


def _match_commu(event, commu, ctx):
    """イベント情報の1件に対応する、コミュ実装順の1件（なければ None）。"""
    for c in commu:
        if _key(c["name"]) == _key(event["name"]):
            return c
    near = [c for c in commu if _near(c["date"], event["date"])]
    idol = event.get("reward_idol")
    if idol:
        near = [c for c in near if idol in ctx.people(c["tags"])]
    return near[0] if len(near) == 1 else None


def _event_candidates(wiki, ctx):
    """イベント情報とコミュ実装順を統合した [{date, name, tags, reward_name, reward_idol}]。"""
    commu = [c for c in wiki.get("commu_order", []) if c.get("kind") == EVENT and "【復刻】" not in c["name"]]
    out, used = [], []
    for e in wiki.get("events", []):
        c = _match_commu(e, [x for x in commu if x not in used], ctx)
        if c:
            used.append(c)
        idol = e.get("reward_idol") or ""
        tags = split_tags(c["tags"]) if c else []
        if not tags and idol:
            tags = [ctx.unit_of.get(idol, idol)]
        out.append(dict(date=e["date"], name=e["name"], tags=tags, reward_name=e.get("reward_name") or "",
                        reward_idol=idol))
    out += [dict(date=c["date"], name=c["name"], tags=split_tags(c["tags"]), reward_name="", reward_idol="")
            for c in commu if c not in used]
    return sorted(out, key=lambda x: (x["date"], x["name"]))


def sync_scenarios(wiki, cards, brilliant, registry_images=None, root=ROOT, window_days=60, dry_run=False):
    """root/data/scenarios.yaml を更新する。戻り値は (scenarios, report)。

    window_days は、登録済みの最新日付の何日前以降を追加対象にするか（None なら全期間）。
    wiki が None なら、AXE8 カードからの追加と画像の補完だけを行う。
    """
    data_dir = Path(root) / "data"
    path = data_dir / "scenarios.yaml"
    loaded = load_yaml(path)
    if not loaded:
        raise FileNotFoundError(f"シナリオ一覧を読み込めません: {path}")
    master = load_master(data_dir / "master.yaml")
    ctx = _Context(wiki, cards, brilliant, registry_images, master)
    scenarios = [dict(x) for x in loaded]

    dates = [to_date(x["date"]) for x in scenarios if x.get("date")]
    since = max(dates) - datetime.timedelta(days=window_days) if dates and window_days is not None else None
    ids = {x["id"] for x in scenarios}
    report = dict(added_events=[], added_scenarios=[], images_filled=0)

    def in_window(date):
        return since is None or to_date(date) >= since

    def add(kind, name, date, tags, image_url, keep_empty_image=False):
        name = normalize_title(name)
        item = dict(id=make_id(kind, tags, date, name, master=master), kind=kind, name=name, date=iso(date),
                    tags=list(tags))
        if item["id"] in ids:
            return
        if image_url or keep_empty_image:
            item["image_url"] = image_url
        ids.add(item["id"])
        scenarios.append(item)
        report["added_events" if kind == EVENT else "added_scenarios"].append(
            f'{item["date"]} {name}（{"、".join(tags)}）')

    def rows(kind, name):
        return [x for x in scenarios if x["kind"] == kind and _key(x["name"]) == _key(name)]

    # ---- ① イベントシナリオ ----
    for e in _event_candidates(wiki, ctx) if wiki else []:
        if not in_window(e["date"]) or rows(EVENT, e["name"]):
            continue
        people = ctx.people(e["tags"])
        if any(x["kind"] == EVENT and _near(x["date"], e["date"]) and people & ctx.people(x.get("tags"))
               for x in scenarios):
            continue
        if not e["tags"]:
            print(f'警告: 登場人物がわからないので追加しません: {e["date"]} {e["name"]}', file=sys.stderr)
            continue
        add(EVENT, e["name"], e["date"], e["tags"],
            ctx.reward_url(e["date"], e["tags"], e["reward_name"], e["reward_idol"]))

    # ---- ② プロデュースシナリオ（wiki） ----
    # 表が複数のユニットにまたがっていても、scenarios.yaml はユニット（アイドル）ごとに1行
    produce = [c for c in (wiki or {}).get("commu_order", []) if c.get("kind") == SCENARIO]
    for c in sorted(produce, key=lambda c: (c["date"], c["name"], c["tags"])):
        if not in_window(c["date"]):
            continue
        for tag in split_tags(c["tags"]):
            covered = set().union(*(ctx.people(x.get("tags")) for x in rows(SCENARIO, c["name"])))
            if ctx.people([tag]) <= covered:
                continue
            add(SCENARIO, c["name"], c["date"], [tag], ctx.same_day_url(c["date"], [tag]))

    # ---- ② プロデュースシナリオ（AXE8 カード） ----
    for card in ctx.axe8_cards():
        if not in_window(card["date"]):
            continue
        for unit in dict.fromkeys(ctx.unit_of[i] for i in card["tags"] if i in ctx.unit_of):
            if any(ctx.people([unit]) & ctx.people(x.get("tags")) for x in rows(SCENARIO, AXE8_NAME)):
                continue
            add(SCENARIO, AXE8_NAME, card["date"], [unit], card.get("link") or "", keep_empty_image=True)

    # ---- ③ 画像の補完 ----
    events = (wiki or {}).get("events", [])
    for x in scenarios:
        if x.get("image_url") or not x.get("date"):
            continue
        date, tags = iso(x["date"]), split_tags(x.get("tags"))
        url = ""
        if x["kind"] == EVENT:
            e = next((e for e in events if _key(e["name"]) == _key(x["name"]) and _near(e["date"], date)), {})
            url = ctx.reward_url(date, tags, e.get("reward_name", ""), e.get("reward_idol", ""))
        elif _key(x["name"]) == _key(AXE8_NAME):
            url = ctx.axe8_url(date, tags)
        if url:
            x["image_url"] = url
            report["images_filled"] += 1

    # date 降順、同じ日は id 昇順
    scenarios.sort(key=lambda x: x["id"])
    scenarios.sort(key=lambda x: iso(x.get("date")), reverse=True)
    changed = report["added_events"] or report["added_scenarios"] or report["images_filled"]
    if changed and not dry_run:
        dump_yaml(scenarios, path)
    return scenarios, report


def _window(value):
    if value == "all":
        return None
    days = int(value)
    if days < 0:
        raise argparse.ArgumentTypeError("0以上の日数か all を指定してください")
    return days


def _try_fetch(label, fetch, default):
    try:
        return fetch()
    except Exception as e:
        print(f"警告: {label} を取得できません: {e}", file=sys.stderr)
        return default


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m pipeline.sync_scenarios")
    ap.add_argument("--root", default=str(ROOT), help="リポジトリのルート")
    ap.add_argument("--cache-dir", help="取得結果の読み込み元（--from-cache 用）")
    ap.add_argument("--from-cache", action="store_true", help="取得せず --cache-dir を読む")
    ap.add_argument("--window-days", type=_window, default=60, help="追加対象の日数。all で全期間（既定: 60）")
    ap.add_argument("--dry-run", action="store_true", help="scenarios.yaml を書き換えない")
    ap.add_argument("--report", help="報告の JSON 出力先")
    a = ap.parse_args(argv)
    if a.from_cache and not a.cache_dir:
        ap.error("--from-cache には --cache-dir が必要です")

    root = Path(a.root)
    cards = load_yaml(root / "data" / "cards.yaml")
    if not cards:
        raise FileNotFoundError(f"カード一覧を読み込めません: {root / 'data' / 'cards.yaml'}")
    registry = load_json(root / "sprites" / "registry.json", {})
    if a.from_cache:
        wiki = load_json(Path(a.cache_dir) / "wiki.json")
        brilliant = load_json(Path(a.cache_dir) / "brilliant.json", [])
        if wiki is None:
            print("警告: wiki のキャッシュがないので、AXE8 カードと画像の補完だけを行います", file=sys.stderr)
    else:
        wiki = _try_fetch("wikiwiki.jp", fetch_wiki, None)
        brilliant = _try_fetch("BRILLI@NT", fetch_brilliant, [])

    _, report = sync_scenarios(wiki, cards, brilliant, registry.get("images"), root=root,
                               window_days=a.window_days, dry_run=a.dry_run)
    if a.report:
        dump_json(report, a.report)
    for key in ("added_events", "added_scenarios"):
        print(f"{key}: {len(report[key])}件")
        for item in report[key]:
            print(f"  {item}")
    print(f"images_filled: {report['images_filled']}")
    if a.dry_run:
        print("（dry-run: scenarios.yaml は書き換えていません）")


if __name__ == "__main__":
    main()
