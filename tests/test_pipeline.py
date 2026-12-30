"""pipeline パッケージのユニットテスト。ネットワークは使わず、書き込みは一時フォルダだけ。

  python -m unittest discover -s tests -v
"""
import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image  # noqa: E402

from pipeline import audit_sprites as audit_mod  # noqa: E402
from pipeline import build_sprites as sprites_mod  # noqa: E402
from pipeline import models  # noqa: E402
from pipeline.build_site_data import COLS, build_site_data  # noqa: E402
from pipeline.fetch_sources import (parse_brilliant_card_detail_html, parse_brilliant_html,  # noqa: E402
                                    parse_gamedbs_html, parse_wiki_gasha_html, parse_wiki_list_html)
from pipeline.html_dom import parse_html  # noqa: E402
from pipeline.sync_catalog import sync_catalog  # noqa: E402
from pipeline.validate import check_row_drop, validate_all  # noqa: E402

P, S = "プロデュースアイドル", "サポートアイドル"
EV, SC = "イベントシナリオ", "プロデュースシナリオ"
UNIT = "イルミネーションスターズ"
MANO, HIORI, MEGURU = "櫻木真乃", "風野灯織", "八宮めぐる"

MASTER = {
    "units": {UNIT: [MANO, HIORI, MEGURU]},
    "idol_colors": {MANO: "#ffbad6", HIORI: "#144384", MEGURU: "#ffe012"},
    "unit_logos": {UNIT: {"file": "illumination", "aspect": 1.81}},
    "collections": ["トワイライツコレクション", "パラレルコレクション", "ワーキングスナップ"],
    "gacha_to_coll": {"トワコレ": "トワイライツコレクション", "パラコレ": "パラレルコレクション"},
    "brilliant_only_colls": ["ワーキングスナップ"],
    "kinds": {P: "p", S: "s", EV: "ev", SC: "sc"},
}


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


# ---- models ------------------------------------------------------------------
class MakeIdTest(unittest.TestCase):
    def test_format(self):
        self.assertEqual(models.make_id(P, [MANO], "2018/4/24", "名前", master=MASTER),
                         f"p:{MANO}:2018-04-24:名前")

    def test_wing_is_normalized(self):
        expected = f"sc:{MANO}:2018-04-24:W.I.N.G."
        for name in ("W.I.N.G", "W.I.N.G."):
            self.assertEqual(models.make_id(SC, [MANO], "2018-04-24", name, master=MASTER), expected)

    def test_short_code_string_tags_and_empty_tags(self):
        self.assertEqual(models.make_id("ev", f"{MANO}、{HIORI}", "2020-01-02", "x", master=MASTER),
                         f"ev:{MANO}:2020-01-02:x")
        self.assertEqual(models.make_id(EV, [], "", "x", master=MASTER), "ev:_::x")

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            models.make_id("不明", [MANO], "2020-01-02", "x", master=MASTER)


class MatchingTest(unittest.TestCase):
    def test_norm(self):
        self.assertEqual(models.norm("Ｗ．Ｉ．Ｎ．Ｇ． ～ Ｓｔａｒ！"), "wingstar")
        self.assertEqual(models.norm("「夢」の・約束"), "夢の約束")
        self.assertEqual(models.norm(None), "")

    def test_similar(self):
        self.assertEqual(models.similar("Star Light!", "star-light"), 1.0)
        self.assertEqual(models.similar("", "abc"), 0.0)
        # 記号だけの名前は元の文字列で比べる
        self.assertEqual(models.similar("!?", "!?"), 1.0)
        self.assertLess(models.similar("あいうえお", "かきくけこ"), 0.5)

    def test_best_match(self):
        names = ["はじまりの空へ", "はじまりの空", "まったく別"]
        self.assertEqual(models.best_match("はじまりの空！", names, str), "はじまりの空")
        self.assertEqual(models.best_match("はじまりの空へ～", names, str), "はじまりの空へ")
        self.assertEqual(models.best_match("まったく別の", names, str), "まったく別")
        self.assertIsNone(models.best_match("無関係な名前", names, str))
        self.assertIsNone(models.best_match("", names, str))
        self.assertIsNone(models.best_match("まったく別の", names, str, threshold=0.99))

    def test_people_of(self):
        units = MASTER["units"]
        self.assertEqual(models.people_of([UNIT], units=units), {MANO, HIORI, MEGURU})
        self.assertEqual(models.people_of([MANO, "七草はづき", "誰か"], units=units), {MANO})
        self.assertEqual(models.people_of(["七草はづき"], {"七草はづき"}, units=units), {"七草はづき"})
        self.assertEqual(models.people_of(None, units=units), set())

    def test_image_of_handles_url_encoding(self):
        raw = "https://example.com/card/真乃.html"
        encoded = quote(raw, safe=":/")
        for key, query in ((raw, encoded), (encoded, raw), (encoded, encoded), (raw, f"  {raw} ")):
            self.assertEqual(models.image_of({key: ["n1", 0]}, query), ["n1", 0], (key, query))
        self.assertIsNone(models.image_of({raw: ["n1", 0]}, "https://example.com/other"))
        self.assertIsNone(models.image_of({}, raw))
        self.assertIsNone(models.image_of({raw: ["n1", 0]}, None))


class DumpTest(TempDirTestCase):
    OBJ = {"名前": "W.I.N.G.", "list": [1, None, True, "2018-04-24", "#1"], "nested": {"b": 1, "a": 2}}

    def test_yaml_round_trip(self):
        path = self.root / "sub" / "x.yaml"
        models.dump_yaml(self.OBJ, path)
        loaded = models.load_yaml(path)
        self.assertEqual(loaded, self.OBJ)
        self.assertEqual(list(loaded["nested"]), ["b", "a"])
        self.assertNotIn(b"\r", path.read_bytes())
        self.assertEqual([p.name for p in path.parent.iterdir()], ["x.yaml"])

    def test_json_round_trip(self):
        path = self.root / "x.json"
        for compact in (False, True):
            models.dump_json(self.OBJ, path, compact=compact)
            self.assertEqual(models.load_json(path), self.OBJ)
            self.assertNotIn(b"\r", path.read_bytes())
        self.assertNotIn("\n", path.read_text(encoding="utf-8"))
        self.assertEqual([p.name for p in self.root.iterdir()], ["x.json"])

    def test_failed_replace_keeps_original_and_removes_temp(self):
        for dump, name in ((models.dump_json, "x.json"), (models.dump_yaml, "x.yaml")):
            path = self.root / name
            dump({"v": 1}, path)
            before = path.read_bytes()
            with mock.patch.object(models.os, "replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    dump({"v": 2}, path)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(self.root.glob("*.tmp")) + list(self.root.glob(".*")), [])

    def test_missing_files_return_default(self):
        self.assertEqual(models.load_json(self.root / "no.json", []), [])
        self.assertEqual(models.load_yaml(self.root / "no.yaml", {}), {})


# ---- html_dom ----------------------------------------------------------------
class HtmlDomTest(unittest.TestCase):
    def test_nested_tables(self):
        doc = parse_html("<table id='outer'><tr><td>a<table id='inner'><tr><td>b</td></tr></table>"
                         "</td><td>c</td></tr><tr><td>d</td></tr></table>")
        outer, inner = doc.find_all("table")
        self.assertIs(inner.parent.closest("table"), outer)
        own = [tr for tr in outer.find_all("tr") if tr.closest("table") is outer]
        self.assertEqual(len(own), 2)
        self.assertEqual([c.text for c in own[0].children], ["ab", "c"])

    def test_stray_end_tag_in_inner_table_does_not_close_outer(self):
        doc = parse_html("<div><table><tr><td></div>x</td></tr></table></div>")
        self.assertEqual(doc.find("td").text, "x")

    def test_void_elements(self):
        doc = parse_html("<head><meta charset='utf-8'><meta name=a content=b></head>"
                         "<p><img src=1.png><br>text<img src='2.png'/></p>")
        for node in doc.find_all("img") + doc.find_all("meta") + doc.find_all("br"):
            self.assertEqual(node.children, [])
        p = doc.find("p")
        self.assertEqual([c.tag for c in p.children], ["img", "br", "img"])
        self.assertEqual(p.text, "text")
        self.assertEqual(len(doc.find("head").children), 2)

    def test_missing_end_tags(self):
        doc = parse_html("<ul><li>1<li>2</ul><table><tr><td>a<td>b<tr><td>c</table><p>x<div>y</div>")
        self.assertEqual([li.text for li in doc.find_all("li")], ["1", "2"])
        self.assertEqual([[c.text for c in tr.children] for tr in doc.find_all("tr")], [["a", "b"], ["c"]])
        self.assertEqual(doc.find("p").text, "x")
        self.assertIsNone(doc.find("p").find("div"))

    def test_prev_heading(self):
        doc = parse_html("<table id=t0></table><h2>A</h2><div><table id=t1></table></div>"
                         "<h3>B</h3><p>x</p><div><div><table id=t2></table></div></div>")
        t0, t1, t2 = doc.find_all("table")
        self.assertIsNone(t0.prev_heading())
        self.assertEqual(t1.prev_heading().text, "A")
        self.assertEqual(t2.prev_heading().text, "B")

    def test_script_text_is_excluded(self):
        doc = parse_html("<div>a<script>var x;</script>b</div>")
        self.assertEqual(doc.find("div").text, "ab")


# ---- fetch_sources -------------------------------------------------------------
class ParseWikiTest(unittest.TestCase):
    HTML = f"""
    <body><p>2026/12/20実装分まで反映済み</p>
    <h3>SSR一覧</h3>
    <div><table>
      <tr><th>カード名</th><th>追加日</th><th>コミュ数</th><th>ガシャ 種別</th><th>入手</th></tr>
      <tr><td>【夢の約束】{MANO}*1</td><td>2026/12/01</td><td>5</td><td>トワコレ</td><td>ガシャ</td></tr>
      <tr><td>【空】櫻木 真乃</td><td>2026/11/01</td><td>-</td><td></td><td>シナリオ</td></tr>
      <tr><td>合計</td><td></td><td></td><td></td><td></td></tr>
      <tr><td>【日付なし】{HIORI}</td><td>未定</td><td>1</td><td></td><td></td></tr>
    </table></div>
    <h3>SR一覧</h3>
    <table>
      <tr><td>カード名</td><td>追加日</td></tr>
      <tr><td>【星】{HIORI}</td><td>2025-01-31</td></tr>
    </table>
    <table><tr><td>無関係</td></tr><tr><td>【無視】{MANO}</td></tr></table>
    </body>"""

    def test_list(self):
        reflect, cards = parse_wiki_list_html(self.HTML, "S")
        self.assertEqual(reflect, "2026-12-20")
        self.assertEqual(cards, [
            dict(kind="S", rarity="SSR", name="夢の約束", idol=MANO, date="2026-12-01",
                 commu=5, gacha="トワコレ", get="ガシャ", wiki_url=""),
            dict(kind="S", rarity="SSR", name="空", idol=MANO, date="2026-11-01",
                 commu=None, gacha="", get="シナリオ", wiki_url=""),
            dict(kind="S", rarity="SR", name="星", idol=HIORI, date="2025-01-31",
                 commu=None, gacha="", get="", wiki_url=""),
        ])

    def test_list_without_reflect_date(self):
        self.assertEqual(parse_wiki_list_html("<p>なし</p>", "P"), ("", []))

    def test_gasha(self):
        html = f"""<table>
          <tr><td>2026/12/01～</td><td>【夢の約束】{MANO}<br> 【星】{HIORI}</td></tr>
          <tr><td>2026/12/01～</td><td>【夢の約束】{MANO}</td></tr>
          <tr><td>日付なし</td><td>【無視】{MANO}</td></tr>
        </table>"""
        self.assertEqual(parse_wiki_gasha_html(html), [
            {"name": "夢の約束", "idol": MANO, "start": "2026-12-01"},
            {"name": "星", "idol": HIORI, "start": "2026-12-01"},
        ])


class ParseBrilliantTest(unittest.TestCase):
    def test_parse(self):
        html = f"""
        <div class="card mb">
          <h5 class="card-title"><img title="サポート"><img title="SSR"></h5>
          <h5 class="card-title"><a href="./詳細 1.html"> 夢の約束 </a></h5>
          <img class="img-default" src="../img/a.jpg">
          <span class="idol-tag">櫻木 真乃</span>
          <span class="attribute-tag"> ワーキングスナップ </span>
        </div>
        <div class="card">
          <h5 class="card-title"><img title="プロデュース"><a href="/card/p.html">星</a></h5>
          <span class="idol-tag">{HIORI}</span>
        </div>
        <div class="card"><h5 class="card-title">リンクなし</h5></div>"""
        cards = parse_brilliant_html(html, "https://example.com/card/2026.html")
        self.assertEqual(cards, [
            dict(url="https://example.com/card/" + quote("詳細 1.html"), name="夢の約束", idols=[MANO],
                 colls=["ワーキングスナップ"], kind="S", thumb="https://example.com/img/a.jpg"),
            dict(url="https://example.com/card/p.html", name="星", idols=[HIORI], colls=[], kind="P", thumb=""),
        ])


class ParseBrilliantDetailTest(unittest.TestCase):
    def test_support(self):
        html = f"""<ul><li>カードタイプ：SSRサポートアイドル</li>
          <li>登場日：2026 年 10 月 30 日</li><li>アイドル：{MANO}</li></ul>"""
        self.assertEqual(parse_brilliant_card_detail_html(html),
                         dict(rarity="SSR", kind="S", date="2026-10-30", idol=MANO))

    def test_produce_and_zero_padding(self):
        for value in ("2026年4月5日", "2026/4/5"):
            html = f"<ul><li>カードタイプ：URプロデュースアイドル</li><li>登場日：{value}</li></ul>"
            self.assertEqual(parse_brilliant_card_detail_html(html),
                             dict(rarity="UR", kind="P", date="2026-04-05", idol=""))

    def test_missing(self):
        self.assertEqual(parse_brilliant_card_detail_html("<li>登場日：未定</li>"),
                         dict(rarity="", kind="", date="", idol=""))


class ParseGamedbsTest(unittest.TestCase):
    def test_parse(self):
        html = f"""
        <div class="js-filter">
          <a href="/card/show/1">【夢の約束】櫻木 真乃</a>
          <a href="/card/show/1">【夢の約束】{MANO}</a>
          <a href="/card/show/%E3%81%82">【星】{HIORI}</a>
          <a href="/other">カードではない</a>
          <a>【hrefなし】{MANO}</a>
        </div>
        <a href="/card/show/9">【範囲外】{MANO}</a>"""
        self.assertEqual(parse_gamedbs_html(html, "https://example.com/chara/show/1"), [
            {"url": "https://example.com/card/show/1", "name": "夢の約束", "idol": MANO},
            {"url": "https://example.com/card/show/%E3%81%82", "name": "星", "idol": HIORI},
        ])


# ---- sync_catalog --------------------------------------------------------------
def card(name, kind=S, idol=MANO, date="2026-12-01", rarity="SSR", **extra):
    return dict(id=models.make_id(kind, [idol], date, name, master=MASTER), kind=kind, rarity=rarity,
                name=name, date=date, tags=[idol], **extra)


def wiki_card(name, kind="S", idol=MANO, date="2026-12-01", commu=3, gacha="", get="ガシャ", rarity="SSR"):
    return dict(kind=kind, rarity=rarity, name=name, idol=idol, date=date, commu=commu, gacha=gacha, get=get)


class SyncCatalogTest(TempDirTestCase):
    def run_sync(self, cards, wiki_cards, brilliant=(), gamedbs=(), curation=None, images=None,
                 pickups=(), no_wiki=False, **kwargs):
        data = self.root / "data"
        models.dump_yaml(MASTER, data / "master.yaml")
        models.dump_yaml(cards, data / "cards.yaml")
        models.dump_yaml([], data / "scenarios.yaml")
        models.dump_yaml(curation or {}, data / "curation.yaml")
        registry = self.root / "registry.json"
        models.dump_json({"tile": [240, 135], "cols": 2, "sheets": {}, "images": images or {}}, registry)
        wiki = None if no_wiki else {"cards": list(wiki_cards), "pickups": list(pickups)}
        return sync_catalog(wiki, list(brilliant), list(gamedbs), data_dir=data, registry_path=registry, **kwargs)

    def saved(self):
        return {c["name"]: c for c in models.load_yaml(self.root / "data" / "cards.yaml")}

    def test_commu_zero_removes_exact_match_only(self):
        cards = [card("夢の約束"), card("はじまりの空"), card("残す", kind=P)]
        wiki = [wiki_card("夢の約束！", commu=0),          # 正規化すれば完全一致
                wiki_card("はじまりの空へ", commu=0),      # 類似名
                wiki_card("残す", kind="S", commu=0)]      # 種別が違う
        self.assertGreaterEqual(models.similar("はじまりの空", "はじまりの空へ"), 0.8)
        result, _, report = self.run_sync(cards, wiki)
        self.assertEqual(sorted(c["name"] for c in result), sorted(["はじまりの空", "残す"]))
        self.assertEqual(report["removed_no_commu"], [f"2026-12-01 【夢の約束】{MANO}"])
        self.assertNotIn("夢の約束", self.saved())

    def test_commu_zero_with_curation_is_kept_and_reported(self):
        target = card("夢の約束")
        _, _, report = self.run_sync([target], [wiki_card("夢の約束", commu=0)],
                                     curation={target["id"]: {"must": 3}})
        self.assertIn("夢の約束", self.saved())
        self.assertEqual(report["removed_no_commu"], [])
        self.assertEqual(report["kept_no_commu_with_curation"], [f"2026-12-01 【夢の約束】{MANO}"])

    def test_adds_new_cards(self):
        cards = [card("既存", kind=P, date="2026-12-01")]
        wiki = [wiki_card("既存", kind="P"),
                wiki_card("新規サポート", date="2026-12-10"),
                wiki_card("W.I.N.G", kind="P", date="2026-12-11", commu=None),
                wiki_card("コミュなし新規", date="2026-12-12", commu=0),
                wiki_card("古いカード", date="2020-01-01")]
        _, _, report = self.run_sync(cards, wiki)
        saved = self.saved()
        self.assertEqual(sorted(saved), sorted(["既存", "新規サポート", "W.I.N.G."]))
        self.assertEqual(saved["新規サポート"], card("新規サポート", date="2026-12-10"))
        self.assertEqual(saved["W.I.N.G."]["id"], f"p:{MANO}:2026-12-11:W.I.N.G.")
        self.assertEqual(len(report["added"]), 2)
        self.assertEqual(len(report["excluded_no_commu"]), 1)
        self.assertEqual(len(report["older_unregistered"]), 1)
        # date 降順で保存される
        dates = [c["date"] for c in models.load_yaml(self.root / "data" / "cards.yaml")]
        self.assertEqual(dates, sorted(dates, reverse=True))

    def test_same_day_similar_name_is_not_added(self):
        wiki = [wiki_card("はじまりの空へ"), wiki_card("はじまりの空へ", date="2026-12-10")]
        _, _, report = self.run_sync([card("はじまりの空")], wiki)
        self.assertEqual([c["date"] for c in models.load_yaml(self.root / "data" / "cards.yaml")],
                         ["2026-12-10", "2026-12-01"])  # 日付が違えば追加する
        self.assertTrue(any(s.endswith("（未追加・要確認）") for s in report["fuzzy_candidates"]))

    def test_same_day_similar_name_is_not_added_in_fallback_mode(self):
        brilliant = [dict(url="https://b.example/x", name="はじまりの空へ", idols=[MANO], colls=[], kind="S",
                          thumb="")]
        detail = dict(rarity="SSR", kind="S", idol=MANO, date="2026-12-01")
        result, _, report = self.run_sync([card("はじまりの空")], [], brilliant=brilliant, no_wiki=True,
                                          detail_fetcher=lambda url: detail)
        self.assertEqual(len(result), 1)
        self.assertEqual(len(report["fuzzy_candidates"]), 1)

    def test_window_all_adds_old_cards(self):
        self.run_sync([card("既存")], [wiki_card("古いカード", date="2020-01-01")], window_days=None)
        self.assertIn("古いカード", self.saved())

    def test_collection_update_and_override(self):
        fixed = card("固定", coll=["パラレルコレクション"])
        cards = [card("更新", coll=["パラレルコレクション"]), fixed, card("撮影")]
        wiki = [wiki_card("更新", gacha="トワコレ"), wiki_card("固定", gacha="トワコレ"), wiki_card("撮影")]
        brilliant = [dict(url="https://b.example/1", name="撮影", idols=[MANO], kind="S", thumb="",
                          colls=["ワーキングスナップ", "対象外のタグ"])]
        _, _, report = self.run_sync(cards, wiki, brilliant=brilliant,
                                     curation={fixed["id"]: {"coll_override": ["パラレルコレクション"]}})
        saved = self.saved()
        self.assertEqual(saved["更新"]["coll"], ["トワイライツコレクション"])
        self.assertEqual(saved["固定"]["coll"], ["パラレルコレクション"])
        self.assertEqual(saved["撮影"]["coll"], ["ワーキングスナップ"])
        self.assertEqual(len(report["coll_changed"]), 2)

    def test_links_and_sprite_plan(self):
        registered = "https://b.example/" + quote("登録済み")
        cards = [card("ビー"), card("ギャラリー"), card("登録済み", link="https://b.example/登録済み"),
                 card("リンクなし")]
        brilliant = [dict(url="https://b.example/bee", name="ビー", idols=[MANO], colls=[], kind="S",
                          thumb="https://b.example/bee.jpg")]
        gallery = "https://imassc.gamedbs.jp/card/show/1"
        gamedbs = [{"url": gallery, "name": "ギャラリー", "idol": MANO},
                   {"url": "https://imassc.gamedbs.jp/card/show/2", "name": "ビー", "idol": MANO}]
        _, plan, report = self.run_sync(cards, [], brilliant=brilliant, gamedbs=gamedbs,
                                        images={registered: ["n1", 0]})
        saved = self.saved()
        self.assertEqual(saved["ビー"]["link"], "https://b.example/bee")  # BRILLI@NT が優先
        self.assertEqual(saved["ギャラリー"]["link"], gallery)
        self.assertNotIn("link", saved["リンクなし"])
        self.assertEqual(report["links_added"], 2)
        self.assertEqual(plan, {
            "brilliant": [{"link": "https://b.example/bee", "img": "https://b.example/bee.jpg"}],
            "gamedbs": [{"link": gallery, "page": gallery}],
        })
        self.assertEqual(report["sprite_plan"], {"brilliant": 1, "gamedbs": 1})
        self.assertEqual(len(report["no_image"]), 1)

    def test_dry_run_does_not_write(self):
        result, _, _ = self.run_sync([card("既存")], [wiki_card("新規", date="2026-12-10")], dry_run=True)
        self.assertEqual(len(result), 2)
        self.assertEqual(list(self.saved()), ["既存"])

    def test_brilliant_fallback(self):
        def item(name, kind="S", year=2026, colls=()):
            return dict(url=f"https://b.example/{name}", name=name, idols=[MANO], colls=list(colls),
                        kind=kind, thumb=f"https://b.example/{name}.jpg", year=year)

        # 年の古い順に並んでいても、新しい年から調べる
        brilliant = [item("対象外の年", year=2024), item("古6", year=2025),
                     item("新サポ", colls=["ワーキングスナップ", "対象外のタグ"]), item("新プロ", kind="P"),
                     item("既存", colls=["パラレルコレクション"])]
        brilliant += [item(f"古{i}") for i in range(1, 6)]
        fetched = []

        def fetcher(url):
            name = url.rsplit("/", 1)[1]
            fetched.append(name)
            return dict(rarity="SSR", kind="P" if name == "新プロ" else "S", idol=MANO,
                        date="2020-01-01" if name.startswith("古") else "2026-12-10")

        _, plan, report = self.run_sync([card("既存")], [], brilliant=brilliant, no_wiki=True,
                                        detail_fetcher=fetcher)
        saved = self.saved()
        self.assertEqual(report["mode"], "brilliant_fallback")
        self.assertEqual(sorted(saved), sorted(["既存", "新サポ", "新プロ"]))
        self.assertEqual(saved["新サポ"]["coll"], ["ワーキングスナップ"])
        self.assertEqual(saved["新サポ"]["link"], "https://b.example/新サポ")
        self.assertEqual(saved["既存"]["coll"], ["パラレルコレクション"])
        self.assertEqual(report["needs_commu_check"], [f"2026-12-10 サポート SSR 【新サポ】{MANO}"])
        # 古いカードが5件続いたら打ち切る
        self.assertEqual(fetched, ["新サポ", "新プロ"] + [f"古{i}" for i in range(1, 6)])
        self.assertEqual(sorted(p["link"] for p in plan["brilliant"]),
                         sorted(f"https://b.example/{n}" for n in ("新サポ", "新プロ", "既存")))
        self.assertEqual((report["new_events"], report["unlisted_pickups"]), ([], []))

    def test_brilliant_fallback_detail_failure(self):
        brilliant = [dict(url="https://b.example/x", name="新規", idols=[MANO], colls=[], kind="S", thumb="")]

        def fetcher(url):
            raise RuntimeError("boom")

        result, _, report = self.run_sync([card("既存")], [], brilliant=brilliant, no_wiki=True,
                                          detail_fetcher=fetcher)
        self.assertEqual(len(result), 1)
        self.assertEqual(len(report["detail_failed"]), 1)

    # ---- excluded_cards.yaml ----
    def excluded(self):
        return models.load_yaml(self.root / "data" / "excluded_cards.yaml")

    def save_excluded(self, *names):
        entries = [dict(kind=S, idol=MANO, name=n, date="2026-12-01", reason="no_commu") for n in names]
        models.dump_yaml(entries, self.root / "data" / "excluded_cards.yaml")

    def test_excluded_is_recorded_in_full_mode(self):
        wiki = [wiki_card("コミュなし", commu=0), wiki_card("コミュあり"),
                wiki_card("不明", commu=None), wiki_card("プロデュース", kind="P", commu=0)]
        self.run_sync([card("既存")], wiki)
        self.assertEqual(self.excluded(),
                         [dict(kind=S, idol=MANO, name="コミュなし", date="2026-12-01", reason="no_commu")])

    def test_excluded_is_not_written_on_dry_run(self):
        self.run_sync([card("既存")], [wiki_card("コミュなし", commu=0)], dry_run=True)
        self.assertFalse((self.root / "data" / "excluded_cards.yaml").exists())

    def test_excluded_is_skipped_in_fallback_mode(self):
        self.save_excluded("コミュなし")
        brilliant = [dict(url="https://b.example/x", name="コミュなし", idols=[MANO], colls=[], kind="S", thumb="")]
        fetcher = mock.Mock()
        result, _, report = self.run_sync([card("既存")], [], brilliant=brilliant, no_wiki=True,
                                          detail_fetcher=fetcher)
        fetcher.assert_not_called()
        self.assertEqual([c["name"] for c in result], ["既存"])
        self.assertEqual(report["skipped_excluded"], [f"2026-12-01 サポート 【コミュなし】{MANO}"])
        self.assertEqual([e["name"] for e in self.excluded()], ["コミュなし"])

    def test_excluded_is_removed_when_commu_returns(self):
        self.save_excluded("復活", "そのまま")
        self.run_sync([card("既存")], [wiki_card("復活", commu=1)])
        self.assertEqual([e["name"] for e in self.excluded()], ["そのまま"])
        self.assertIn("復活", self.saved())


# ---- build_sprites -------------------------------------------------------------
def png_bytes(color, size=(240, 240), band=None):
    """単色画像。band があれば上下 band px を赤にする（cover で切り落とされる部分）。"""
    img = Image.new("RGB", size, color)
    if band:
        img.paste((255, 0, 0), (0, 0, size[0], band))
        img.paste((255, 0, 0), (0, size[1] - band, size[0], size[1]))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class BuildSpritesTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = self.root / "registry.json"
        models.dump_json({"tile": [240, 135], "cols": 2, "sheets": {}, "images": {}}, self.registry)
        self.responses = {
            "https://img.example/green.png": png_bytes((0, 255, 0), band=40),
            "https://img.example/broken.png": b"not an image",
            "https://img.example/blue.png": png_bytes((0, 0, 255), size=(640, 200)),
        }

    def fake_urlopen(self, request, timeout=None):
        url = request.full_url
        if url not in self.responses:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO())
        return io.BytesIO(self.responses[url])

    def build(self, plan, **kwargs):
        with mock.patch.object(sprites_mod.urllib.request, "urlopen", side_effect=self.fake_urlopen) as urlopen, \
                contextlib.redirect_stderr(io.StringIO()):
            result = sprites_mod.build_sprites(plan, self.registry, delay=0, **kwargs)
        return result, urlopen

    @staticmethod
    def plan(*names):
        return {"brilliant": [{"link": f"https://card.example/{n}", "img": f"https://img.example/{n}.png"}
                              for n in names]}

    def assert_color(self, pixel, expected):
        self.assertTrue(all(abs(a - b) < 30 for a, b in zip(pixel, expected)), f"{pixel} != {expected}")

    def test_cover_tiles_and_failures_are_skipped(self):
        result, _ = self.build(self.plan("green", "missing", "broken", "blue"))
        self.assertEqual(result["added"], 2)
        self.assertEqual(result["requested"], 4)
        self.assertEqual([f["link"] for f in result["failed"]],
                         ["https://card.example/missing", "https://card.example/broken"])
        self.assertEqual(result["sheets"], {"n1": 1})

        registry = models.load_json(self.registry)
        self.assertEqual(registry["sheets"], {"n1": 1})
        # 失敗分の空白を作らず、番号を詰める
        self.assertEqual(registry["images"], {"https://card.example/green": ["n1", 0],
                                              "https://card.example/blue": ["n1", 1]})
        with Image.open(self.root / "sheets" / "n1.webp") as sheet:
            self.assertEqual(sheet.format, "WEBP")
            self.assertEqual(sheet.size, (480, 135))
            rgb = sheet.convert("RGB")
        # cover: 赤い帯は切り落とされ、余白もできない
        for xy in ((5, 3), (120, 67), (235, 131)):
            self.assert_color(rgb.getpixel(xy), (0, 255, 0))
        for xy in ((245, 3), (360, 67), (475, 131)):
            self.assert_color(rgb.getpixel(xy), (0, 0, 255))

    def test_gamedbs_still_and_existing_sheet_number(self):
        page = "https://imassc.gamedbs.jp/card/show/1"
        with mock.patch.object(sprites_mod, "fetch_gamedbs_still_url",
                               return_value="https://img.example/green.png"):
            self.build(self.plan("blue"))
            result, _ = self.build({"gamedbs": [{"link": page, "page": page}]})
        self.assertEqual(result["sheets"], {"n2": 1})
        self.assertEqual(models.load_json(self.registry)["images"][page], ["n2", 0])

    def test_registered_and_duplicate_links_are_skipped(self):
        self.build(self.plan("green"))
        result, urlopen = self.build(self.plan("green", "green"))
        urlopen.assert_not_called()
        self.assertEqual(result["added"], 0)
        self.assertEqual(len(result["skipped"]), 2)

    def test_all_failures_leave_registry_untouched(self):
        before = self.registry.read_bytes()
        result, _ = self.build(self.plan("missing"))
        self.assertEqual(result["sheets"], {})
        self.assertEqual(self.registry.read_bytes(), before)
        self.assertFalse((self.root / "sheets").exists())

    def test_dry_run(self):
        before = self.registry.read_bytes()
        result, urlopen = self.build(self.plan("green"), dry_run=True)
        urlopen.assert_not_called()
        self.assertEqual(result["pending"], ["https://card.example/green"])
        self.assertEqual(self.registry.read_bytes(), before)


# ---- build_site_data / validate ------------------------------------------------
class SiteFixture(TempDirTestCase):
    CARD_URL = "https://card.example/" + quote("夢の約束")

    def setUp(self):
        super().setUp()
        self.cards = [card("夢の約束", link=self.CARD_URL), card("星", kind=P, idol=HIORI, date="2026-11-01")]
        self.scenarios = [
            dict(id=f"sc:{MANO}:2018-04-24:W.I.N.G.", kind=SC, name="W.I.N.G.", date="2018-04-24", tags=[MANO]),
            dict(id=f"ev:{UNIT}:2026-12-01:お祭り", kind=EV, name="お祭り", date="2026-12-01", tags=[UNIT]),
        ]
        self.curation = {self.cards[0]["id"]: {"must": 5}}
        self.registry = {"tile": [240, 135], "cols": 2, "sheets": {"n1": 1},
                         "images": {self.CARD_URL: ["n1", 1]}}
        for name in ("sprites/sheets/n1.webp", "assets/logos/illumination.webp"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"dummy")
        self.save()

    def save(self):
        for name, obj in (("master", MASTER), ("cards", self.cards), ("scenarios", self.scenarios),
                          ("curation", self.curation)):
            models.dump_yaml(obj, self.root / "data" / f"{name}.yaml")
        models.dump_json(self.registry, self.root / "sprites" / "registry.json")

    def save_episodes(self, parent_id, *eps):
        """episodes.yaml に1件分を書く。eps は (ep, label, title)。"""
        entry = {"episodes": [dict(ep=ep, label=label, title=title) for ep, label, title in eps]}
        models.dump_yaml({parent_id: entry}, self.root / "data" / "episodes.yaml")

    def build(self, **kwargs):
        return build_site_data(data_dir=self.root / "data",
                               registry_path=self.root / "sprites" / "registry.json", **kwargs)

    @staticmethod
    def rows_by_name(data):
        return {r["name"]: r for r in (dict(zip(data["cols"], v)) for v in data["rows"])}


class BuildSiteDataTest(SiteFixture):
    def test_output(self):
        data, report = self.build(today="2026-12-30")
        self.assertEqual(data["cols"], COLS)
        self.assertIn("id", data["cols"])
        self.assertEqual(data["meta"]["idol_colors"], MASTER["idol_colors"])
        self.assertEqual(data["meta"]["unit_logos"], {UNIT: ["illumination", 1.81]})
        self.assertEqual(data["meta"]["updated"], "2026-12-30")
        rows = self.rows_by_name(data)
        self.assertEqual(rows["夢の約束"]["must"], 5)
        self.assertEqual(rows["夢の約束"]["img"], ["n1", 1])
        self.assertIsNone(rows["星"]["img"])
        self.assertEqual(report["rows"], 4)
        self.assertEqual(report["orphan_curation"], [])
        dates = [r[data["cols"].index("date")] for r in data["rows"]]
        self.assertEqual(dates, sorted(dates, reverse=True))

    def test_episodes_column(self):
        self.save_episodes(self.cards[0]["id"], ("ep01", "第1話", "朝の光"), ("ep02", "True End", "約束"))
        data, report = self.build(today="2026-12-30")
        self.assertIn("episodes", data["cols"])
        rows = self.rows_by_name(data)
        self.assertEqual(rows["夢の約束"]["episodes"],
                         [["ep01", "第1話", "朝の光"], ["ep02", "True End", "約束"]])
        self.assertEqual(rows["星"]["episodes"], [])
        self.assertEqual((report["episode_entries"], report["episodes"]), (1, 2))

    def test_without_episodes_yaml(self):
        data, report = self.build(today="2026-12-30")
        self.assertTrue(all(r["episodes"] == [] for r in self.rows_by_name(data).values()))
        self.assertEqual((report["episode_entries"], report["episodes"]), (0, 0))

    def test_event_image_from_reward(self):
        wiki = {"cards": [wiki_card("夢の約束", get="シナリオ")], "support_reflect": "2026-12-20"}
        data, report = self.build(wiki=wiki, today="2026-12-30")
        self.assertEqual(self.rows_by_name(data)["お祭り"]["img"], ["n1", 1])
        self.assertEqual(report["event_from_reward"], 1)
        self.assertEqual(data["meta"]["support_wiki"], "2026-12-20")

    def test_keep_event_images_without_wiki(self):
        wiki = {"cards": [wiki_card("夢の約束", get="シナリオ")]}
        prev, _ = self.build(wiki=wiki, today="2026-12-30")
        data, _ = self.build(today="2026-12-30", prev=prev, keep_event_images=True)
        self.assertEqual(self.rows_by_name(data)["お祭り"]["img"], ["n1", 1])

    def test_stateless(self):
        expected, _ = self.build(today="2026-12-30")
        stale = {"meta": {"updated": "2000-01-01"}, "cols": COLS,
                 "rows": [["ghost", [MANO], S, "SSR", "幽霊", "2000-01-01", 1, [], ["n1", 0]]]}
        data, _ = self.build(today="2026-12-30", prev=stale, preserve_updated=True)
        self.assertEqual(data, expected)

    def test_updated_is_preserved_only_without_changes(self):
        first, _ = self.build(today="2026-12-01")
        prev = json.loads(json.dumps(first))
        same, _ = self.build(today="2026-12-30", prev=prev, preserve_updated=True)
        self.assertEqual(same["meta"]["updated"], "2026-12-01")
        forced, _ = self.build(today="2026-12-30", prev=prev)
        self.assertEqual(forced["meta"]["updated"], "2026-12-30")

        self.curation[self.cards[0]["id"]]["must"] = 4
        self.save()
        changed, _ = self.build(today="2026-12-30", prev=prev, preserve_updated=True)
        self.assertEqual(changed["meta"]["updated"], "2026-12-30")

    def test_invalid_must_raises(self):
        self.curation[self.cards[0]["id"]]["must"] = 6
        self.save()
        with self.assertRaises(ValueError):
            self.build()


class ValidateTest(SiteFixture):
    def assert_error(self, *fragments):
        errors, _ = validate_all(self.root)
        self.assertTrue(any(all(f in e for f in fragments) for e in errors),
                        f"{fragments} を含むエラーがありません: {errors}")

    def write_data_json(self):
        data, _ = self.build(today="2026-12-30")
        models.dump_json(data, self.root / "data.json")
        return data

    def test_valid_fixture(self):
        self.write_data_json()
        self.assertEqual(validate_all(self.root), ([], []))

    def test_valid_episodes(self):
        self.save_episodes(self.cards[0]["id"], ("ep01", "第1話", "朝の光"))
        self.write_data_json()
        self.assertEqual(validate_all(self.root), ([], []))

    def test_episodes_orphan_parent_id(self):
        self.save_episodes("s:存在しない:2000-01-01:x", ("ep01", "第1話", "朝の光"))
        self.assert_error("episodes.yaml", "対応する行がない id", "s:存在しない")

    def test_episodes_duplicate_ep(self):
        self.save_episodes(self.cards[0]["id"], ("ep01", "第1話", "朝の光"), ("ep01", "第2話", "約束"))
        self.assert_error("episodes.yaml", "ep が重複", "ep01")

    def test_duplicate_id(self):
        self.cards.append(copy.deepcopy(self.cards[0]))
        self.save()
        self.assert_error("id が重複", self.cards[0]["id"])

    def test_must_out_of_range(self):
        for must in (6, 0):
            with self.subTest(must=must):
                self.curation[self.cards[0]["id"]]["must"] = must
                self.save()
                self.assert_error("must は 1〜5", repr(must))

    def test_orphan_curation(self):
        self.curation["s:存在しない:2000-01-01:x"] = {"must": 1}
        self.save()
        self.assert_error("対応する行がない id", "s:存在しない")

    def test_wing_variant(self):
        for value in ("W.I.N.G", "Ｗ．Ｉ．Ｎ．Ｇ"):
            with self.subTest(value=value):
                self.scenarios[0]["name"] = value
                self.save()
                self.assert_error("表記揺れ", "W.I.N.G.")

    def test_sprite_index_out_of_range_in_registry(self):
        for index in (2, -1):
            with self.subTest(index=index):
                self.registry["images"][self.CARD_URL] = ["n1", index]
                self.save()
                self.assert_error("範囲外", self.CARD_URL)

    def test_sprite_index_out_of_range_in_data_json(self):
        data = self.write_data_json()
        data["rows"][0][data["cols"].index("img")] = ["n1", 99]
        models.dump_json(data, self.root / "data.json")
        self.assert_error("data.json", "img がスプライトの範囲外")

    def save_data(self, name, obj):
        models.dump_yaml(obj, self.root / "data" / name)

    def test_valid_excluded_and_state(self):
        self.save_data("excluded_cards.yaml", [dict(kind=S, idol=MANO, name="x", date="2026-12-01")])
        self.save_data("episodes_state.yaml", {"a": {"status": "empty", "checked": "2026-12-01"},
                                               "b": {"status": "not_found", "checked": "2026-12-31"}})
        self.write_data_json()
        self.assertEqual(validate_all(self.root), ([], []))

    def test_invalid_excluded(self):
        good = dict(kind=S, idol=MANO, name="x", date="2026-12-01")
        self.save_data("excluded_cards.yaml", {"a": good})
        self.assert_error("excluded_cards.yaml", "リスト")
        self.save_data("excluded_cards.yaml", ["文字列"])
        self.assert_error("excluded_cards.yaml", "マッピングではありません")
        for key in good:
            for bad in (None, "", 1):
                with self.subTest(key=key, bad=bad):
                    self.save_data("excluded_cards.yaml", [dict(good, **{key: bad})])
                    self.assert_error("excluded_cards.yaml", f"{key} は空でない文字列")

    def test_invalid_episodes_state(self):
        good = {"status": "empty", "checked": "2026-12-01"}
        for obj, fragment in (([good], "最上位はマッピング"),
                              ({"a": "empty"}, "値はマッピング"),
                              ({"a": dict(good, status="ok")}, "status は"),
                              ({"a": {"checked": "2026-12-01"}}, "status は"),
                              ({"a": {"status": "empty"}}, "checked は"),
                              ({"a": dict(good, checked="2026-02-30")}, "checked は"),
                              ({"a": dict(good, checked="2026/12/01")}, "checked は")):
            with self.subTest(obj=obj):
                self.save_data("episodes_state.yaml", obj)
                self.assert_error("episodes_state.yaml", fragment)


class AuditSpritesTest(SiteFixture):
    ORPHAN = "https://card.example/orphan"

    def setUp(self):
        super().setUp()
        self.registry["sheets"]["n2"] = 1
        self.registry["images"][self.ORPHAN] = ["n2", 0]
        self.save()
        self.path = self.root / "sprites" / "registry.json"

    def audit(self, **kwargs):
        return audit_mod.audit_sprites(self.root / "data", self.path, **kwargs)

    def test_detects_orphans(self):
        before = self.path.read_bytes()
        report = self.audit()
        self.assertEqual((report["total"], report["used"], report["unused"]), (2, 1, 1))
        self.assertEqual(report["unused_urls"], [self.ORPHAN])
        self.assertEqual(report["unused_sheets"], ["n2"])
        self.assertEqual(report["pruned"], 0)
        self.assertEqual(self.path.read_bytes(), before)

    def test_image_url_and_encoding_count_as_references(self):
        self.curation[self.cards[1]["id"]] = {"image_url": self.ORPHAN}
        self.cards[0]["link"] = "https://card.example/夢の約束"  # registry 側は %エンコード
        self.save()
        self.assertEqual(self.audit()["unused_urls"], [])

    def test_prune_dry_run(self):
        before = self.path.read_bytes()
        report = self.audit(prune=True, dry_run=True)
        self.assertEqual((report["unused"], report["pruned"]), (1, 0))
        self.assertEqual(self.path.read_bytes(), before)

    def test_prune(self):
        self.assertEqual(self.audit(prune=True)["pruned"], 1)
        registry = models.load_json(self.path)
        self.assertEqual(registry["images"], {self.CARD_URL: ["n1", 1]})
        self.assertEqual(registry["sheets"], {"n1": 1, "n2": 1})

    def test_cli_prune_options(self):
        before = self.path.read_bytes()
        for argv, changed in ((["--prune-registry", "--dry-run"], False), (["--prune-registry"], True)):
            with self.subTest(argv=argv), contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO(), "utf-8")):
                self.assertEqual(audit_mod.main(argv, data_dir=self.root / "data", registry_path=self.path), 0)
                self.assertEqual(self.path.read_bytes() != before, changed)

    def test_missing_source_raises(self):
        (self.root / "data" / "cards.yaml").unlink()
        before = self.path.read_bytes()
        with self.assertRaises(FileNotFoundError):
            self.audit(prune=True)
        self.assertEqual(self.path.read_bytes(), before)


class CheckRowDropTest(unittest.TestCase):
    def test_detects_sharp_drop(self):
        self.assertIn("急減", check_row_drop(1000, 900))
        self.assertIn("急減", check_row_drop(100, 0))
        self.assertIsNotNone(check_row_drop(100, 98, max_drop_ratio=0.01))

    def test_allows_small_changes(self):
        for prev, new in ((1000, 950), (1000, 1000), (1000, 1100), (0, 0), (0, 10)):
            self.assertIsNone(check_row_drop(prev, new), (prev, new))


if __name__ == "__main__":
    unittest.main()
