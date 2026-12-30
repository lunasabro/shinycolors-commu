"""リポジトリの実データと、索引の作成・照合コードの整合性テスト。ファイルは書き換えない。

  python -m unittest discover -s tests -v

assets/shot-search.js を実際に動かして比べるテストは、node がない環境ではスキップする。
"""
import base64
import contextlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from pipeline.models import load_json, load_yaml  # noqa: E402
from pipeline.validate import validate_all  # noqa: E402

# build_commu_index → commu_text は読み込み時に numpy を import する（索引の作成では使わない）
if importlib.util.find_spec("numpy"):
    import build_commu_index as bci  # noqa: E402
else:
    with mock.patch.dict(sys.modules, {"numpy": types.ModuleType("numpy")}):
        import build_commu_index as bci  # noqa: E402

JS_PATH = ROOT / "assets" / "shot-search.js"
INDEX_PATH = ROOT / "commu_index.json"

SAMPLES = [
    "",
    "あい",
    "プロデューサーさん、おはようございます！",
    "ｱｲﾄﾞﾙ　ﾏｽﾀｰ　Ｓｈｉｎｙ Ｃｏｌｏｒｓ ２８３",
    "「……えへへ」\n（むんっ）～♪★ 〆の一々",
    "W.I.N.G. ヴァヺー ぁゖ 一鿿",
    "𠮷野家 😀 İ ß ① ㍻ ㌀",
    "ほわっとした気持ちになれるような、そんなステージにしたいんです" * 3,
]


def data_json_ids():
    data = load_json(ROOT / "data.json")
    i = data["cols"].index("id")
    return [r[i] for r in data["rows"]]


def yaml_ids():
    return [x["id"] for name in ("cards.yaml", "scenarios.yaml") for x in load_yaml(ROOT / "data" / name)]


class RepositoryDataTest(unittest.TestCase):
    def test_validate_all_has_no_errors(self):
        errors, _ = validate_all(ROOT)
        self.assertEqual(errors, [])

    def test_row_count_matches_yaml(self):
        ids, rows = yaml_ids(), data_json_ids()
        self.assertEqual(len(rows), len(ids))
        self.assertGreaterEqual(len(rows), 1000)
        self.assertEqual(sorted(rows), sorted(ids))


class CommuIndexFileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = load_json(INDEX_PATH)

    def test_parameters_match_builder(self):
        self.assertEqual((self.index["bits"], self.index["n"]), (bci.BITS, bci.N))

    def test_all_keys_exist(self):
        self.assertTrue(self.index["entries"])
        keys = {e["key"] for e in self.index["entries"]}
        self.assertEqual(keys - set(data_json_ids()), set())
        self.assertEqual(keys - set(yaml_ids()), set())

    def test_grams_are_well_formed(self):
        for n, e in enumerate(self.index["entries"]):
            raw = base64.b64decode(e["g"], validate=True)
            self.assertTrue(raw and len(raw) % 3 == 0, n)
            values = [int.from_bytes(raw[i:i + 3], "big") for i in range(0, len(raw), 3)]
            self.assertEqual(values, sorted(set(values)), n)
            self.assertLess(values[-1], 1 << bci.BITS, n)


class BuildCommuIndexTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_norm(self):
        self.assertEqual(bci.norm("ｱｲﾄﾞﾙ、Ｓｈｉｎｙ！ ２８３……\n々〆ー"), "アイドルshiny283々〆ー")
        self.assertEqual(bci.norm("。、！？「」 "), "")

    def test_fnv1a_known_values(self):
        for text, value in (("", 0x811C9DC5), ("a", 0xE40C292C), ("foobar", 0xBF9CF968)):
            self.assertEqual(bci.fnv1a(text), value, text)

    def test_grams(self):
        self.assertEqual(bci.grams("あい"), [])
        mask = (1 << bci.BITS) - 1
        self.assertEqual(bci.grams("あい、うえ"), sorted({bci.fnv1a("あいう") & mask, bci.fnv1a("いうえ") & mask}))
        self.assertEqual(bci.grams("ああああ"), [bci.fnv1a("あああ") & mask])

    def test_resolve(self):
        items = {"id1": ("サポートアイドル", "名前", "2020-01-02")}
        by_old_key = {items["id1"]: ["id1"]}
        self.assertEqual(bci.resolve("# id1|題|続き", items, by_old_key), (["id1"], "題|続き"))
        self.assertEqual(bci.resolve("# サポートアイドル|名前|2020/1/2|題", items, by_old_key), (["id1"], "題"))
        self.assertEqual(bci.resolve("# サポートアイドル|名前|不明", items, by_old_key), ([], ""))
        self.assertEqual(bci.resolve("# 知らない行", items, by_old_key), ([], ""))

    def test_check_shrink(self):
        out = self.tmp / "index.json"
        bci.check_shrink(str(out), 1)  # 前回がなければ通る
        out.write_text(json.dumps({"entries": [{}] * 10}), encoding="utf-8")
        bci.check_shrink(str(out), 5)
        for count in (0, 4):
            with self.assertRaises(SystemExit):
                bci.check_shrink(str(out), count)
        out.write_text("{", encoding="utf-8")
        with self.assertRaises(SystemExit):
            bci.check_shrink(str(out), 5)

    def test_main_builds_index(self):
        item_id = data_json_ids()[0]
        texts = self.tmp / "texts"
        texts.mkdir()
        (texts / "a.txt").write_text(f"# {item_id}|題\nおはようございます\n## 選択肢: はい\nがんばりましょうね\n",
                                     encoding="utf-8")
        out = self.tmp / "index.json"
        argv = ["build_commu_index.py", str(texts), "-o", str(out), "--data", str(ROOT / "data.json")]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stderr(io.StringIO()):
            bci.main()
        index = load_json(out)
        self.assertEqual((index["bits"], index["n"]), (bci.BITS, bci.N))
        self.assertEqual([(e["key"], e["title"], e.get("choice")) for e in index["entries"]],
                         [(item_id, "題", None), (item_id, "題", "はい")])
        raw = base64.b64decode(index["entries"][0]["g"])
        self.assertEqual([int.from_bytes(raw[i:i + 3], "big") for i in range(0, len(raw), 3)],
                         bci.grams("おはようございます"))


def js_snippet(pattern):
    m = re.search(pattern, JS_PATH.read_text(encoding="utf-8"), re.M | re.S)
    if not m:
        raise AssertionError(f"shot-search.js に該当のコードがありません: {pattern}")
    return m.group(0)


class JsHashParityTest(unittest.TestCase):
    def test_source_constants(self):
        """node がなくても、定義の食い違いに気づけるようにする。"""
        keep = js_snippet(r"const KEEP = /.*?/g;")
        self.assertEqual(keep[len("const KEEP = /"):-len("/g;")], bci.KEEP.pattern)
        self.assertIn('s.normalize("NFKC").toLowerCase().replace(KEEP, "")', js_snippet(r"const norm = [^\n]*"))
        body = js_snippet(r"function fnv1a\(s\) \{.*?^  \}")
        self.assertIn("0x811c9dc5", body)
        self.assertIn("0x01000193", body)
        js_snippet(r"const mask = \(1 << j\.bits\) - 1;")
        js_snippet(r"fnv1a\(t\.slice\(i, i \+ j\.n\)\) & mask")

    @unittest.skipUnless(shutil.which("node"), "node がありません")
    def test_same_results_as_js(self):
        script = "\n".join([
            js_snippet(r"const KEEP = /.*?/g;"),
            js_snippet(r"const norm = [^\n]*"),
            js_snippet(r"function fnv1a\(s\) \{.*?^  \}"),
            'const input = JSON.parse(require("fs").readFileSync(0, "utf8"));',
            "const j = { bits: input.bits, n: input.n };",
            js_snippet(r"const mask = .*?return out;\s*\};"),
            "console.log(JSON.stringify(input.samples.map((s) => ({",
            "  norm: norm(s), hash: fnv1a(norm(s)), grams: [...grams(s)].sort((a, b) => a - b) }))));",
        ])
        payload = json.dumps({"bits": bci.BITS, "n": bci.N, "samples": SAMPLES})
        run = subprocess.run([shutil.which("node"), "-e", script], input=payload, capture_output=True,
                             text=True, encoding="utf-8", timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        for sample, js in zip(SAMPLES, json.loads(run.stdout), strict=True):
            with self.subTest(sample=sample[:30]):
                self.assertEqual(bci.norm(sample), js["norm"])
                self.assertEqual(bci.fnv1a(bci.norm(sample)), js["hash"])
                self.assertEqual(bci.grams(sample), js["grams"])


if __name__ == "__main__":
    unittest.main()
