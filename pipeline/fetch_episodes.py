"""wiki の各ページから「各話タイトル」を少しずつ集めて data/episodes.yaml に保存する。

使い方:
  python -m pipeline.fetch_episodes                 # 未取得の先頭 20 件
  python -m pipeline.fetch_episodes --kind ev --limit 0
  python -m pipeline.fetch_episodes --ids "p:櫻木真乃:2018-04-24:ほわっとスマイル" --refresh --dry-run

親 ID（cards.yaml / scenarios.yaml の id）ごとに {source, episodes: [{ep, label, title}]} を持つ。
取得に失敗したページと、各話が 0 件のページは episodes.yaml に保存しない。
404 と各話 0 件は data/episodes_state.yaml に記録し、--retry-after-days の間は対象から外す。
parse_* はネットワークに触れない純粋関数。
"""
import argparse
import datetime
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

from .fetch_sources import (MAX_RETRY_AFTER, WIKI_BASE, HttpError, http_get, parse_wiki_list_html,
                            retry_wait)
from .html_dom import parse_html
from .models import DATA_DIR, dump_yaml, kind_code, load_master, load_yaml, norm, split_tags, to_date

EPISODES_FILE = "episodes.yaml"
STATE_FILE = "episodes_state.yaml"
STATE_STATUSES = ("empty", "not_found")
RETRY_AFTER_DAYS = 30
MAX_CONSECUTIVE_429 = 3
EVENT_INDEX_URL = WIKI_BASE + quote("イベント情報")
CARD_LIST_PAGES = {"p": ("P", "プロデュースアイドル一覧"), "s": ("S", "サポートアイドル一覧")}

_HEADING_LEVELS = {f"h{i}": i for i in range(1, 7)}
_EMPTY_TITLES = frozenset(("", "-", "‐", "－", "―", "—", "–", "ー", "なし", "無し"))
_HEADER_TITLES = frozenset(("イベント名", "イベント", "タイトル", "サブタイトル", "コミュ名", "話数"))
_EPISODE_LABEL = re.compile(
    r"^(第\s*[0-9０-９一二三四五六七八九十]+\s*話|オープニング|エンディング|プロローグ|エピローグ"
    r"|共通|True\s*End)(?![A-Za-z])[\s:：・.\-－]*(.*)$", re.I)
_TRUE_END = re.compile(r"true\s*end", re.I)


# ---- DOM の補助 --------------------------------------------------------------
def _is_decoration(node):
    """本文に含めない要素（脚注番号・見出しのアンカー・script / style）。"""
    if node.tag in ("script", "style"):
        return True
    return node.tag == "a" and (node.has_class("anchor") or node.has_class("note_super")
                                or node.attr("href").startswith("#notetext"))


def _text(element):
    """装飾を除いて空白を整えた本文。"""
    out, stack = [], [element]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            out.append(node)
        elif node.tag == "br":
            out.append(" ")
        elif node is element or not _is_decoration(node):
            stack.extend(reversed(node.text_parts))
    return " ".join("".join(out).split()).rstrip(" †¶§")


def _sections(nodes, match, levels=(2, 3)):
    """match(見出し文字列) が真の見出しごとに、次の同レベル以上の見出しまでの要素を返す。"""
    for i, node in enumerate(nodes):
        level = _HEADING_LEVELS.get(node.tag)
        if level not in levels or not match(_text(node)):
            continue
        end = next((j for j in range(i + 1, len(nodes))
                    if _HEADING_LEVELS.get(nodes[j].tag, 99) <= level), len(nodes))
        yield nodes[i + 1:end]


def _top_tables(nodes):
    """nodes に含まれる、他の表に入れ子になっていない表。"""
    return [n for n in nodes
            if n.tag == "table" and (n.parent is None or n.parent.closest("table") is None)]


def _grid(table):
    """rowspan / colspan を展開した行のリスト。結合されたマスには同じセル要素が入る。"""
    rows = [tr for tr in table.find_all("tr") if tr.closest("table") is table]
    grid = [{} for _ in rows]
    for r, tr in enumerate(rows):
        col = 0
        for cell in (c for c in tr.children if c.tag in ("td", "th")):
            while col in grid[r]:
                col += 1
            spans = []
            for name in ("rowspan", "colspan"):
                value = cell.attr(name).strip()
                spans.append(min(max(int(value), 1), 100) if value.isdecimal() else 1)
            for y in range(r, min(r + spans[0], len(rows))):
                for x in range(col, col + spans[1]):
                    grid[y][x] = cell
            col += spans[1]
    return [[row[x] for x in sorted(row)] for row in grid]


def _is_title(title):
    return title not in _EMPTY_TITLES and title not in _HEADER_TITLES and not title.startswith("※")


def _first_column_titles(table):
    titles, seen = [], set()
    for row in _grid(table):
        if not row or id(row[0]) in seen:
            continue
        seen.add(id(row[0]))
        if row[0].closest("thead") is None:
            title = _text(row[0])
            if _is_title(title):
                titles.append(title)
    return titles


def _number(episodes):
    """[(label, title)] に ep を振る。label が None なら順に「第N話」。"""
    out, story = [], 0
    for i, (label, title) in enumerate(episodes, 1):
        if label is None:
            story += 1
            label = f"第{story}話"
        out.append({"ep": f"ep{i:02d}", "label": label, "title": title})
    return out


def _split_label(text):
    """"第1話 タイトル" を (label, title) に分ける。区分がなければ (None, text)。"""
    m = _EPISODE_LABEL.match(text)
    return (m.group(1), m.group(2).strip()) if m and m.group(2).strip() else (None, text)


# ---- パーサ ------------------------------------------------------------------
def parse_p_card_episodes(html_text):
    """P カードの「アイドルイベント」の各話。直後の表に True End があれば、その話は True End。"""
    nodes = parse_html(html_text).find_all()
    for section in _sections(nodes, lambda t: "アイドルイベント" in t):
        tag = next((t for t in ("h4", "h3") if any(n.tag == t for n in section)), None)
        episodes = []
        for i, node in enumerate(section):
            if node.tag != tag:
                continue
            title = _text(node)
            if not _is_title(title):
                continue
            table = None
            for following in section[i + 1:]:
                if following.tag in _HEADING_LEVELS:
                    break
                if following.tag == "table":
                    table = following
                    break
            true_end = table is not None and _TRUE_END.search(_text(table))
            episodes.append(("True End" if true_end else None, title))
        if episodes:
            return _number(episodes)
    return []


def parse_s_card_episodes(html_text):
    """サポートカードの「サポートイベント」の表の 1 列目。"""
    nodes = parse_html(html_text).find_all()
    for section in _sections(nodes, lambda t: "サポートイベント" in t):
        tables = _top_tables(section)
        titles = _first_column_titles(tables[0]) if tables else []
        if titles:
            return _number([(None, t) for t in titles])
    return []


def _event_table_episodes(tables):
    """話数・タイトルの列から [(label, title)]。見出し行のある表があれば、その表だけを使う。"""
    grids = [g for g in (_grid(t) for t in tables) if g]
    picked = []
    for grid in grids:
        header = [re.sub(r"\s+", "", _text(c)) for c in grid[0]]
        i_label = next((i for i, h in enumerate(header) if "話数" in h or h == "話"), None)
        i_title = next((i for i, h in enumerate(header) if "タイトル" in h), None)
        if i_title is not None:
            picked.append((grid[1:], i_label, i_title))
    if not picked and grids:
        picked = [(grids[0], 0, 1)]

    episodes, seen = [], set()
    for rows, i_label, i_title in picked:
        for row in rows:
            if i_title >= len(row) or id(row[i_title]) in seen:
                continue
            cell = row[i_title]
            seen.add(id(cell))
            label_cell = row[i_label] if i_label is not None and i_label < len(row) else None
            title = _text(cell)
            if label_cell is cell or not _is_title(title):  # 全幅の注記行などは除く
                continue
            label = _text(label_cell) if label_cell is not None else ""
            episodes.append((label if label not in _EMPTY_TITLES else None, title))
    return episodes


def _event_fallback_episodes(section):
    """表がない場合: 小見出し、なければ話数で始まるリスト項目。"""
    headings = [_text(n) for n in section if n.tag in ("h3", "h4")]
    if headings:
        return [_split_label(t) for t in headings if _is_title(t)]
    items = [_split_label(_text(n)) for n in section if n.tag == "li" and n.find("li") is None]
    return [(label, title) for label, title in items if label and _is_title(title)]


def parse_event_episodes(html_text):
    """イベントページの「イベントストーリー」「ストーリー」の各話。"""
    nodes = parse_html(html_text).find_all()
    for keyword in ("イベントストーリー", "ストーリー"):
        for section in _sections(nodes, lambda t: keyword in t):
            tables = _top_tables(section)
            episodes = _event_table_episodes(tables) if tables else _event_fallback_episodes(section)
            if episodes:
                return _number(episodes)
    return []


def parse_wing_episodes_from_p_card(html_text):
    """P カードの「プロデュースイベント」→「W.I.N.G.編」の各話（小見出し、なければ表の 1 列目）。"""
    nodes = parse_html(html_text).find_all()
    for produce in _sections(nodes, lambda t: "プロデュースイベント" in t):
        for wing in _sections(produce, lambda t: "wing" in norm(t), levels=(3, 4, 5)):
            titles = [_text(n) for n in wing if n.tag in _HEADING_LEVELS]
            titles = [t for t in titles if _is_title(t)]
            if not titles:
                tables = _top_tables(wing)
                titles = _first_column_titles(tables[0]) if tables else []
            if titles:
                return _number([(None, t) for t in titles])
    return []


def _event_key(name):
    return norm(name) or str(name).strip()


def parse_event_index_links(html_text):
    """「イベント情報」ページから {正規化したイベント名: 個別ページの絶対URL}。表の中のリンクを優先する。"""
    anchors = parse_html(html_text).find_all("a")
    anchors.sort(key=lambda a: a.closest("table") is None)  # 安定ソート
    base = urlsplit(WIKI_BASE)
    links = {}
    for a in anchors:
        name, href = _text(a), a.attr("href").strip()
        if not name or name in ("?", "？") or not href or href.startswith("#"):
            continue
        url = urljoin(EVENT_INDEX_URL, href).split("#")[0]
        parts = urlsplit(url)
        if (parts.netloc != base.netloc or parts.query or not parts.path.startswith(base.path)
                or parts.path == base.path):
            continue
        links.setdefault(_event_key(name), url)
    return links


PARSERS = {"p": parse_p_card_episodes, "s": parse_s_card_episodes, "ev": parse_event_episodes}


# ---- 取得 --------------------------------------------------------------------
class Aborted(RuntimeError):
    """429 が続くので、これ以上アクセスしない。"""


class Fetcher:
    """間隔を空けて取得し、連続する 429 を数える。

    429 だけをここで再試行する（http_get には再試行させず、429 の回数を正確に数える）。
    他の失敗は HttpError のまま返し、次回の実行に任せる。
    """

    def __init__(self, delay):
        self.delay = delay
        self.consecutive_429 = 0

    def get(self, url):
        while True:
            try:
                html = http_get(url, retries=0, delay=self.delay)
            except HttpError as e:
                if e.status != 429:
                    self.consecutive_429 = 0
                    raise
                self.consecutive_429 += 1
                if self.consecutive_429 >= MAX_CONSECUTIVE_429:
                    raise Aborted(f"429 が {MAX_CONSECUTIVE_429} 回続いたので中断します。") from e
                if (e.retry_after or 0) > MAX_RETRY_AFTER:
                    raise Aborted(f"Retry-After が長すぎる（{e.retry_after}秒）ので中断します。") from e
                wait = retry_wait(429, self.consecutive_429 - 1, e.retry_after)
                print(f"429: {wait}秒待ちます", file=sys.stderr)
                time.sleep(wait)
                continue
            self.consecutive_429 = 0
            return html


def load_targets(data_dir, kind="all", master=None):
    """cards.yaml と scenarios.yaml から取得対象 [{id, kind, name, idol}] を作る。"""
    master = master or load_master()
    wanted = ("p", "s", "ev") if kind == "all" else (kind,)
    targets = []
    for filename in ("cards.yaml", "scenarios.yaml"):
        for row in load_yaml(Path(data_dir) / filename, []):
            code = kind_code(row["kind"], master)
            if code in wanted:
                tags = split_tags(row.get("tags"))
                targets.append({"id": row["id"], "kind": code, "name": str(row["name"]),
                                "idol": tags[0] if tags else ""})
    return targets


def _card_key(kind, idol, name):
    return kind, idol, norm(name) or name.strip()


def _url_index(fetcher, targets):
    """対象の種別に必要な一覧ページだけを読み、(カードのURL, イベントのURL, 読めなかった種別) を返す。"""
    cards, events, unread = {}, {}, set()
    kinds = {t["kind"] for t in targets}
    for code, (list_kind, page) in CARD_LIST_PAGES.items():
        if code not in kinds:
            continue
        try:
            _, rows = parse_wiki_list_html(fetcher.get(WIKI_BASE + quote(page)), list_kind)
        except HttpError as e:
            print(f"警告: 一覧を読めないので、URL は名前から組み立てます: {e}", file=sys.stderr)
            unread.add(code)
            continue
        for c in rows:
            if c["wiki_url"]:
                cards[_card_key(code, c["idol"], c["name"])] = c["wiki_url"]
    if "ev" in kinds:
        try:
            events = parse_event_index_links(fetcher.get(EVENT_INDEX_URL))
        except HttpError as e:
            print(f"警告: イベント情報を読めないので、URL は名前から組み立てます: {e}", file=sys.stderr)
            unread.add("ev")
    return cards, events, unread


def resolve_url(target, card_urls, event_urls):
    if target["kind"] == "ev":
        return event_urls.get(_event_key(target["name"])) or WIKI_BASE + quote(target["name"])
    key = _card_key(target["kind"], target["idol"], target["name"])
    return card_urls.get(key) or WIKI_BASE + quote(f"【{target['name']}】{target['idol']}")


def fetch_episodes(data_dir=DATA_DIR, *, kind="all", ids=None, limit=20, delay=4.0, refresh=False,
                   checkpoint_every=5, dry_run=False, master=None, retry_after_days=RETRY_AFTER_DAYS,
                   today=None):
    """対象ページを取得して episodes.yaml に追記する。戻り値は件数などのサマリ。

    limit は取得を試みるページ数（0 で無制限。一覧ページは数えない）。
    episodes_state.yaml の checked から retry_after_days 日以内の ID は、refresh でなければ取得しない。
    404 と各話 0 件は同ファイルに記録し、取得できた ID は消す。一覧ページを読めなかった種別の 404 は、
    URL の組み立て違いかもしれないので記録しない。
    """
    today = to_date(today) or datetime.date.today()
    path = Path(data_dir) / EPISODES_FILE
    store = load_yaml(path, {})
    state_path = Path(data_dir) / STATE_FILE
    state = load_yaml(state_path, {})
    targets = load_targets(data_dir, kind, master)
    summary = {"saved": [], "empty": [], "failed": [], "unknown_ids": [], "registered": 0, "episodes_added": 0,
               "deferred": 0, "remaining": 0, "aborted": False, "interrupted": False}
    if ids:
        by_id = {t["id"]: t for t in targets}
        summary["unknown_ids"] = [i for i in ids if i not in by_id]
        targets = [by_id[i] for i in dict.fromkeys(ids) if i in by_id]
    if not refresh:
        pending = [t for t in targets if t["id"] not in store]
        summary["registered"] = len(targets) - len(pending)
        targets = [t for t in pending if t["id"] not in state
                   or (today - to_date(state[t["id"]]["checked"])).days > retry_after_days]
        summary["deferred"] = len(pending) - len(targets)
    if limit:
        summary["remaining"] = max(len(targets) - limit, 0)
        targets = targets[:limit]
    if not targets:
        return summary

    saved_state = dict(state)

    def save():
        nonlocal saved_state
        if dry_run:
            return
        if unsaved:
            dump_yaml({k: store[k] for k in sorted(store)}, path)
        if state != saved_state:
            dump_yaml({k: state[k] for k in sorted(state)}, state_path)
            saved_state = dict(state)

    def record(item_id, status):
        state[item_id] = {"status": status, "checked": today.isoformat()}

    unsaved = 0
    fetcher = Fetcher(delay)
    try:
        card_urls, event_urls, unread = _url_index(fetcher, targets)
        for n, target in enumerate(targets, 1):
            url = resolve_url(target, card_urls, event_urls)
            try:
                episodes = PARSERS[target["kind"]](fetcher.get(url))
            except HttpError as e:
                summary["failed"].append(target["id"])
                print(f"警告: {target['id']}: {e}", file=sys.stderr)
                if e.status == 404 and target["kind"] not in unread:
                    record(target["id"], "not_found")
                continue
            if not episodes:
                summary["empty"].append(target["id"])
                print(f"警告: {target['id']}: 各話が見つかりません: {url}", file=sys.stderr)
                record(target["id"], "empty")
                continue
            state.pop(target["id"], None)
            store[target["id"]] = {"source": url, "episodes": episodes}
            summary["saved"].append(target["id"])
            summary["episodes_added"] += len(episodes)
            unsaved += 1
            print(f"[{n}/{len(targets)}] {target['id']}: {len(episodes)}話")
            if checkpoint_every > 0 and unsaved >= checkpoint_every:
                save()
                unsaved = 0
    except Aborted as e:
        summary["aborted"] = True
        print(f"中断: {e}", file=sys.stderr)
    except KeyboardInterrupt:
        summary["interrupted"] = True
        print("中断: 取得済みの分を保存します。", file=sys.stderr)
    finally:
        save()
    return summary


def _non_negative(kind):
    def convert(text):
        value = kind(text)
        if not value >= 0:
            raise argparse.ArgumentTypeError(f"0 以上を指定してください: {text}")
        return value
    return convert


def main(argv=None, data_dir=DATA_DIR):
    sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m pipeline.fetch_episodes")
    ap.add_argument("--limit", type=_non_negative(int), default=20, help="取得する最大件数（0 で無制限）")
    ap.add_argument("--delay", type=_non_negative(float), default=4.0, help="リクエスト間の待機秒数")
    ap.add_argument("--kind", choices=("p", "s", "ev", "all"), default="all")
    ap.add_argument("--ids", help="取得する ID（カンマ区切り）。取得済みなら --refresh も必要")
    ap.add_argument("--refresh", action="store_true", help="取得済みの ID も再取得する")
    ap.add_argument("--checkpoint-every", type=_non_negative(int), default=5,
                    help="この件数ごとに保存する（0 なら最後だけ）")
    ap.add_argument("--dry-run", action="store_true", help="ファイルに書き込まない")
    ap.add_argument("--retry-after-days", type=_non_negative(int), default=RETRY_AFTER_DAYS,
                    help="404・各話なしだった ID を再取得しない日数（既定: 30）")
    a = ap.parse_args(argv)
    ids =[i.strip() for i in a.ids.split(",") if i.strip()] if a.ids is not None else None
    if ids is not None and not ids:
        ap.error("--ids が空です")

    s = fetch_episodes(data_dir, kind=a.kind, ids=ids, limit=a.limit, delay=a.delay, refresh=a.refresh,
                       checkpoint_every=a.checkpoint_every, dry_run=a.dry_run,
                       retry_after_days=a.retry_after_days)
    for i in s["unknown_ids"]:
        print(f"警告: 対象にない ID です: {i}", file=sys.stderr)
    print(f"{'（dry-run）' if a.dry_run else ''}取得 {len(s['saved'])}件 / 各話なし {len(s['empty'])}件 / "
          f"失敗 {len(s['failed'])}件 / 取得済みで対象外 {s['registered']}件 / 上限超えで未着手 {s['remaining']}件 / "
          f"再試行待ち {s['deferred']}件")
    if s["interrupted"]:
        return 130
    return 1 if s["aborted"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
