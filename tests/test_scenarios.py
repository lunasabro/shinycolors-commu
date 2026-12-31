"""イベント情報・コミュ実装順の解析と、シナリオ同期のテスト（ネットワーク不要）。"""
import contextlib
import io
import shutil
import tempfile
import unittest
from pathlib import Path

from pipeline.fetch_sources import parse_wiki_commu_order_html, parse_wiki_events_html
from pipeline.models import MASTER_PATH, dump_yaml, load_yaml
from pipeline.sync_scenarios import EVENT, SCENARIO, sync_scenarios

SUPPORT, PRODUCE = "サポートアイドル", "プロデュースアイドル"


def _row(cells, tag="td"):
    return "<tr>" + "".join(f"<{tag}>{c}</{tag}>" for c in cells) + "</tr>"


class ParseEventsTest(unittest.TestCase):
    def parse(self, *rows):
        head = _row(["期間", "イベント名", "系統", "備考"], "th")
        return parse_wiki_events_html(f"<table>{head}{''.join(_row(r) for r in rows)}</table>")

    def test_current_and_past_scenario_events(self):
        got = self.parse(
            ["2026/12/28 15:00 ～ 2027/01/07", "開催中のお話*1", "シナリオ", "報酬: 【雪の日】大崎甘奈"],
            ["2025/04/30 ～ 2025/05/09", "過去のお話", "シナリオ", "【春の道】 櫻木 真乃（SR）"],
        )
        self.assertEqual(got, [
            {"date": "2026-12-28", "name": "開催中のお話", "reward_name": "雪の日", "reward_idol": "大崎甘奈"},
            {"date": "2025-04-30", "name": "過去のお話", "reward_name": "春の道", "reward_idol": "櫻木真乃"},
        ])

    def test_skips_reprints_and_other_types(self):
        got = self.parse(
            ["2026/11/01", "【復刻】昔のお話", "シナリオ", ""],
            ["2026/11/02", "競うイベント", "トラスト", ""],
            ["2026/11/03", "報酬のないお話", "シナリオ", ""],
        )
        self.assertEqual(got, [{"date": "2026-11-03", "name": "報酬のないお話",
                                "reward_name": "", "reward_idol": ""}])


class ParseCommuOrderTest(unittest.TestCase):
    def test_cross_unit_table_expands_aliases(self):
        html = ("<table>"
                + _row(["実装日", "種別", "名称", "イルミネ", "放クラ", "ストレイ", "透", "はづき"], "th")
                + _row(["2026/12/01", "イベント", "越境のお話*2", "○", "-", "○", "○", "○"])
                + _row(["2026/12/02", "イベント", "【復刻】越境のお話", "○", "", "", "", ""])
                + _row(["2026/12/03", "その他", "対象外", "○", "", "", "", ""])
                + "</table>")
        self.assertEqual(parse_wiki_commu_order_html(html), [{
            "date": "2026-12-01", "kind": EVENT, "name": "越境のお話",
            "tags": ["イルミネーションスターズ", "ストレイライト", "浅倉透", "七草はづき"],
        }])

    def test_unit_table_collapses_full_unit(self):
        html = ('<table><tr><th rowspan="2">実装日</th><th rowspan="2">種別</th><th rowspan="2">名称</th>'
                '<th colspan="3">アルスト</th></tr>'
                + _row(["甘奈", "甜花", "千雪"], "th")
                + _row(["2026/11/01", "イベント", "全員のお話", "○", "○", "○"])
                + _row(["2026/11/02", "イベント", "二人のお話", "○", "", "○"])
                + "</table>")
        self.assertEqual([x["tags"] for x in parse_wiki_commu_order_html(html)],
                         [["アルストロメリア"], ["大崎甘奈", "桑山千雪"]])

    def test_main_story_names(self):
        cases = {"W.I.N.G.編": "W.I.N.G.", "say ”Halo”編": 'say "Halo"', "Landing Point編": "Landing point",
                 "ファン感謝祭編": "ファン感謝祭", "G.R.A.D.編": "G.R.A.D.", "S.T.E.P. 編": "S.T.E.P."}
        html = ("<table>" + _row(["実装日", "種別", "名称", "コメ"], "th")
                + "".join(_row(["2026/01/01", "本編", name, "○"]) for name in cases) + "</table>")
        got = parse_wiki_commu_order_html(html)
        self.assertEqual([x["name"] for x in got], list(cases.values()))
        self.assertTrue(all(x["kind"] == SCENARIO and x["tags"] == ["コメティック"] for x in got))


def card(name, idol, date, link, kind=SUPPORT, coll=(), rarity="SSR"):
    return dict(id=f"{kind}:{idol}:{date}:{name}", kind=kind, name=name, tags=[idol], date=date, link=link,
                coll=list(coll), rarity=rarity)


def scenario(kind, name, date, tag, image_url=""):
    code = "ev" if kind == EVENT else "sc"
    out = dict(id=f"{code}:{tag}:{date}:{name}", kind=kind, name=name, date=date, tags=[tag])
    if image_url:
        out["image_url"] = image_url
    return out


class SyncScenariosTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "data" / "scenarios.yaml"
        self.path.parent.mkdir()
        shutil.copy(MASTER_PATH, self.path.parent / "master.yaml")
        self.write(scenario(EVENT, "既存のお話", "2026-11-01", "アンティーカ", "https://example.com/old"),
                   scenario(SCENARIO, "A.X.E.8.", "2026-10-30", "ノクチル", "https://example.com/noct"))

    def write(self, *rows):
        dump_yaml(list(rows), self.path)

    def sync(self, wiki, cards=(), **kwargs):
        with contextlib.redirect_stderr(io.StringIO()):
            return sync_scenarios(wiki, list(cards), [], root=self.root, **kwargs)

    def added(self, rows):
        """追加された行を (名前, タグ) → 行 にする。"""
        old = {"既存のお話", "A.X.E.8."}
        return {(x["name"], x["tags"][0]): x for x in rows if x["name"] not in old}

    def test_adds_events_with_tags_and_reward_image(self):
        wiki = {
            "events": [
                {"date": "2026-12-01", "name": "表にもあるお話", "reward_name": "雪の日", "reward_idol": "大崎甘奈"},
                {"date": "2026-12-15", "name": "表にないお話", "reward_name": "", "reward_idol": "櫻木真乃"},
            ],
            "commu_order": [{"date": "2026-12-01", "kind": EVENT, "name": "表にもあるお話",
                             "tags": ["アルストロメリア", "浅倉透"]}],
        }
        rows, report = self.sync(wiki, [card("雪の日", "大崎甘奈", "2026-12-01", "https://example.com/snow")])
        got = self.added(rows)
        first = got["表にもあるお話", "アルストロメリア"]
        self.assertEqual(first["tags"], ["アルストロメリア", "浅倉透"])
        self.assertEqual(first["image_url"], "https://example.com/snow")
        self.assertEqual(first["id"], "ev:アルストロメリア:2026-12-01:表にもあるお話")
        self.assertNotIn("image_url", got["表にないお話", "イルミネーションスターズ"])
        self.assertEqual(len(report["added_events"]), 2)
        self.assertEqual(load_yaml(self.path), rows)

    def test_skips_duplicate_events(self):
        wiki = {"events": [
            # 表記ゆれを除くと同じ名前
            {"date": "2026-12-20", "name": "既存の お話！", "reward_name": "", "reward_idol": "櫻木真乃"},
            # 名前は違うが、3日以内で登場人物が重なる
            {"date": "2026-11-04", "name": "別名のお話", "reward_name": "", "reward_idol": "月岡恋鐘"},
        ], "commu_order": []}
        before = self.path.read_bytes()
        _, report = self.sync(wiki)
        self.assertEqual(report["added_events"], [])
        self.assertEqual(self.path.read_bytes(), before)

    def test_adds_produce_scenarios_per_unit_once(self):
        wiki = {"events": [], "commu_order": [
            {"date": "2026-12-10", "kind": SCENARIO, "name": "S.T.E.P.", "tags": ["ノクチル", "シーズ"]}]}
        cards = [card("同日", "緋田美琴", "2026-12-10", "https://example.com/mikoto", kind=PRODUCE)]
        rows, report = self.sync(wiki, cards)
        got = self.added(rows)
        self.assertEqual(set(got), {("S.T.E.P.", "ノクチル"), ("S.T.E.P.", "シーズ")})
        self.assertEqual(got["S.T.E.P.", "シーズ"]["image_url"], "https://example.com/mikoto")
        self.assertEqual(len(report["added_scenarios"]), 2)
        again, report = self.sync(wiki, cards)
        self.assertEqual((again, report["added_scenarios"]), (rows, []))

    def test_fallback_adds_axe8_from_cards(self):
        def axe8(name, idol, date, link, kind=SUPPORT):
            return card(name, idol, date, link, kind=kind, coll=["AXE8"])

        cards = [
            axe8("登録済み", "浅倉透", "2026-10-30", "https://example.com/toru"),
            axe8("P", "大崎甜花", "2026-12-05", "https://example.com/p", kind=PRODUCE),
            axe8("S", "大崎甘奈", "2026-12-05", "https://example.com/s"),
        ]
        rows, report = self.sync(None, cards)
        new = [x for x in rows if x["date"] == "2026-12-05"]
        self.assertEqual([(x["kind"], x["name"], x["tags"], x["image_url"]) for x in new],
                         [(SCENARIO, "A.X.E.8.", ["アルストロメリア"], "https://example.com/s")])
        self.assertEqual(len(rows), 3)
        self.assertEqual((len(report["added_scenarios"]), report["added_events"]), (1, []))
        again, report = self.sync(None, cards)
        self.assertEqual((again, report["added_scenarios"]), (rows, []))

    def test_fills_missing_images(self):
        self.write(scenario(EVENT, "画像なし", "2026-11-01", "アンティーカ"),
                   scenario(SCENARIO, "A.X.E.8.", "2026-10-30", "ノクチル"))
        wiki = {"cards": [{"kind": "S", "get": "シナリオ", "name": "報酬", "idol": "月岡恋鐘",
                           "date": "2026-11-01", "rarity": "SR"}],
                "events": [], "commu_order": []}
        cards = [card("報酬", "月岡恋鐘", "2026-11-01", "https://example.com/reward", rarity="SR"),
                 card("区分", "浅倉透", "2026-10-30", "https://example.com/axe", coll=["AXE8"])]
        rows, report = self.sync(wiki, cards)
        self.assertEqual({x["name"]: x.get("image_url") for x in rows},
                         {"画像なし": "https://example.com/reward", "A.X.E.8.": "https://example.com/axe"})
        self.assertEqual(report["images_filled"], 2)
        self.assertEqual(load_yaml(self.path), rows)

    def test_dry_run_does_not_write(self):
        self.write(scenario(SCENARIO, "A.X.E.8.", "2026-10-30", "ノクチル"))
        cards = [card("区分", "浅倉透", "2026-10-30", "https://example.com/axe", coll=["AXE8"]),
                 card("新規", "大崎甘奈", "2026-12-05", "https://example.com/new", coll=["AXE8"])]
        before = self.path.read_bytes()
        rows, report = self.sync(None, cards, dry_run=True)
        self.assertEqual((len(rows), len(report["added_scenarios"]), report["images_filled"]), (2, 1, 1))
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
