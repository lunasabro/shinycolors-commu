"""取得した wiki・BRILLI@NT・gamedbs の情報で data/cards.yaml を更新する。

使い方:
  python -m pipeline.sync_catalog --dry-run                          # 取得して、書かずに報告
  python -m pipeline.sync_catalog --cache-dir work                   # 取得してキャッシュし、更新
  python -m pipeline.sync_catalog --cache-dir work --from-cache      # キャッシュから更新
  オプション: --window-days 30|all  --report report.json  --plan sprite_plan.json

やること:
  0. wiki でコミュ数が0のサポートカードを外す（名前の正規化完全一致のみ。curation に登録があれば残す）
     コミュ数0のカードは data/excluded_cards.yaml に記録し、wiki が使えないときの追加対象から除く
  1.wiki にあって cards.yaml にないカードを追加する（サポートはコミュ数1以上のみ）
  2. 区分を wiki のガシャ種別（なければ BRILLI@NT）に合わせる（curation の coll_override があれば触らない）
  3. link が空のカードに BRILLI@NT → gamedbs の順で URL を入れる
  4. 画像がまだないカードの一覧（sprite_plan）を作る
  5. 未登録イベントと、一覧に未反映のピックアップを報告する
"""
import argparse
import datetime
import sys
from pathlib import Path
from urllib.parse import quote, unquote

from .fetch_sources import fetch_all, fetch_brilliant_card_detail, load_cache
from .models import (DATA_DIR, ROOT, dump_json, dump_yaml, image_of, iso, load_json, load_master, load_yaml,
                     make_id, norm, normalize_title, people_of, similar, split_tags, to_date)

P, S = "プロデュースアイドル", "サポートアイドル"
EVENT = "イベントシナリオ"
CARD_KINDS = (P, S)
KIND_OF = {"P": P, "S": S}
FUZZY = 0.8
REGISTRY_PATH = ROOT / "sprites" / "registry.json"
OLD_LIMIT = 5      # フォールバックで、期間より古いカードがこの回数続いたら打ち切る
FAILURE_LIMIT = 5  # フォールバックで、詳細ページの取得にこの回数続けて失敗したら打ち切る
EXCLUDED_FILE = "excluded_cards.yaml"


def _key(name):
    """完全一致の照合キー。記号だけの名前は元の文字列で比べる。"""
    name = normalize_title(name)
    return norm(name) or name.strip()


def _url_key(url):
    """%エンコードの違いを吸収した URL。"""
    return quote(unquote(str(url).strip()), safe=":/?#&=")


def _label(date, name, idol):
    return f"{date} 【{name}】{idol}"


def _match(name, pool, taken):
    """pool（name を持つ dict）から対応するものを返す。戻り値は (item, 近似一致か)。

    完全一致を優先する。近似一致は、別の登録済みカードと完全一致する名前（taken）を除き、
    最良の候補が1つに決まるときだけ使う。
    """
    key = _key(name)
    for x in pool:
        if _key(x["name"]) == key:
            return x, False
    scored = [(similar(name, x["name"]), x) for x in pool if _key(x["name"]) not in taken]
    scored = [s for s in scored if s[0] >= FUZZY]
    if not scored:
        return None, False
    top = max(s[0] for s in scored)
    best = [x for score, x in scored if score == top]
    return (best[0], True) if len({_key(x["name"]) for x in best}) == 1 else (None, False)


def _sort_cards(cards):
    """date 降順、同じ日は id 昇順。"""
    cards.sort(key=lambda x: x["id"])
    cards.sort(key=lambda x: x["date"], reverse=True)


def _same_day_twin(cards, kind, idols, date, name):
    """同じ種別・アイドル・日付で名前が近似一致するカード（二重登録の疑い）。なければ None。"""
    return next((x for x in cards if x["kind"] == kind and x["date"] == date
                 and set(idols) & set(x["tags"]) and similar(name, x["name"]) >= FUZZY), None)


def _excluded_key(kind, idol, name):
    return kind, idol, _key(name)


def _update_excluded(excluded, wiki_cards):
    """wiki のコミュ数を除外リスト（キー → 項目の dict）に反映する。

    コミュ数が0のサポートカードは記録し、1以上になったカードは外す。
    """
    groups = {}
    for c in wiki_cards:
        if c["kind"] == "S":
            groups.setdefault(_excluded_key(S, c["idol"], c["name"]), []).append(c)
    for key, same in groups.items():
        if any((c.get("commu") or 0) >= 1 for c in same):
            excluded.pop(key, None)
        elif all(c.get("commu") == 0 for c in same):
            first = min(same, key=lambda c: c["date"])
            excluded[key] = dict(kind=S, idol=first["idol"], name=normalize_title(first["name"]),
                                 date=iso(first["date"]), reason="no_commu")


def _sort_excluded(entries):
    """date 降順、同じ日は idol・name の昇順。"""
    out = sorted(entries, key=lambda e: (e["idol"], e["name"], e["kind"]))
    out.sort(key=lambda e: e["date"], reverse=True)
    return out


def _add_from_brilliant(cards, brilliant, since, master, detail_fetcher, excluded, report):
    """wiki が使えないときに、BRILLI@NT にあって未登録のカードを cards に追加する。"""
    years = [c["year"] for c in brilliant if c.get("year")]
    recent = [c for c in brilliant if not years or (c.get("year") or 0) >= max(years) - 1]
    recent.sort(key=lambda c: c.get("year") or 0, reverse=True)  # 同じ年の中は掲載順（新しい順）

    links = {_url_key(x["link"]) for x in cards if x.get("link")}
    ids = {x["id"] for x in cards}
    existing = list(cards)
    old = failures = 0
    for c in recent:
        idols = c["idols"]
        if not idols or _url_key(c["url"]) in links:
            continue
        name = normalize_title(c["name"])

        def registered(kind):
            return any(x["kind"] == kind and set(idols) & set(x["tags"]) and _key(x["name"]) == _key(name)
                       for x in cards)

        if registered(KIND_OF[c["kind"]]):
            continue
        source = f'【{name}】{"・".join(idols)}'

        def excluded_entry(kind):
            keys = (_excluded_key(kind, idol, name) for idol in idols)
            return next((excluded[k] for k in keys if k in excluded), None)

        def skip(entry):
            report["skipped_excluded"].append(f'{entry["date"]} {entry["kind"][:-4]} {source}')

        entry = excluded_entry(KIND_OF[c["kind"]])
        if entry:
            skip(entry)
            # 詳細ページを読まなくても日付がわかるので、打ち切りの数え方は読んだ場合とそろえる
            if since is not None and to_date(entry["date"]) < since:
                old += 1
                if old >= OLD_LIMIT:
                    break
            else:
                old = 0
            continue
        try:
            detail = detail_fetcher(c["url"])
        except Exception as e:
            report["detail_failed"].append(f"{source}（{e}）")
            failures += 1
            if failures >= FAILURE_LIMIT:
                break
            continue
        failures = 0

        if not detail["date"]:
            report["detail_failed"].append(f"{source}（登場日がありません: {c['url']}）")
            continue
        d = to_date(detail["date"])
        if since is not None and d < since:
            old += 1
            report["older_unregistered"].append(f'{d.isoformat()} {source}')
            if old >= OLD_LIMIT:
                break
            continue
        old = 0

        kc = detail["kind"] or c["kind"]
        kind = KIND_OF[kc]
        if registered(kind):
            continue
        entry = excluded_entry(kind)
        if entry:
            skip(entry)
            continue
        if not detail["rarity"]:
            report["detail_failed"].append(f"{source}（レアリティがありません: {c['url']}）")
            continue
        label = f'{d.isoformat()} {kind[:-4]} {detail["rarity"]} {source}'
        twin = _same_day_twin(cards, kind, idols, d.isoformat(), name)
        if twin:
            report["fuzzy_candidates"].append(f'{label} ≈ 【{twin["name"]}】（{twin["id"]}）（未追加・要確認）')
            continue
        for x in existing:
            if x["kind"] == kind and set(idols) & set(x["tags"]) and similar(name, x["name"]) >= FUZZY:
                report["fuzzy_candidates"].append(f'{label} ≈ 【{x["name"]}】（{x["id"]}）追加した')
        card_id = make_id(kind, idols, d, name, master=master)
        if card_id in ids:
            raise ValueError(f"ID が重複しています: {card_id}")
        ids.add(card_id)
        card = dict(id=card_id, kind=kind, rarity=detail["rarity"], name=name, date=d.isoformat(),
                    tags=list(idols))
        coll = [t for t in c["colls"] if t in master["collections"]]
        if coll:
            card["coll"] = coll
        card["link"] = c["url"]
        cards.append(card)
        report["added"].append(label)
        if kind == S:
            report["needs_commu_check"].append(label)


def sync_catalog(wiki, brilliant, gamedbs, *, data_dir=DATA_DIR, registry_path=REGISTRY_PATH,
                 window_days=30, dry_run=False, detail_fetcher=None):
    """data_dir の cards.yaml を更新する。戻り値は (updated_cards, sprite_plan, report)。

    window_days は、登録済みカードの最新実装日の何日前以降を追加対象にするか（None なら全期間）。
    wiki が None なら BRILLI@NT フォールバックモード。新規カードは BRILLI@NT の詳細ページから
    追加し（detail_fetcher(url) で取得）、wiki に依存する処理はしない。
    """
    fallback = wiki is None
    data_dir = Path(data_dir)
    cards_path = data_dir / "cards.yaml"
    cards = load_yaml(cards_path)
    if not cards:
        raise FileNotFoundError(f"カード一覧を読み込めません: {cards_path}")
    scenarios = load_yaml(data_dir / "scenarios.yaml", [])
    curation = load_yaml(data_dir / "curation.yaml", {})
    registry = load_json(registry_path)
    if not registry:
        raise FileNotFoundError(f"registry.json を読み込めません: {registry_path}")
    images = registry["images"]
    master = load_master(data_dir / "master.yaml")
    excluded_path = data_dir / EXCLUDED_FILE
    loaded_excluded = load_yaml(excluded_path, [])
    excluded = {_excluded_key(e["kind"], e["idol"], e["name"]): dict(e, date=iso(e.get("date")))
                for e in loaded_excluded}

    cards = [dict(c, date=iso(c.get("date")), tags=split_tags(c.get("tags"))) for c in cards]
    wiki_cards = [] if fallback else wiki["cards"]  # 空なら wiki に依存する処理は何もしない

    report = dict(mode="brilliant_fallback" if fallback else "full", needs_commu_check=[], detail_failed=[],
                  removed_no_commu=[], kept_no_commu_with_curation=[], added=[], excluded_no_commu=[],
                  fuzzy_candidates=[], older_unregistered=[], coll_changed=[], links_added=0,
                  fuzzy_matches=[], new_events=[], unlisted_pickups=[], no_image=[], skipped_excluded=[])
    _update_excluded(excluded, wiki_cards)

    def wiki_pool(kc, idol):
        return [c for c in wiki_cards if c["kind"] == kc and c["idol"] == idol]

    # ---- 0. コミュのないサポートカードを外す ----
    kept = []
    for x in cards:
        if x["kind"] == S and x["tags"]:
            same = [w for w in wiki_pool("S", x["tags"][0]) if _key(w["name"]) == _key(x["name"])]
            if same and all(w.get("commu") == 0 for w in same):
                label = _label(x["date"], x["name"], x["tags"][0])
                if x["id"] not in curation:
                    report["removed_no_commu"].append(label)
                    continue
                report["kept_no_commu_with_curation"].append(label)
        kept.append(x)
    cards = kept

    # ---- 1. 新しいカード ----
    dates = [to_date(x["date"]) for x in cards if x["kind"] in CARD_KINDS and x["date"]]
    since = max(dates) - datetime.timedelta(days=window_days) if dates and window_days is not None else None
    ids = {x["id"] for x in cards}
    existing = list(cards)  # 近似一致の相手は、実行前から登録されているカードだけ
    for c in sorted(wiki_cards, key=lambda c: (c["date"], c["kind"], c["idol"], c["name"])):
        kind, idol = KIND_OF[c["kind"]], c["idol"]
        if any(x["kind"] == kind and idol in x["tags"] and _key(x["name"]) == _key(c["name"]) for x in cards):
            continue
        d = to_date(c["date"])
        in_window = since is None or d >= since
        label = f'{c["date"]} {kind[:-4]} {c["rarity"]} 【{c["name"]}】{idol}'
        if kind == S and not c.get("commu"):
            if in_window:
                report["excluded_no_commu"].append(label)
            continue
        twin = _same_day_twin(cards, kind, [idol], d.isoformat(), c["name"]) if in_window else None
        if twin:
            report["fuzzy_candidates"].append(f'{label} ≈ 【{twin["name"]}】（{twin["id"]}）（未追加・要確認）')
            continue
        for x in existing:
            if x["kind"] == kind and idol in x["tags"] and similar(c["name"], x["name"]) >= FUZZY:
                report["fuzzy_candidates"].append(
                    f'{label} ≈ 【{x["name"]}】（{x["id"]}）{"追加した" if in_window else "未追加"}')
        if not in_window:
            report["older_unregistered"].append(label)
            continue
        name = normalize_title(c["name"])
        card_id = make_id(kind, [idol], d, name, master=master)
        if card_id in ids:
            raise ValueError(f"ID が重複しています: {card_id}")
        ids.add(card_id)
        cards.append(dict(id=card_id, kind=kind, rarity=c["rarity"], name=name, date=d.isoformat(), tags=[idol]))
        report["added"].append(label)

    if fallback:
        _add_from_brilliant(cards, brilliant, since, master, detail_fetcher or fetch_brilliant_card_detail,
                            excluded, report)

    seen = set()
    for x in cards:
        if x["id"] in seen:
            raise ValueError(f"ID が重複しています: {x['id']}")
        seen.add(x["id"])

    # ---- 2. 区分 / 3. カードページ ----
    taken = {}
    for x in cards:
        if x["kind"] in CARD_KINDS and x["tags"]:
            taken.setdefault((x["kind"], x["tags"][0]), set()).add(_key(x["name"]))

    for x in cards:
        if x["kind"] not in CARD_KINDS or not x["tags"]:
            continue
        idol, kc = x["tags"][0], "P" if x["kind"] == P else "S"
        others = taken[(x["kind"], idol)]

        def lookup(source, pool):
            item, fuzzy = _match(x["name"], pool, others)
            if fuzzy:
                report["fuzzy_matches"].append(f'{source}: 【{x["name"]}】≈【{item["name"]}】{idol}')
            return item

        w = lookup("wiki", wiki_pool(kc, idol))
        b = lookup("brilliant", [c for c in brilliant if c["kind"] == kc and idol in c["idols"]])

        if "coll_override" not in (curation.get(x["id"]) or {}):
            coll = []
            if fallback:
                # wiki 由来の区分は上書きせず、空のときだけ補う
                if b and not split_tags(x.get("coll")):
                    coll = [t for t in b["colls"] if t in master["collections"]]
            elif w and w.get("gacha") in master["gacha_to_coll"]:
                coll = [master["gacha_to_coll"][w["gacha"]]]
            elif b:
                coll = [t for t in b["colls"] if t in master["brilliant_only_colls"]]
            old = split_tags(x.get("coll"))
            if coll and coll != old:
                report["coll_changed"].append(
                    f'【{x["name"]}】{idol}: {"、".join(old) or "なし"} → {"、".join(coll)}')
                x["coll"] = coll

        if not x.get("link"):
            url = b["url"] if b else None
            if not url:
                g = lookup("gamedbs", [c for c in gamedbs if c["idol"] == idol])
                url = g["url"] if g else None
            if url:
                x["link"] = url
                report["links_added"] += 1

    # ---- 4. 画像のないカード → スプライト計画 ----
    by_url = {_url_key(c["url"]): c for c in brilliant}
    registered = {_url_key(u) for u in images}
    plan = {"brilliant": [], "gamedbs": []}
    for x in cards:
        if x["kind"] not in CARD_KINDS:
            continue
        link = x.get("link")
        name = f'【{x["name"]}】{"・".join(x["tags"])}'
        if not link:
            report["no_image"].append(f"{name}（カードページなし）")
            continue
        if image_of(images, link) is not None or _url_key(link) in registered:
            continue
        b = by_url.get(_url_key(link))
        if b and b.get("thumb"):
            plan["brilliant"].append({"link": link, "img": b["thumb"]})
        elif "imassc.gamedbs.jp" in link:
            plan["gamedbs"].append({"link": link, "page": link})
        else:
            report["no_image"].append(f"{name}（画像の取得元なし: {link}）")

    # ---- 5. 未登録イベント / 未反映ピックアップ ----
    idols = {t for x in cards if x["kind"] in CARD_KINDS for t in x["tags"]}
    events = [(to_date(e["date"]), people_of(e["tags"], idols, units=master["units"]))
              for e in scenarios if e["kind"] == EVENT and e.get("date")]
    oldest = max(d for d, _ in events) - datetime.timedelta(days=60) if events else None
    for c in wiki_cards:
        if c["kind"] != "S" or c.get("rarity") != "SSR" or c.get("get") != "シナリオ":
            continue
        d = to_date(c["date"])
        if oldest and d < oldest:
            continue
        if not any(abs((day - d).days) <= 3 and c["idol"] in people for day, people in events):
            report["new_events"].append(f'{c["date"]} 報酬【{c["name"]}】{c["idol"]}')

    listed = {(_key(c["name"]), c["idol"]) for c in wiki_cards}
    known = sorted({c["idol"] for c in wiki_cards}, key=len, reverse=True)
    for pickup in [] if fallback else wiki.get("pickups", []):
        # ガシャ表のセルは説明文が続けて入っていることがあるので、既知のアイドル名で切り出す
        idol = next((i for i in known if pickup["idol"].startswith(i)), None)
        if not idol or (since and to_date(pickup["start"]) < since) or (_key(pickup["name"]), idol) in listed:
            continue
        label = _label(pickup["start"], pickup["name"], idol)
        if label not in report["unlisted_pickups"]:
            report["unlisted_pickups"].append(label)

    _sort_cards(cards)
    report["sprite_plan"] = {k: len(v) for k, v in plan.items()}
    if not dry_run:
        dump_yaml(cards, cards_path)
        new_excluded = _sort_excluded(excluded.values())
        if new_excluded != loaded_excluded:
            dump_yaml(new_excluded, excluded_path)
    return cards, plan, report


def _window(value):
    if value == "all":
        return None
    days = int(value)
    if days < 0:
        raise argparse.ArgumentTypeError("0以上の日数か all を指定してください")
    return days


def main(argv=None):
    # 端末の文字コードで表せない文字（☆など）があっても止まらないようにする
    sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m pipeline.sync_catalog")
    ap.add_argument("--cache-dir", help="取得結果の保存先（--from-cache では読み込み元）")
    ap.add_argument("--from-cache", action="store_true", help="取得せず --cache-dir を読む")
    ap.add_argument("--window-days", type=_window, default=30, help="追加対象の日数。all で全期間（既定: 30）")
    ap.add_argument("--dry-run", action="store_true", help="cards.yaml を書き換えない")
    ap.add_argument("--report", help="報告の JSON 出力先")
    ap.add_argument("--plan", help="sprite_plan の JSON 出力先")
    a = ap.parse_args(argv)
    if a.from_cache and not a.cache_dir:
        ap.error("--from-cache には --cache-dir が必要です")

    data = load_cache(a.cache_dir) if a.from_cache else fetch_all(a.cache_dir)
    _, plan, report = sync_catalog(data["wiki"], data["brilliant"], data["gamedbs"],
                                   window_days=a.window_days, dry_run=a.dry_run)
    if a.plan:
        dump_json(plan, a.plan)
    if a.report:
        dump_json(report, a.report)
    for key, value in report.items():
        if isinstance(value, list):
            print(f"{key}: {len(value)}件")
            for item in value:
                print(f"  {item}")
        else:
            print(f"{key}: {value}")
    if a.dry_run:
        print("（dry-run: cards.yaml は書き換えていません）")


if __name__ == "__main__":
    main()
