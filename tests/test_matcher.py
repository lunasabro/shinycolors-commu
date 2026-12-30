"""matcher（ローカル照合エンジン）のテスト。画像はすべて合成し、DB は一時フォルダに作る。

ネットワークと OCR エンジンは使わない（サーバーは 127.0.0.1 だけで待ち受ける）。
"""
import base64
import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from matcher import features, layout, ocr  # noqa: E402
from matcher import ingest as ing  # noqa: E402
from matcher.search import CatalogLookup, MatcherEngine  # noqa: E402
from matcher.server import create_server  # noqa: E402
from matcher.store import MatcherStore  # noqa: E402
from pipeline.models import load_master  # noqa: E402

W, H = 1280, 720
SPEAKER = "櫻木真乃"
LINE = "プロデューサーさん……"


# ---------------------------------------------------------------- 合成スクショ


def _gradient(top, bottom, height):
    t = np.linspace(0.0, 1.0, height)[:, None, None]
    column = np.array(top) * (1 - t) + np.array(bottom) * t
    return Image.fromarray(np.repeat(column, W, axis=1).astype(np.uint8), "RGB")


def _day_park():
    img = _gradient((90, 170, 250), (200, 230, 255), H)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 430, W, H), fill=(90, 170, 70))
    for x in (30, 150, 1080, 1200):
        d.rectangle((x + 30, 300, x + 50, 460), fill=(110, 75, 40))
        d.ellipse((x - 40, 170, x + 120, 350), fill=(40, 130, 50))
    for x in (260, 800):
        d.ellipse((x, 40, x + 220, 100), fill=(250, 250, 250))
    return img


def _evening_river():
    img = _gradient((150, 60, 90), (255, 160, 60), H)
    d = ImageDraw.Draw(img)
    d.ellipse((1050, 60, 1170, 180), fill=(255, 225, 120))
    d.rectangle((0, 380, W, H), fill=(120, 70, 80))
    for y in range(400, 540, 22):
        d.line((0, y, W, y), fill=(250, 150, 80), width=5)
    d.polygon(((0, 380), (260, 300), (420, 380)), fill=(70, 40, 50))
    return img


def _night_office():
    img = _gradient((24, 28, 52), (48, 46, 68), H)  # 黒帯の判定（輝度 16 以下）にかからない暗さ
    d = ImageDraw.Draw(img)
    for x in (40, 180, 1000, 1140):  # 窓
        d.rectangle((x, 90, x + 100, 300), fill=(20, 40, 90), outline=(150, 150, 170), width=6)
        d.line((x + 50, 90, x + 50, 300), fill=(150, 150, 170), width=4)
        d.rectangle((x + 15, 230, x + 30, 250), fill=(250, 220, 120))
    d.rectangle((0, 420, W, H), fill=(55, 40, 35))
    return img


BACKGROUNDS = {"day": _day_park, "evening": _evening_river, "night": _night_office}
# 衣装: (本体, 差し色)
COSTUMES = {
    "white": ((244, 242, 236), (210, 190, 170)),
    "red": ((215, 25, 45), (255, 205, 60)),
    "blue": ((30, 70, 215), (120, 230, 255)),
}


def make_shot(bg: str, costume: str) -> Image.Image:
    """背景 + 立ち絵 + 話者名プレート + 台詞枠。文字の代わりの模様は全シーン共通。"""
    img = BACKGROUNDS[bg]()
    d = ImageDraw.Draw(img)
    main, accent = COSTUMES[costume]
    d.ellipse((530, 80, 750, 310), fill=(150, 90, 55))  # 髪
    d.ellipse((565, 130, 715, 290), fill=(255, 220, 200))  # 顔
    d.polygon(((520, 300), (760, 300), (800, 520), (480, 520)), fill=main)  # 上半身
    d.polygon(((480, 520), (800, 520), (880, 720), (400, 720)), fill=main)  # 下半身
    d.polygon(((600, 300), (680, 300), (640, 420)), fill=accent)
    d.rectangle((490, 500, 790, 535), fill=accent)

    d.rectangle((200, 560, 1080, 705), fill=(245, 245, 250), outline=(120, 120, 140), width=3)
    d.rectangle((230, 537, 500, 583), fill=(255, 150, 180))
    for x in range(260, 380, 24):
        d.rectangle((x, 551, x + 14, 569), fill=(255, 255, 255))
    for x in range(260, 700, 30):
        d.rectangle((x, 600, x + 18, 622), fill=(60, 60, 70))
    return img


def jpeg(img: Image.Image, quality: int) -> Image.Image:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return Image.open(io.BytesIO(buf.getvalue())).convert("RGB")


def letterbox(img: Image.Image, width: int, height: int) -> Image.Image:
    canvas = Image.new("RGB", (width, height), (0, 0, 0))
    canvas.paste(img, ((width - img.width) // 2, (height - img.height) // 2))
    return canvas


def degrade(img: Image.Image, seed: int, size=(W, 800)) -> Image.Image:
    """ノイズ → 上下の黒帯 → JPEG 劣化。"""
    rng = np.random.default_rng(seed)
    noisy = np.asarray(img, dtype=np.float32) + rng.normal(0, 8, (img.height, img.width, 3))
    noisy = Image.fromarray(np.clip(noisy, 0, 255).astype(np.uint8), "RGB")
    return jpeg(letterbox(noisy, *size), 45)


def data_url(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def quiet(_message):
    pass


def temp_dir(case: unittest.TestCase) -> Path:
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    return Path(tmp.name)


def open_store(case: unittest.TestCase, path: Path) -> MatcherStore:
    store = MatcherStore(path)
    case.addCleanup(store.close)  # 後入れ先出しなので、一時フォルダの削除より先に閉じる
    return store


def sample_parent_id(catalog: CatalogLookup) -> str:
    return catalog.find(SPEAKER, 1)[0]["id"]


# ---------------------------------------------------------------- テスト


class LayoutTest(unittest.TestCase):
    def test_16_9_is_unchanged(self):
        self.assertEqual(layout.find_game_rect(make_shot("day", "white")), (0, 0, W, H))

    def test_letterbox_is_removed(self):
        shot = make_shot("day", "white")
        for height in (800, 960):  # 16:10 と 4:3
            with self.subTest(height=height):
                rect = layout.find_game_rect(letterbox(shot, W, height))
                self.assertEqual(rect, (0, (height - H) // 2, W, H))
        self.assertEqual(layout.find_game_rect(letterbox(shot, 1600, H)), (160, 0, W, H))

    def test_dark_scenes_are_not_taken_as_bars(self):
        self.assertEqual(layout.find_game_rect(Image.new("RGB", (W, H))), (0, 0, W, H))
        # 上だけが真っ暗な 16:9 画面は、削ると比率が崩れるので全面を使う
        shot = make_shot("night", "blue")
        ImageDraw.Draw(shot).rectangle((0, 0, W, 200), fill=(0, 0, 0))
        self.assertEqual(layout.find_game_rect(shot), (0, 0, W, H))
        # ほぼ全面が暗転し、中央にだけ何か映っている場合
        blackout = Image.new("RGB", (W, H))
        ImageDraw.Draw(blackout).rectangle((600, 340, 680, 380), fill=(200, 200, 200))
        self.assertEqual(layout.find_game_rect(blackout), (0, 0, W, H))

    def test_region_sizes(self):
        expected = {
            "speaker": (410, 47), "text": (730, 112), "title": (371, 40), "scene": (1280, 518),
            "bg_left": (282, 518), "bg_right": (282, 518), "bg_top": (1280, 115),
            "chara": (768, 475),
        }
        for size in ((W, H), (W, 960)):
            with self.subTest(size=size):
                regions = layout.extract_regions(letterbox(make_shot("day", "red"), *size))
                self.assertEqual({k: regions[k].size for k in layout.REGIONS}, expected)

    def test_webp_thumbnail(self):
        data = layout.make_thumbnail_webp(letterbox(make_shot("day", "red"), W, 960))
        with Image.open(io.BytesIO(data)) as thumb:
            self.assertEqual((thumb.format, thumb.size), ("WEBP", (320, 180)))
            # 黒帯は含まれない（左上は空の色）
            self.assertGreater(sum(thumb.convert("RGB").getpixel((2, 2))), 200)


class FeaturesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vec = {
            (bg, costume): features.extract_all(make_shot(bg, costume))
            for bg, costume in (("day", "white"), ("evening", "white"), ("night", "white"),
                                ("day", "red"), ("day", "blue"))
        }

    def similarity(self, kind, a, b):
        return float(features.cosine_batch(self.vec[a][kind][None], self.vec[b][kind])[0])

    def test_shape_type_and_norm(self):
        for key, extracted in self.vec.items():
            for kind in ("bg", "chara", "scene"):
                with self.subTest(shot=key, kind=kind):
                    v = extracted[kind]
                    self.assertEqual((v.shape, v.dtype), ((256,), np.float32))
                    self.assertAlmostEqual(float(np.linalg.norm(v)), 1.0, places=5)

    def test_same_image_is_identical(self):
        again = features.extract_all(make_shot("day", "white"))
        for kind in ("bg", "chara", "scene"):
            score = features.cosine_batch(again[kind][None], self.vec["day", "white"][kind])
            self.assertAlmostEqual(float(score[0]), 1.0, places=5)

    def test_background_changes_lower_bg(self):
        for a, b in (("day", "evening"), ("day", "night"), ("evening", "night")):
            with self.subTest(pair=(a, b)):
                self.assertLess(self.similarity("bg", (a, "white"), (b, "white")), 0.85)

    def test_costume_changes_lower_chara_not_bg(self):
        for a, b in (("red", "blue"), ("white", "red"), ("white", "blue")):
            with self.subTest(pair=(a, b)):
                self.assertLess(self.similarity("chara", ("day", a), ("day", b)), 0.95)
                # 立ち絵は背景の切り出し範囲にかからないので、bg は変わらない
                self.assertGreater(self.similarity("bg", ("day", a), ("day", b)), 0.999)

    def test_bytes_roundtrip_and_zero_vector(self):
        v = self.vec["day", "white"]["bg"]
        np.testing.assert_array_equal(features.bytes_to_vec(features.vec_to_bytes(v)), v)
        self.assertEqual(float(features.cosine_batch(np.zeros((1, 256)), v)[0]), 0.0)


class MultimodalDisambiguationTest(unittest.TestCase):
    """話者も台詞も同じ 4 場面を、背景と衣装で見分ける。"""

    SCENES = {
        "ep01": ("day", "white"),
        "ep02": ("evening", "white"),
        "ep03": ("day", "red"),
        "ep04": ("night", "blue"),
    }

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.store = MatcherStore(Path(tmp.name) / "m.db")
        cls.addClassCleanup(cls.store.close)
        catalog = CatalogLookup()
        cls.parent_id = sample_parent_id(catalog)
        for ep, scene in cls.SCENES.items():
            shot = make_shot(*scene)
            extracted = features.extract_all(shot)
            cls.store.add_frame(
                cls.parent_id, ep=ep, speaker=SPEAKER, text=LINE,
                bg_vec=extracted["bg"], chara_vec=extracted["chara"],
                scene_vec=extracted["scene"], thumb_webp=layout.make_thumbnail_webp(shot),
            )
        cls.engine = MatcherEngine(cls.store, catalog=catalog, ocr_backend=ocr.NullOcrBackend())

    def queries(self):
        for seed, (ep, scene) in enumerate(self.SCENES.items()):
            yield ep, degrade(make_shot(*scene), seed)

    def test_image_with_same_line_and_speaker(self):
        for ep, image in self.queries():
            with self.subTest(ep=ep):
                result = self.engine.search(image=image, text=LINE, speaker=SPEAKER)
                gx, gy, gw, gh = result["query"]["game_rect"]
                self.assertEqual((gx, gw), (0, W))
                self.assertLessEqual(abs(gy - 40), 2)
                self.assertLessEqual(abs(gh - H), 2)
                hits = result["hits"]
                self.assertEqual(len(hits), 4)
                self.assertEqual(hits[0]["ep"], ep)
                self.assertGreater(hits[0]["score"], hits[1]["score"])
                breakdown = hits[0]["breakdown"]
                self.assertEqual(set(breakdown), {"text", "speaker", "bg", "chara", "scene"})
                self.assertNotIn(None, breakdown.values())
                # 本文と話者はどの候補も満点なので、順位は視覚特徴だけで決まっている
                for hit in hits:
                    self.assertEqual((hit["breakdown"]["text"], hit["breakdown"]["speaker"]),
                                     (1.0, 1.0))

    def test_image_only_when_ocr_reads_nothing(self):
        for ep, image in self.queries():
            with self.subTest(ep=ep):
                result = self.engine.search(image=image)  # NullOcrBackend: 本文も話者も空
                self.assertEqual(result["query"]["text"], "")
                top = result["hits"][0]
                self.assertEqual(top["ep"], ep)
                self.assertIsNone(top["breakdown"]["text"])
                self.assertIsNone(top["breakdown"]["speaker"])

    def test_text_only(self):
        result = self.engine.search(text=LINE)
        self.assertEqual(sorted(h["ep"] for h in result["hits"]), list(self.SCENES))
        for hit in result["hits"]:
            self.assertEqual(hit["breakdown"]["text"], 1.0)
            for key in ("bg", "chara", "scene"):
                self.assertIsNone(hit["breakdown"][key])


class IngestAndStoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir(self)
        self.db = self.dir / "m.db"
        self.store = open_store(self, self.db)
        self.catalog = CatalogLookup()
        self.parent_id = sample_parent_id(self.catalog)
        self.shots = self.dir / "shots"
        self.shots.mkdir()
        for name, scene in (("shot10", "night"), ("shot2", "evening"), ("shot1", "day")):
            make_shot(scene, "white").save(self.shots / f"{name}.png")

    def ingest_images(self, paths, **kwargs):
        return ing.ingest_images(
            self.store, paths, self.parent_id, ep="ep01", ocr=False,
            catalog=self.catalog, progress=quiet, **kwargs,
        )

    def rows(self):
        return [
            (r["seq"], Path(r["source_path"]).name, r["text"])
            for r in self.store.conn.execute("SELECT * FROM frames ORDER BY id")
        ]

    def write_jsonl(self, *items):
        path = self.dir / "records.jsonl"
        lines = (i if isinstance(i, str) else json.dumps(i, ensure_ascii=False) for i in items)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def run_cli(self, *argv):
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with contextlib.redirect_stdout(out):
            code = ing.main([*argv, "--db", str(self.db)])
        out.flush()
        return code, out.buffer.getvalue().decode("utf-8")

    def test_images_and_replace(self):
        self.assertEqual(self.ingest_images([self.shots])["added"], 3)
        self.assertEqual([r[:2] for r in self.rows()],
                         [(1, "shot1.png"), (2, "shot2.png"), (3, "shot10.png")])
        result = self.ingest_images([self.shots / "shot2.png"], replace=True)
        self.assertEqual((result["added"], result["deleted"]), (1, 3))
        self.assertEqual([r[:2] for r in self.rows()], [(1, "shot2.png")])

    def test_replace_with_broken_image_changes_nothing(self):
        self.ingest_images([self.shots])
        before = self.rows()
        broken = self.dir / "broken.png"
        broken.write_bytes(b"not an image")
        with self.assertRaises(ing.IngestError):
            self.ingest_images([self.shots / "shot1.png", broken], replace=True)
        self.assertEqual(self.rows(), before)

    def test_unknown_parent_id(self):
        with self.assertRaises(ing.IngestError):
            ing.ingest_images(self.store, [self.shots], "p:なし", ocr=False,
                              catalog=self.catalog, progress=quiet)

    def test_jsonl_mixed(self):
        path = self.write_jsonl(
            {"parent_id": self.parent_id, "ep": "ep01", "seq": 1, "speaker": SPEAKER,
             "text": LINE, "image_path": "shots/shot1.png"},
            {"parent_id": self.parent_id, "ep": "ep02", "text": "テキストだけ"},
        )
        result = ing.ingest_jsonl(self.store, path, catalog=self.catalog, progress=quiet)
        self.assertEqual(result, {"added": 2, "with_image": 1, "with_text": 2})
        stats = self.store.stats()
        self.assertEqual((stats["frames"], stats["with_visual"], stats["with_text"],
                          stats["parents"], stats["episodes"]), (2, 1, 2, 1, 2))

    def test_jsonl_rolls_back_on_bad_line(self):
        good = {"parent_id": self.parent_id, "text": LINE}
        for bad in ("{壊れた行", {"parent_id": self.parent_id},
                    {"parent_id": self.parent_id, "text": "a", "typo": 1},
                    {"parent_id": self.parent_id, "image_path": "none.png"}):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ing.IngestError, "2 行目"):
                    ing.ingest_jsonl(self.store, self.write_jsonl(good, bad),
                                     catalog=self.catalog, progress=quiet)
                self.assertEqual(self.store.stats()["frames"], 0)

    def test_bulk_insert_is_atomic(self):
        with self.assertRaises(ValueError):
            self.store.add_frames_bulk([{"parent_id": "x", "text": "a"}, {"text": "b"}])
        self.assertEqual(self.store.stats()["frames"], 0)

    def test_cli_delete_and_stats(self):
        for ep in ("ep01", "ep02", "ep02"):
            self.store.add_frame(self.parent_id, ep=ep, text=LINE)
        code, out = self.run_cli("stats")
        self.assertEqual(code, 0)
        self.assertIn("フレーム 3", out)

        code, out = self.run_cli("delete", "--parent-id", self.parent_id, "--ep", "ep02")
        self.assertEqual(code, 0)
        self.assertIn("削除 2件", out)
        self.assertEqual(self.store.stats()["frames"], 1)
        # 削除した行は全文検索にも出ない
        self.assertEqual(len(self.store.fts_candidates(LINE)), 1)

        self.assertEqual(self.store.delete_by_parent(self.parent_id), 1)
        self.assertEqual(self.store.stats()["frames"], 0)
        self.assertEqual(self.store.fts_candidates(LINE), [])


class FakeOcr(ocr.OcrBackend):
    name = "fake"

    def __init__(self, *answers):
        self.answers = iter(answers)

    def recognize(self, img):
        return next(self.answers)


class OcrSpeakerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = load_master()

    def resolve(self, raw):
        return ocr.resolve_speaker(raw, self.master)

    def test_given_name_becomes_full_name(self):
        for raw, expected in (("真乃", "櫻木真乃"), ("透", "浅倉透"), ("めぐる", "八宮めぐる"),
                              ("はづき", "七草はづき"), (SPEAKER, SPEAKER)):
            with self.subTest(raw=raw):
                self.assertEqual(self.resolve(raw), expected)

    def test_noise_characters_are_removed(self):
        for raw in ("【真乃】", " 真 乃 ｜", "・真乃。_", "櫻木 真乃:"):
            with self.subTest(raw=raw):
                self.assertEqual(self.resolve(raw), SPEAKER)
        self.assertEqual(self.resolve("|_。、"), "")
        self.assertEqual(self.resolve(""), "")

    def test_ambiguous_or_unknown_names_are_kept(self):
        self.assertEqual(self.resolve("大崎"), "大崎")  # 甘奈と甜花の両方に当たる
        self.assertEqual(self.resolve("甘奈・甜花"), "甘奈・甜花")  # 連名は 1 人にしない
        self.assertEqual(self.resolve("???"), "???")
        self.assertEqual(self.resolve("通りすがり"), "通りすがり")

    def test_extract_text_and_speaker(self):
        regions = layout.extract_regions(make_shot("day", "white"))
        read = ocr.extract_text_and_speaker(regions, FakeOcr("「真乃」", LINE), self.master)
        self.assertEqual((read["speaker"], read["speaker_raw"], read["text"], read["ocr_backend"]),
                         (SPEAKER, "「真乃」", LINE, "fake"))
        read = ocr.extract_text_and_speaker(regions, ocr.NullOcrBackend(), self.master)
        self.assertEqual((read["speaker"], read["text"]), ("", ""))


class FrameEditStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = open_store(self, temp_dir(self) / "m.db")
        self.first = self.store.add_frame("p:a", ep="ep01", ep_title="はじまり", speaker=SPEAKER, text=LINE)
        self.second = self.store.add_frame("p:b", text="夕焼けがきれいですね", bg_vec=np.ones(256))
        self.pending = self.store.add_frame("_pending:x", text=LINE)

    def ids(self, **kwargs):
        return [f["id"] for f in self.store.search_frames(**kwargs)["items"]]

    def test_search_frames(self):
        found = self.store.search_frames()
        self.assertEqual((found["total"], [f["id"] for f in found["items"]]),
                         (2, [self.second, self.first]))
        self.assertEqual([f["has_visual"] for f in found["items"]], [True, False])
        self.assertEqual(set(found["items"][0]), {
            "id", "parent_id", "ep", "ep_title", "seq", "speaker", "text", "has_visual", "created_at"})
        self.assertEqual(self.ids(include_pending=True), [self.pending, self.second, self.first])
        self.assertEqual(self.ids(parent_id="p:a"), [self.first])
        for q in ("プロデューサー", "真乃", "p:a", "はじま"):
            with self.subTest(q=q):
                self.assertEqual(self.ids(q=q), [self.first])
        for q in ("%", "_", "該当なし"):  # ワイルドカードとしては扱わない
            with self.subTest(q=q):
                self.assertEqual(self.ids(q=q), [])
        page = self.store.search_frames(limit=1, offset=1)
        self.assertEqual((page["total"], [f["id"] for f in page["items"]]), (2, [self.first]))

    def test_update_frame_refreshes_search_index(self):
        new_text = "海まで走りませんか"
        self.assertTrue(self.store.update_frame(self.first, text=new_text, speaker="風野灯織"))
        self.assertEqual(self.store.fts_candidates(new_text), [self.first])
        self.assertEqual(self.store.fts_candidates(LINE), [self.pending])
        frame = self.store.get_frame(self.first)
        self.assertEqual((frame["speaker"], frame["ep"], frame["ep_title"]),
                         ("風野灯織", "ep01", "はじまり"))
        self.assertEqual(frame["text_norm"], new_text)
        self.assertIn("海まで", frame["grams_text"])
        self.assertTrue(self.store.update_frame(self.first))
        self.assertFalse(self.store.update_frame(999, text="a"))
        self.assertFalse(self.store.update_frame(999))
        with self.assertRaises(ValueError):
            self.store.update_frame(self.first, parent_id="")

    def test_delete_frame(self):
        self.assertTrue(self.store.delete_frame(self.first))
        self.assertFalse(self.store.delete_frame(self.first))
        self.assertEqual(self.store.fts_candidates(LINE), [self.pending])
        self.assertEqual(self.ids(), [self.second])


class ServerCase(unittest.TestCase):
    """クラスごとに空の DB でサーバーを立てる。"""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        server = create_server(port=0, db_path=Path(tmp.name) / "m.db", ocr_prefer="null")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)

        cls.addClassCleanup(stop)
        cls.base = f"http://127.0.0.1:{server.server_address[1]}"
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        cls.parent_id = sample_parent_id(server.app.catalog)

    def request(self, path, body=None, content_type="application/json", headers=None):
        """(status, Content-Type, 本文) を返す。body があれば POST。"""
        headers = dict(headers or {})
        if body is not None:
            if not isinstance(body, bytes):
                body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = content_type
        req = urllib.request.Request(self.base + path, data=body, headers=headers)
        try:
            with self.opener.open(req, timeout=30) as res:
                return res.status, res.headers.get_content_type(), res.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers.get_content_type(), e.read()

    def json(self, path, body=None, status=200, **kwargs):
        code, content_type, data = self.request(path, body, **kwargs)
        self.assertEqual((code, content_type), (status, "application/json"), data)
        return json.loads(data)


class ServerApiTest(ServerCase):
    def test_ui_stats_and_catalog(self):
        code, content_type, data = self.request("/")
        self.assertEqual((code, content_type), (200, "text/html"))
        self.assertIn(b"<html", data.lower())

        stats = self.json("/api/stats")
        self.assertEqual(stats["ocr_backend"], "null")
        self.assertGreater(stats["catalog_count"], 0)
        self.assertIn("chara", stats["regions"])

        items = self.json("/api/catalog?limit=5&q=" + quote("真乃"))["items"]
        self.assertEqual(len(items), 5)
        for item in items:
            self.assertIn("真乃", " ".join([item["name"], *item["tags"], item["id"]]))

    def test_ingest_search_and_thumbnail(self):
        shot = make_shot("evening", "red")
        added = self.json("/api/ingest", {
            "parent_id": self.parent_id, "ep": "ep01", "speaker": SPEAKER, "text": LINE,
            "image_base64": data_url(shot),
        })
        self.assertEqual(added["stats"]["frames"], 1)

        found = self.json("/api/search", {"image_base64": data_url(degrade(shot, 1)), "text": LINE})
        top = found["hits"][0]
        self.assertEqual((top["frame_id"], top["ep"]), (added["frame_id"], "ep01"))

        code, content_type, data = self.request(f"/api/thumb/{added['frame_id']}")
        self.assertEqual((code, content_type, data[8:12]), (200, "image/webp", b"WEBP"))

    def test_bad_requests(self):
        for path, body in (
            ("/api/search", {}),
            ("/api/search", b"{"),
            ("/api/search", [1]),
            ("/api/search", {"image_base64": "!!!"}),
            ("/api/search", {"text": "a", "top_k": 0}),
            ("/api/search", {"text": "a", "weights": {"nazo": 1}}),
            ("/api/ingest", {"parent_id": "p:なし", "text": "a"}),
            ("/api/ingest", {"parent_id": self.parent_id}),
            ("/api/catalog?limit=x", None),
        ):
            with self.subTest(path=path, body=body):
                self.assertIn("error", self.json(path, body, status=400))

    def test_wrong_content_type(self):
        for path in ("/api/search", "/api/ingest"):
            self.assertIn("error", self.json(path, {"text": "a"}, status=415,
                                             content_type="text/plain"))

    def test_not_found(self):
        self.json("/nazo", status=404)
        self.json("/api/thumb/999999", status=404)
        self.json("/api/nazo", {}, status=404)

    def test_foreign_host_is_rejected(self):
        self.json("/api/stats", status=403, headers={"Host": "example.com"})


class FramesApiTest(ServerCase):
    def add(self, **fields):
        body = {"parent_id": self.parent_id, "ep": "ep01", "text": LINE, **fields}
        return self.json("/api/ingest", body)["frame_id"]

    def test_list_update_delete(self):
        frame_id = self.add(speaker=SPEAKER, ep_title="旧タイトル")
        found = self.json(f"/api/frames?parent_id={quote(self.parent_id)}&q={quote('真乃')}&limit=5")
        self.assertEqual(found["total"], 1)
        item = found["items"][0]
        self.assertEqual((item["id"], item["ep_title"]), (frame_id, "旧タイトル"))
        self.assertTrue(item["card"]["name"])
        self.assertIn("ep_label", item)

        new_text = "海まで走りませんか"
        # 検索キャッシュを作ってから更新し、作り直されることを確かめる
        self.json("/api/search", {"text": LINE})
        updated = self.json("/api/frames/update", {"frame_id": frame_id, "text": new_text, "ep": "ep99"})
        self.assertTrue(updated["updated"])
        frame = updated["frame"]
        self.assertEqual((frame["text"], frame["ep"], frame["speaker"]), (new_text, "ep99", SPEAKER))
        self.assertEqual(frame["ep_title"], "")  # 前の話のタイトルは残さない
        self.assertEqual(updated["stats"]["frames"], 1)
        self.assertEqual(self.json("/api/search", {"text": new_text})["hits"][0]["text"], new_text)

        deleted = self.json("/api/frames/delete", {"frame_id": frame_id})
        self.assertEqual((deleted["deleted"], deleted["stats"]["frames"]), (True, 0))
        self.assertEqual(self.json("/api/frames")["total"], 0)
        self.assertEqual(self.json("/api/search", {"text": new_text})["hits"], [])

    def test_errors(self):
        for body in ({}, {"frame_id": "1"}, {"frame_id": True}, {"frame_id": 1},
                     {"frame_id": 1, "text": 5}, {"frame_id": 1, "parent_id": "p:なし"},
                     {"frame_id": 1, "parent_id": ""}):
            with self.subTest(update=body):
                self.assertIn("error", self.json("/api/frames/update", body, status=400))
        self.json("/api/frames/delete", {"frame_id": 0}, status=400)
        self.json("/api/frames?limit=x", status=400)
        self.json("/api/frames?offset=x", status=400)
        self.json("/api/frames/update", {"frame_id": 999999, "text": "a"}, status=404)
        self.json("/api/frames/delete", {"frame_id": 999999}, status=404)
        for path in ("/api/frames/update", "/api/frames/delete"):
            self.json(path, {"frame_id": 1}, status=415, content_type="text/plain")
        self.json("/api/frames", status=403, headers={"Host": "example.com"})


if __name__ == "__main__":
    unittest.main()
