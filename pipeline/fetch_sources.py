"""wiki・BRILLI@NT・シャニマスギャラリーを直接 HTTP で取得する。

使い方:
  python -m pipeline.fetch_sources --cache-dir work

scripts/browser/scrape_*.js の移植。parse_* はネットワークに触れない純粋関数。
"""
import argparse
import datetime
import gzip
import http.client
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

from .html_dom import parse_html
from .models import dump_json, load_json, load_master

WIKI_BASE = "https://wikiwiki.jp/shinycolors/"
BRILLIANT_ORIGIN = "https://brilliant.avalon-studio.work"
GAMEDBS_ORIGIN = "https://imassc.gamedbs.jp"

USER_AGENT = "Mozilla/5.0 (compatible; shinycolors-commu-pipeline/1.0)"

# これを下回ったら、サイトの構造変更や障害とみなす
MIN_WIKI_P = 100
MIN_WIKI_S = 100
MIN_BRILLIANT = 200
MIN_GAMEDBS = 100

GAMEDBS_MISS_LIMIT = 3   # 連続でこの回数 404・空ページなら打ち切る
GAMEDBS_MAX_ID = 300     # 暴走防止

MAX_RETRY_AFTER = 600    # これより長い Retry-After を指定されたら、待たずに諦める（秒）

CACHE_FILES = {"wiki": "wiki.json", "brilliant": "brilliant.json", "gamedbs": "gamedbs.json"}


class HttpError(RuntimeError):
    """取得に失敗した。status は HTTP ステータス（通信エラーなら None）。

    retry_after は 429 の Retry-After ヘッダの秒数（指定がなければ None）。
    """

    def __init__(self, url, status, reason, retry_after=None):
        super().__init__(f"取得に失敗しました: {url} ({status or '通信エラー'} {reason})")
        self.url = url
        self.status = status
        self.retry_after = retry_after


# ---- HTTP ------------------------------------------------------------------
_last_request = 0.0


def _encode_url(url):
    """日本語などを %エンコードする。エンコード済みの部分はそのまま。"""
    return quote(url, safe=":/?#[]@!$&'()*+,;=%~")


def _retry_after_seconds(headers):
    """Retry-After ヘッダの秒数。ないか秒数でなければ None。"""
    value = str((headers.get("Retry-After") if headers else None) or "").strip()
    return int(value) if re.fullmatch(r"[0-9]+", value) else None


def retry_wait(status, attempt, retry_after=None):
    """attempt 回目（0 始まり）の失敗のあと、再試行まで待つ秒数。"""
    if status == 429:
        return retry_after if retry_after is not None else max(15, 5 * (2 ** attempt))
    return 2 ** attempt


def http_get(url, timeout=20, retries=3, delay=0.3):
    """GET して本文を文字列で返す。

    2xx 以外は HttpError。通信エラー・408・429・5xx は指数バックオフで retries 回まで再試行する。
    429 は Retry-After の秒数（なければ 15 秒以上）待つ。MAX_RETRY_AFTER を超える指定なら再試行しない。
    前のリクエストから delay 秒は空ける。
    """
    global _last_request
    request = urllib.request.Request(_encode_url(url), headers={
        "User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml", "Accept-Language": "ja"})
    for attempt in range(retries + 1):
        wait = _last_request + delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as res:
                if not 200 <= res.status < 300:
                    raise HttpError(url, res.status, res.reason)
                body = res.read()
                if res.headers.get("Content-Encoding", "").lower() == "gzip":
                    body = gzip.decompress(body)
                charset = res.headers.get_content_charset() or "utf-8"
            return body.decode(charset, errors="replace")
        except urllib.error.HTTPError as e:
            retry_after = _retry_after_seconds(e.headers) if e.code == 429 else None
            error = HttpError(url, e.code, e.reason, retry_after)
            e.close()
            retryable = e.code in (408, 429) or e.code >= 500
        except (OSError, http.client.HTTPException) as e:  # URLError・タイムアウトは OSError
            error = HttpError(url, None, e)
            retryable = True
        finally:
            _last_request = time.monotonic()
        if not retryable or attempt == retries or (error.retry_after or 0) > MAX_RETRY_AFTER:
            raise error
        time.sleep(retry_wait(error.status, attempt, error.retry_after))


def _meta_refresh_target(doc, base_url):
    """<meta http-equiv="refresh" content="0;URL=..."> の飛び先（絶対URL）。なければ None。"""
    for meta in doc.find_all("meta"):
        if meta.attr("http-equiv").lower() == "refresh":
            m = re.search(r"url\s*=\s*['\"]?([^'\"]+)", meta.attr("content"), re.I)
            if m:
                return urljoin(base_url, m.group(1).strip())
    return None


def _get_following_refresh(url, max_hops=5):
    """meta refresh をたどって (最終URL, HTML) を返す。"""
    for _ in range(max_hops):
        html = http_get(url)
        target = _meta_refresh_target(parse_html(html), url)
        if not target or target == url:
            return url, html
        url = target
    raise RuntimeError(f"meta refresh が終わりません: {url}")


# ---- wiki ------------------------------------------------------------------
_REFLECT = re.compile(r"([0-9]{4})/([0-9]{2})/([0-9]{2})実装分まで反映済み")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_CARD_CELL = re.compile(r"^【(.*)】(.*?)(\*[0-9]+)?$", re.S)
_PICKUP = re.compile(r"【[^】]+】[^\s【]+")


def _strip_spaces(s):
    return re.sub(r"\s+", "", s or "")


def _rows_of(table):
    """この表の行（入れ子の表の行は含めない）。"""
    return [tr for tr in table.find_all("tr") if tr.closest("table") is table]


def _cells_of(tr):
    return [c for c in tr.children if c.tag in ("td", "th")]


def _card_url(cell):
    """カード名セルの最初のリンクの絶対URL。リンクなし・未作成（?）・ページ内リンクは ""。"""
    a = cell.find("a")
    href = a.attr("href").strip() if a else ""
    if (not href or href.startswith("#") or a.text.strip() in ("?", "？")
            or "cmd=edit" in href or "plugin=newpage" in href):
        return ""
    return _encode_url(urljoin(WIKI_BASE, href))


def parse_wiki_list_html(html_text, kind):
    """アイドル一覧ページを解析する。kind は "P" か "S"。戻り値は (反映済みの日付, カードのリスト)。"""
    doc = parse_html(html_text)
    m = _REFLECT.search((doc.find("body") or doc).text)
    reflect = "-".join(m.groups()) if m else ""

    cards = []
    for table in doc.find_all("table"):
        if table.parent.closest("table") is not None:
            continue
        rows = _rows_of(table)
        if not rows:
            continue
        header = [_strip_spaces(c.text) for c in _cells_of(rows[0])]
        if not header or "カード名" not in header[0]:
            continue

        def column(match):
            return next((i for i, h in enumerate(header) if match(h)), -1)

        i_date = column(lambda h: h == "追加日")
        i_commu = column(lambda h: "コミュ" in h)
        i_gacha = column(lambda h: re.search(r"ガシャ種別|^ガシャ$", h))
        i_get = column(lambda h: h == "入手")
        heading = table.prev_heading()
        rm = re.match(r"(UR|SSR|SR|R)", heading.text.strip()) if heading else None
        rarity = rm.group(1) if rm else ""

        for tr in rows[1:]:
            cells = _cells_of(tr)
            c = [x.text.strip() for x in cells]
            if not c or len(c) < len(header) - 1:
                continue

            def cell(i):
                return c[i] if 0 <= i < len(c) else ""

            name = _CARD_CELL.match(c[0])
            date = cell(i_date if i_date >= 0 else len(c) - 1).replace("/", "-")
            if not name or not _ISO_DATE.fullmatch(date):
                continue
            commu = cell(i_commu)
            cards.append({
                "kind": kind, "rarity": rarity, "name": name.group(1).strip(),
                "idol": _strip_spaces(name.group(2)).rstrip("?？"), "date": date,
                "commu": int(commu) if re.fullmatch(r"[0-9]+", commu) else None,
                "gacha": cell(i_gacha), "get": cell(i_get), "wiki_url": _card_url(cells[0]),
            })
    return reflect, cards


def parse_wiki_gasha_html(html_text):
    """ガシャページのピックアップ [{name, idol, start}]。

    idol の後ろに説明文が続くことがある（使う側で既知のアイドル名に切り詰める）。
    """
    pickups, seen = [], set()
    for tr in parse_html(html_text).find_all("tr"):
        text = tr.text
        d = re.search(r"([0-9]{4})/([0-9]{2})/([0-9]{2})", text)
        if not d:
            continue
        start = "-".join(d.groups())
        for s in _PICKUP.findall(text):
            m = re.match(r"^【(.*)】(.*)$", s, re.S)
            if m and (m.group(1), m.group(2), start) not in seen:
                seen.add((m.group(1), m.group(2), start))
                pickups.append({"name": m.group(1), "idol": m.group(2), "start": start})
    return pickups


# ---- wiki: イベント情報 / コミュ実装順 ----------------------------------------
EVENT_PAGE, COMMU_ORDER_PAGE = "イベント情報", "コミュ実装順"

_YMD = re.compile(r"([0-9]{4})\s*[/\-.年]\s*([0-9]{1,2})\s*[/\-.月]\s*([0-9]{1,2})")
_FOOTNOTE = re.compile(r"(\s*\*[0-9]+)+$")
_REWARD = re.compile(r"【([^】]*)】\s*([^【】]*)")
_EMPTY_MARKS = frozenset(("", "-", "－", "―", "—", "×"))

_UNIT_ALIASES = {"イルミネ": "イルミネーションスターズ", "放クラ": "放課後クライマックスガールズ",
                 "アルスト": "アルストロメリア", "ストレイ": "ストレイライト", "コメ": "コメティック"}
_GIVEN_NAMES = ("真乃 灯織 めぐる 恋鐘 摩美々 咲耶 結華 霧子 果穂 智代子 樹里 凛世 夏葉 甘奈 甜花 千雪 "
                "あさひ 冬優子 愛依 透 円香 小糸 雛菜 にちか 美琴 ルカ 羽那 はるき はづき").split()
_EXTRA_PEOPLE = {"はづき": "七草はづき", "七草はづき": "七草はづき", "天井": "天井努", "天井努": "天井努"}

_MAIN_STORIES = ("W.I.N.G.", "ファン感謝祭", "G.R.A.D.", "Landing point", "S.T.E.P.", 'say "Halo"')


def _grid(table):
    """表を rowspan / colspan を展開したセルの2次元リストにする。"""
    def span(cell, name):
        value = cell.attr(name).strip()
        return min(max(int(value), 1), 200) if re.fullmatch(r"[0-9]+", value) else 1

    grid, pending = [], {}  # pending: 列 → (残りの行数, セル)
    for tr in _rows_of(table):
        row, col, cells = [], 0, list(_cells_of(tr))
        while cells or any(k >= col for k in pending):
            if col in pending:
                left, cell = pending.pop(col)
                if left > 1:
                    pending[col] = (left - 1, cell)
                row.append(cell)
                col += 1
            elif cells:
                cell = cells.pop(0)
                for _ in range(span(cell, "colspan")):
                    if span(cell, "rowspan") > 1:
                        pending[col] = (span(cell, "rowspan") - 1, cell)
                    row.append(cell)
                    col += 1
            else:
                row.append(None)
                col += 1
        grid.append(row)
    return grid


def _top_tables(doc):
    return [t for t in doc.find_all("table") if t.parent.closest("table") is None]


def _cell_text(row, i):
    cell = row[i] if 0 <= i < len(row) else None
    return re.sub(r"\s+", " ", cell.text).strip() if cell is not None else ""


def _title(text):
    return _FOOTNOTE.sub("", text).strip()


def _first_date(text):
    """文字列の最初の年月日を "YYYY-MM-DD" にする。なければ ""。"""
    m = _YMD.search(text)
    if not m:
        return ""
    try:
        return datetime.date(*map(int, m.groups())).isoformat()
    except ValueError:
        return ""


def _reward_of(note, idols):
    """備考の「【カード名】アイドル名」を (カード名, アイドル名) にする。なければ ("", "")。"""
    found = []
    for name, rest in _REWARD.findall(note):
        packed = _strip_spaces(rest)
        idol = next((i for i in idols if packed.startswith(i)), None)
        if idol:
            return name.strip(), idol
        m = re.match(r"[^\s（()）/／、,*]+", rest.strip())
        if m and m.group().rstrip("?？"):
            found.append((name.strip(), m.group().rstrip("?？")))
    return found[0] if found else ("", "")


def parse_wiki_events_html(html_text):
    """イベント情報ページから、復刻でないシナリオイベントを返す。

    戻り値は [{date（開始日）, name, reward_name, reward_idol}]。
    """
    idols = [m for members in load_master()["units"].values() for m in members]
    out, seen = [], set()
    for table in _top_tables(parse_html(html_text)):
        columns = None
        for row in _grid(table):
            texts = [_strip_spaces(_cell_text(row, i)) for i in range(len(row))]
            if {"期間", "イベント名", "系統"} <= set(texts):
                columns = {h: texts.index(h) for h in ("期間", "イベント名", "系統", "備考") if h in texts}
                continue
            if columns is None:
                continue
            date = _first_date(_cell_text(row, columns["期間"]))
            name = _title(_cell_text(row, columns["イベント名"]))
            if (not date or not name or "【復刻】" in name
                    or _strip_spaces(_title(_cell_text(row, columns["系統"]))) != "シナリオ"):
                continue
            reward_name, reward_idol = _reward_of(_cell_text(row, columns.get("備考", -1)), idols)
            if (date, name) not in seen:
                seen.add((date, name))
                out.append({"date": date, "name": name, "reward_name": reward_name, "reward_idol": reward_idol})
    return out


def _column_names(units):
    """コミュ実装順の列見出し → 正規のユニット名・フルネーム。"""
    names = dict(_UNIT_ALIASES)
    names.update({u: u for u in units})
    for member in (m for members in units.values() for m in members):
        names[member] = member
        given = next((g for g in _GIVEN_NAMES if member.endswith(g)), None)
        if given:
            names[given] = member
    names.update(_EXTRA_PEOPLE)
    return names


def _collapse_units(marked, units):
    """ユニット全員がそろっていればユニット名にまとめる。並びは列の順。"""
    full = {u for u, ms in units.items() if u in marked or set(ms) <= set(marked)}
    unit_of = {m: u for u, ms in units.items() for m in ms}
    out = []
    for name in marked:
        tag = unit_of[name] if unit_of.get(name) in full else name
        if tag not in out:
            out.append(tag)
    return out


def _main_story_name(name):
    """本編の名称を data/scenarios.yaml の表記にする。"""
    name = re.sub(r"[“”＂]", '"', name)
    name = re.sub(r"\s*編$", "", name).strip()
    key = _strip_spaces(name).rstrip(".").lower()
    return next((s for s in _MAIN_STORIES if _strip_spaces(s).rstrip(".").lower() == key), name)


def parse_wiki_commu_order_html(html_text):
    """コミュ実装順ページから、イベントと本編の行を返す。

    戻り値は [{date, kind, name, tags}]。表をまたいだ統合はしない。
    """
    units = load_master()["units"]
    names = _column_names(units)
    kinds = {"イベント": "イベントシナリオ", "本編": "プロデュースシナリオ"}
    out = []
    for table in _top_tables(parse_html(html_text)):
        grid = _grid(table)
        columns, in_header, started = {}, False, False
        for row in grid:
            texts = [_strip_spaces(_cell_text(row, i)) for i in range(len(row))]
            is_head = texts[:3] == ["実装日", "種別", "名称"]
            date = _first_date(_cell_text(row, 0))
            if not started:
                if not is_head:
                    if not columns:
                        continue
                    if not date:  # 2段目の見出し（rowspan がない場合）
                        is_head = True
                started, in_header = not is_head, is_head
            if in_header and is_head:
                for i, text in enumerate(texts):
                    name = names.get(_title(text))
                    # 下の段（アイドル名）を、上の段（colspan のユニット名）より優先する
                    if name and (name not in units or columns.get(i) is None):
                        columns[i] = name
                columns.setdefault(-1, None)  # 見出しを見つけた印
                continue
            kind = kinds.get(_strip_spaces(_cell_text(row, 1)))
            name = _title(_cell_text(row, 2))
            if not date or not kind or not name or "【復刻】" in name:
                continue
            if kind == "プロデュースシナリオ":
                name = _main_story_name(name)
            marked = [n for i, n in sorted(columns.items()) if i >= 0 and
                      _strip_spaces(_cell_text(row, i)) not in _EMPTY_MARKS]
            out.append({"date": date, "kind": kind, "name": name, "tags": _collapse_units(marked, units)})
    return out


def fetch_wiki():
    """{support_reflect, produce_reflect, cards, pickups, events, commu_order} を返す。

    events と commu_order は取得や解析に失敗しても例外にせず、警告を出して空リストにする。
    """
    def page(name):
        return http_get(WIKI_BASE + quote(name))

    out = {"support_reflect": "", "produce_reflect": "", "cards": [], "pickups": []}
    for kind, name, key in (("P", "プロデュースアイドル一覧", "produce_reflect"),
                            ("S", "サポートアイドル一覧", "support_reflect")):
        out[key], cards = parse_wiki_list_html(page(name), kind)
        out["cards"].extend(cards)

    counts = {k: sum(c["kind"] == k for c in out["cards"]) for k in ("P", "S")}
    if counts["P"] < MIN_WIKI_P or counts["S"] < MIN_WIKI_S:
        raise RuntimeError(f"wiki のカードが少なすぎます（P={counts['P']}, S={counts['S']}）。"
                           "ページ構造の変更か障害の可能性があります。")
    out["pickups"] = parse_wiki_gasha_html(page("ガシャ"))

    for key, name, parse in (("events", EVENT_PAGE, parse_wiki_events_html),
                             ("commu_order", COMMU_ORDER_PAGE, parse_wiki_commu_order_html)):
        try:
            out[key] = parse(page(name))
        except Exception as e:
            print(f"警告: wiki の「{name}」を取得できません: {e}", file=sys.stderr)
            out[key] = []
            continue
        if not out[key]:
            print(f"警告: wiki の「{name}」から1件も読めません。ページ構造が変わった可能性があります。",
                  file=sys.stderr)
    return out


# ---- BRILLI@NT --------------------------------------------------------------
def parse_brilliant_html(html_text, base_url=BRILLIANT_ORIGIN + "/card/", year=None):
    """年別カード一覧を解析して [{url, name, idols, colls, kind, thumb}] を返す。

    year を渡すと各項目に year も含める。
    URL はブラウザの new URL().href と同じように %エンコードする（registry.json のキーに合わせる）。
    """
    def absolute(href):
        return _encode_url(urljoin(base_url, href.strip()))

    out = []
    for card in parse_html(html_text).find_all(cls="card"):
        titles = card.find_all(cls="card-title")
        a = next((x for x in (t.find("a") for t in titles) if x is not None), None)
        if a is None or not a.attr("href"):
            continue
        meta = "/".join(i.attr("title") for t in titles for i in t.find_all("img"))
        img = card.find("img", cls="img-default")
        src = img.attr("src") if img else ""
        out.append({
            "url": absolute(a.attr("href")),
            "name": a.text.strip(),
            "idols": [_strip_spaces(s.text) for s in card.find_all(cls="idol-tag")],
            "colls": [s.text.strip() for s in card.find_all(cls="attribute-tag")],
            "kind": "P" if "プロデュース" in meta else "S",
            "thumb": absolute(src) if src else "",
        })
        if year is not None:
            out[-1]["year"] = year
    return out


def parse_brilliant_card_detail_html(html_text):
    """カード詳細ページを解析して {rarity, kind, date, idol} を返す。見つからない項目は ""。"""
    out = {"rarity": "", "kind": "", "date": "", "idol": ""}
    for li in parse_html(html_text).find_all("li"):
        label, sep, value = unicodedata.normalize("NFKC", li.text).partition(":")
        label, value = _strip_spaces(label), _strip_spaces(value)
        if not sep:
            continue
        if label == "カードタイプ":
            m = re.search(r"UR|SSR|SR|R", value)
            out["rarity"] = m.group() if m else ""
            out["kind"] = "P" if "プロデュース" in value else "S" if "サポート" in value else ""
        elif label == "登場日":
            m = re.match(r"([0-9]{4})[年/]([0-9]{1,2})[月/]([0-9]{1,2})", value)
            if m:
                try:
                    out["date"] = datetime.date(*map(int, m.groups())).isoformat()
                except ValueError:
                    pass  # 存在しない日付は、見つからなかった扱い
        elif label == "アイドル":
            out["idol"] = value
    return out


def fetch_brilliant_card_detail(url):
    """カード詳細ページを取得して parse_brilliant_card_detail_html の結果を返す。"""
    return parse_brilliant_card_detail_html(http_get(url))


def _year_pages(html_text, base_url):
    urls = (urljoin(base_url, a.attr("href")) for a in parse_html(html_text).find_all("a") if a.attr("href"))
    return {u for u in urls if re.search(r"/card/[0-9]{4}\.html$", urlsplit(u).path)}


def fetch_brilliant():
    """[{url, name, idols, colls, kind, thumb, year}] を返す。"""
    index_url, html = _get_following_refresh(BRILLIANT_ORIGIN + "/card/")
    years = _year_pages(html, index_url)
    if re.search(r"/card/[0-9]{4}\.html$", urlsplit(index_url).path):
        years.add(index_url)  # 飛び先の年は、自分自身へのリンクがないことがある
    fallback = not years
    if fallback:
        this_year = datetime.date.today().year
        years = {f"{BRILLIANT_ORIGIN}/card/{y}.html" for y in range(2018, this_year + 1)}

    cards = {}
    for url in sorted(years):
        try:
            page = http_get(url)
        except HttpError as e:
            # 年を推測した場合だけ、まだないページ（年始の今年分など）を許す
            if fallback and e.status == 404:
                continue
            raise
        m = re.search(r"/card/([0-9]{4})\.html$", urlsplit(url).path)
        for c in parse_brilliant_html(page, url, year=int(m.group(1)) if m else None):
            cards[c["url"]] = c

    if len(cards) < MIN_BRILLIANT:
        raise RuntimeError(f"BRILLI@NT のカードが少なすぎます（{len(cards)}件）。"
                           "ページ構造の変更か障害の可能性があります。")
    return list(cards.values())


# ---- シャニマスギャラリー ----------------------------------------------------
def parse_gamedbs_html(html_text, base_url=GAMEDBS_ORIGIN + "/"):
    """アイドルのカード一覧ページを解析して [{url, name, idol}] を返す。"""
    out, seen = [], set()
    for box in parse_html(html_text).find_all(cls="js-filter"):
        for a in box.find_all("a"):
            m = re.match(r"^【(.*)】(.*)$", a.text.strip(), re.S)
            if not m or not a.attr("href"):
                continue
            url = _encode_url(urljoin(base_url, a.attr("href").strip()))
            if url not in seen:
                seen.add(url)
                out.append({"url": url, "name": m.group(1).strip(), "idol": _strip_spaces(m.group(2))})
    return out


def _chara_ids(html_text, base_url):
    ids = set()
    for a in parse_html(html_text).find_all("a"):
        if a.attr("href"):
            path = urlsplit(urljoin(base_url, a.attr("href"))).path
            m = re.fullmatch(r"/chara/show/([0-9]+)/?", path)
            if m and 0 < int(m.group(1)) <= GAMEDBS_MAX_ID:
                ids.add(int(m.group(1)))
    return ids


def _discover_chara_ids():
    for path in ("/", "/chara"):
        url = GAMEDBS_ORIGIN + path
        try:
            ids = _chara_ids(http_get(url), url)
        except HttpError as e:
            print(f"警告: キャラIDを調べられません: {e}", file=sys.stderr)
            continue
        if ids:
            return ids
    return set()


def fetch_gamedbs():
    """[{url, name, idol}] を返す。

    見つけたキャラIDまでは全部読み、その先も 404・空ページが続くまで読む
    （一覧ページに一部のキャラしか載っていない場合に取りこぼさないため）。
    """
    known = _discover_chara_ids()
    last_known = max(known, default=0)
    cards, misses = {}, 0
    for i in range(1, GAMEDBS_MAX_ID + 1):
        url = f"{GAMEDBS_ORIGIN}/chara/show/{i}"
        try:
            found = parse_gamedbs_html(http_get(url), url)
        except HttpError as e:
            if e.status != 404:
                raise
            found = []
        for c in found:
            cards[c["url"]] = c
        misses = 0 if found else misses + 1
        if i >= last_known and misses >= GAMEDBS_MISS_LIMIT:
            break

    if len(cards) < MIN_GAMEDBS:
        raise RuntimeError(f"シャニマスギャラリーのカードが少なすぎます（{len(cards)}件）。"
                           "ページ構造の変更か障害の可能性があります。")
    return list(cards.values())


def fetch_gamedbs_still_url(page_url):
    """カードページの still 画像の絶対URL。なければ None。"""
    for img in parse_html(http_get(page_url)).find_all("img"):
        for name in ("data-src", "src"):  # 遅延読み込みの src はダミーのことがある
            src = img.attr(name)
            if "/image/card/still/" in src:
                return _encode_url(urljoin(page_url, src.strip()))
    return None


# ---- まとめて取得・キャッシュ -----------------------------------------------
def fetch_all(cache_dir=None, allow_wiki_fail=False):
    """{wiki, brilliant, gamedbs} を返す。cache_dir があれば、取得できた分から保存する。

    allow_wiki_fail なら wiki の失敗では止まらず、wiki を None、wiki_error に理由を入れる。
    """
    data = {}
    for key, fetch in (("wiki", fetch_wiki), ("brilliant", fetch_brilliant), ("gamedbs", fetch_gamedbs)):
        try:
            data[key] = fetch()
        except Exception as e:
            if not (allow_wiki_fail and key == "wiki"):
                raise
            data.update(wiki=None, wiki_error=str(e))
            continue
        if cache_dir:
            dump_json(data[key], Path(cache_dir) / CACHE_FILES[key])
    return data


def load_cache(cache_dir):
    """fetch_all が保存したキャッシュを読む。ファイルが欠けていれば例外。"""
    data = {}
    for key, filename in CACHE_FILES.items():
        path = Path(cache_dir) / filename
        data[key] = load_json(path)
        if data[key] is None:
            raise FileNotFoundError(f"キャッシュがありません: {path}")
    return data


def main(argv=None):
    sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m pipeline.fetch_sources")
    ap.add_argument("--cache-dir", required=True)
    a = ap.parse_args(argv)
    data = fetch_all(a.cache_dir)
    print(f"wiki: {len(data['wiki']['cards'])}件 / ピックアップ {len(data['wiki']['pickups'])}件")
    print(f"brilliant: {len(data['brilliant'])}件")
    print(f"gamedbs: {len(data['gamedbs'])}件")


if __name__ == "__main__":
    main()
