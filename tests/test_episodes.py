"""fetch_episodes のテスト。ネットワークは使わず、HTML は仕様をもとにした合成データ。"""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import fetch_episodes as fe  # noqa: E402
from pipeline.fetch_sources import HttpError, parse_wiki_list_html, retry_wait  # noqa: E402
from pipeline.models import dump_yaml, load_yaml  # noqa: E402

MASTER = {"units": {}, "kinds": {"プロデュースアイドル": "p", "サポートアイドル": "s",
                                 "イベントシナリオ": "ev", "プロデュースシナリオ": "sc"}}
S_HTML = """<h2>サポートイベント<a class="anchor" href="#x">†</a></h2>
<div><table><thead><tr><th>イベント名</th><th>選択肢</th></tr></thead>
<tr><td rowspan="2">はじまり<a class="note_super" href="#notetext_1">*1</a></td><td>A</td></tr>
<tr><td>B</td></tr><tr><td>-</td><td></td></tr><tr><td>つづき</td><td>C</td></tr></table></div>
<h2>ステータス</h2><table><tr><td>対象外</td></tr></table>"""


def titles(episodes):
    return [(e["ep"], e["label"], e["title"]) for e in episodes]


class ParserTest(unittest.TestCase):
    def test_p_card(self):
        html = """<h2>アイドルイベント</h2>
<h4>ほわほわアイドル †</h4><table><tr><td>選択肢</td></tr></table>
<h4>ずっと続く夢の先へ</h4><table><tr><td>TRUE END</td></tr></table>
<h2>プロデュースイベント</h2><h3>W.I.N.G.編</h3><h4>出会い</h4><h4>決勝</h4>
<h3>感謝祭編</h3><h4>対象外</h4>"""
        self.assertEqual(titles(fe.parse_p_card_episodes(html)),
                         [("ep01", "第1話", "ほわほわアイドル"), ("ep02", "True End", "ずっと続く夢の先へ")])
        self.assertEqual([e["title"] for e in fe.parse_wing_episodes_from_p_card(html)], ["出会い", "決勝"])

    def test_s_card(self):
        self.assertEqual(titles(fe.parse_s_card_episodes(S_HTML)),
                         [("ep01", "第1話", "はじまり"), ("ep02", "第2話", "つづき")])

    def test_event_table_uses_header_order(self):
        html = """<h2>イベントストーリー</h2><table><tr><th>タイトル</th><th>話数</th></tr>
<tr><td>幕開け</td><td>オープニング</td></tr><tr><td colspan="2">※注記</td></tr>
<tr><td>本編</td><td>第1話</td></tr></table>"""
        self.assertEqual(titles(fe.parse_event_episodes(html)),
                         [("ep01", "オープニング", "幕開け"), ("ep02", "第1話", "本編")])

    def test_event_list_fallback(self):
        html = "<h3>ストーリー</h3><ul><li>第1話　朝</li><li>関係ない項目</li></ul>"
        self.assertEqual(titles(fe.parse_event_episodes(html)), [("ep01", "第1話", "朝")])

    def test_missing_section(self):
        for parser in (fe.parse_p_card_episodes, fe.parse_s_card_episodes,
                       fe.parse_event_episodes, fe.parse_wing_episodes_from_p_card):
            self.assertEqual(parser("<p>準備中</p>"), [])

    def test_event_index_links(self):
        html = """<table><tr><td><a href="/shinycolors/Star%21">Star！</a></td>
<td><a href="/shinycolors/x?cmd=edit">?</a></td><td><a href="https://example.com/a">外部</a></td></tr></table>"""
        self.assertEqual(fe.parse_event_index_links(html),
                         {"star": "https://wikiwiki.jp/shinycolors/Star%21"})

    def test_wiki_url(self):
        html = """<table><tr><th>カード名</th><th>追加日</th></tr>
<tr><td><a href="/shinycolors/abc">【甲】櫻木真乃</a></td><td>2026/01/01</td></tr>
<tr><td>【乙】櫻木真乃<a href="/shinycolors/?cmd=edit&amp;page=x">?</a></td><td>2026/01/02</td></tr></table>"""
        _, cards = parse_wiki_list_html(html, "P")
        self.assertEqual([c["wiki_url"] for c in cards], ["https://wikiwiki.jp/shinycolors/abc", ""])

    def test_retry_wait(self):
        self.assertEqual(retry_wait(429, 0), 15)
        self.assertEqual(retry_wait(429, 3), 40)
        self.assertEqual(retry_wait(429, 0, 7), 7)
        self.assertEqual(retry_wait(503, 2), 4)


class FetchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        dump_yaml([{"id": f"s:x:{n}", "kind": "サポートアイドル", "name": n, "tags": ["x"]}
                   for n in ("b", "a", "c")], self.dir / "cards.yaml")

    def run_fetch(self, responses, **kwargs):
        """responses は URL の末尾 → HTML か例外（リストなら順に使う）。一覧ページは空。"""
        def fake(url, **_):
            for key, value in responses.items():
                if url.endswith(fe.quote(f"【{key}】x")):
                    if isinstance(value, list):
                        value = value.pop(0)
                    if isinstance(value, BaseException):
                        raise value
                    return value
            return ""

        with mock.patch.object(fe, "http_get", fake), mock.patch.object(fe.time, "sleep"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return fe.fetch_episodes(self.dir, master=MASTER, **kwargs)

    def saved(self):
        return load_yaml(self.dir / "episodes.yaml", {})

    def test_failed_and_empty_are_not_saved(self):
        result = self.run_fetch({"b": S_HTML, "a": HttpError("u", 404, "x"), "c": "<p></p>"})
        self.assertEqual(list(self.saved()), ["s:x:b"])
        self.assertEqual((result["failed"], result["empty"]), (["s:x:a"], ["s:x:c"]))

    def test_keys_sorted_and_registered_skipped(self):
        self.run_fetch({"b": S_HTML}, limit=1)
        result = self.run_fetch({"a": S_HTML, "c": S_HTML})
        self.assertEqual(list(self.saved()), ["s:x:a", "s:x:b", "s:x:c"])
        self.assertEqual(result["registered"], 1)

    def test_three_429_abort_and_keep_results(self):
        limited = HttpError("u", 429, "x")
        result = self.run_fetch({"b": S_HTML, "a": [limited] * 3, "c": S_HTML})
        self.assertTrue(result["aborted"])
        self.assertEqual(list(self.saved()), ["s:x:b"])

    def test_interrupt_keeps_results(self):
        result = self.run_fetch({"b": S_HTML, "a": KeyboardInterrupt()})
        self.assertTrue(result["interrupted"])
        self.assertEqual(list(self.saved()), ["s:x:b"])

    def test_dry_run(self):
        self.run_fetch({"b": S_HTML}, dry_run=True)
        self.assertFalse((self.dir / "episodes.yaml").exists())

    def state(self):
        return load_yaml(self.dir / "episodes_state.yaml", {})

    def save_state(self, checked):
        dump_yaml({"s:x:a": {"status": "not_found", "checked": checked}}, self.dir / "episodes_state.yaml")

    def test_empty_and_404_are_recorded(self):
        self.run_fetch({"b": S_HTML, "a": HttpError("u", 404, "x"), "c": "<p></p>"}, today="2026-12-01")
        self.assertEqual(self.state(), {"s:x:a": {"status": "not_found", "checked": "2026-12-01"},
                                        "s:x:c": {"status": "empty", "checked": "2026-12-01"}})

    def test_other_errors_are_not_recorded(self):
        self.run_fetch({"a": HttpError("u", 500, "x")}, ids=["s:x:a"], today="2026-12-01")
        self.assertEqual(self.state(), {})

    def test_recent_state_is_skipped_for_30_days(self):
        self.save_state("2026-12-01")
        result = self.run_fetch({"a": S_HTML, "b": S_HTML, "c": S_HTML}, today="2026-12-31")
        self.assertEqual(result["saved"], ["s:x:b", "s:x:c"])
        self.assertEqual(result["deferred"], 1)
        self.assertIn("s:x:a", self.state())

    def test_expired_state_is_retried_and_removed_on_success(self):
        self.save_state("2026-12-01")
        result = self.run_fetch({"a": S_HTML}, ids=["s:x:a"], today="2027-01-01")
        self.assertEqual((result["saved"], result["deferred"]), (["s:x:a"], 0))
        self.assertEqual(self.state(), {})

    def test_refresh_ignores_state_and_removes_on_success(self):
        self.save_state("2026-12-01")
        result = self.run_fetch({"a": S_HTML}, ids=["s:x:a"], refresh=True, today="2026-12-02")
        self.assertEqual(result["saved"], ["s:x:a"])
        self.assertEqual(self.state(), {})

    def test_dry_run_keeps_state(self):
        self.save_state("2026-12-01")
        before = (self.dir / "episodes_state.yaml").read_bytes()
        self.run_fetch({"a": S_HTML}, ids=["s:x:a"], today="2027-01-01", dry_run=True)
        self.assertEqual((self.dir / "episodes_state.yaml").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
