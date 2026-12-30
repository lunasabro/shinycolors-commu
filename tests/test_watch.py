"""自動ウォッチャーと未分類セッションの一括確定のテスト。

画面はすべて合成し、実際のデスクトップは撮らない（grab_screen は差し替える）。
OCR エンジンとネットワークは使わない（サーバーは 127.0.0.1 だけで待ち受ける）。
"""
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from matcher import features, layout, ocr, watch  # noqa: E402
from matcher.search import CatalogLookup  # noqa: E402
from matcher.server import create_server  # noqa: E402
from matcher.store import PENDING_PREFIX, MatcherStore  # noqa: E402

W, H = 1280, 720
BACKGROUNDS = {"day": (90, 170, 250), "night": (30, 35, 60), "evening": (230, 130, 60)}
EP_TITLE = "真乃ならできる"
EP_PARENT = "p:櫻木真乃:2018-04-24:ほわっとスマイル"
SPEAKER = "櫻木真乃"
LINE = "プロデューサーさん、おはようございます"


# ---------------------------------------------------------------- 合成フレーム


def commu_frame(chars=8, bg="day", costume=(244, 242, 236), title=False) -> Image.Image:
    """背景 + 立ち絵 + 台詞枠（chars 文字ぶんの模様）+ 右下の早送り×4 ボタン。"""
    img = Image.new("RGB", (W, H), BACKGROUNDS[bg])
    d = ImageDraw.Draw(img)
    d.ellipse((565, 130, 715, 290), fill=(255, 220, 200))
    d.polygon(((520, 300), (760, 300), (840, 560), (440, 560)), fill=costume)
    d.rectangle((200, 560, 1050, 705), fill=(245, 245, 250))
    for i in range(chars):
        x = 260 + i * 45
        d.rectangle((x, 600, x + 30, 640), fill=(50, 50, 60))
    d.rectangle((1065, 615, 1165, 710), fill=(255, 255, 255))  # ボタンの白地
    d.rectangle((1085, 650, 1140, 670), fill=(40, 90, 220))  # 青い ON の文字
    if title:
        d.rectangle((151, 97, 522, 137), fill=(250, 250, 250))
        for x in range(200, 440, 40):
            d.rectangle((x, 107, x + 20, 127), fill=(50, 50, 60))
    return img


def normal_frame() -> Image.Image:
    """早送りボタンのない通常の画面。"""
    img = Image.new("RGB", (W, H), (70, 120, 90))
    ImageDraw.Draw(img).rectangle((200, 100, 1000, 500), fill=(240, 240, 240))
    return img


class FakeOcr(ocr.OcrBackend):
    """切り出し画像の大きさで、どの領域を読まれたかを見分ける。"""

    name = "fake"

    def __init__(self, title=EP_TITLE):
        self.title = title

    def recognize(self, img):
        x, y, w, h = layout.REGIONS["title"]
        if img.size == (round(W * w), round(H * h)):
            return self.title
        return LINE if img.height > 80 else SPEAKER


def temp_dir(case: unittest.TestCase) -> Path:
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    return Path(tmp.name)


def open_store(case: unittest.TestCase, path: Path) -> MatcherStore:
    store = MatcherStore(path)
    case.addCleanup(store.close)  # 後入れ先出しなので、一時フォルダの削除より先に閉じる
    return store


def block_real_capture(case: unittest.TestCase) -> None:
    """差し替え漏れがあっても、実際の画面を撮らないようにする。"""
    patcher = mock.patch.object(
        watch.ImageGrab, "grab", side_effect=AssertionError("実画面は撮らない")
    )
    patcher.start()
    case.addCleanup(patcher.stop)


def patch_grab(case: unittest.TestCase, grab_fn) -> None:
    patcher = mock.patch.object(watch, "grab_screen", grab_fn)
    patcher.start()
    case.addCleanup(patcher.stop)


def wait_until(case: unittest.TestCase, condition, message: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            case.fail(f"時間内に条件を満たしませんでした: {message}")
        time.sleep(0.01)


# ---------------------------------------------------------------- 判定


class CommuDetectionTest(unittest.TestCase):
    def detect(self, img):
        return watch.is_commu_screen(img, layout.find_game_rect(img))

    def test_fast_forward_button(self):
        for bg in BACKGROUNDS:
            with self.subTest(bg=bg):
                self.assertTrue(self.detect(commu_frame(bg=bg)))
        self.assertFalse(self.detect(normal_frame()))

    def test_letterboxed_screen(self):
        canvas = Image.new("RGB", (W, 800))
        canvas.paste(commu_frame(), (0, 40))
        self.assertTrue(self.detect(canvas))

    def test_white_area_without_blue_is_not_commu(self):
        img = normal_frame()
        ImageDraw.Draw(img).rectangle((1065, 615, 1165, 710), fill=(255, 255, 255))
        self.assertFalse(self.detect(img))


# ---------------------------------------------------------------- ステートマシン


class CommuWatcherFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = CatalogLookup()

    def setUp(self):
        block_real_capture(self)
        self.store = open_store(self, temp_dir(self) / "m.db")

    def watcher(self, **options):
        options.setdefault("ocr_backend", ocr.NullOcrBackend())
        return watch.CommuWatcher(self.store, **options)

    def feed(self, watcher, *frames):
        return [watcher.process_frame(f) for f in frames]

    def test_typewriter_is_ignored_and_still_screen_is_saved_once(self):
        w = self.watcher()
        typing = self.feed(w, *(commu_frame(chars=n) for n in (2, 4, 6, 8, 10)))
        self.assertEqual([r["reason"] for r in typing], ["moving"] * 5)
        self.assertEqual(self.store.stats()["frames"], 0)

        still = self.feed(w, *(commu_frame(chars=10) for _ in range(5)))
        self.assertEqual([r["reason"] for r in still], ["saved"] + ["unchanged"] * 4)
        self.assertEqual(self.store.stats()["frames"], 1)

        # 次の台詞も、打ち終わって止まってから 1 回だけ
        following = self.feed(w, *(commu_frame(chars=n) for n in (2, 4, 4, 4)))
        self.assertEqual([r["saved"] for r in following], [False, False, True, False])
        self.assertEqual([f["seq"] for f in self.store.list_frames(w.parent_id)], [1, 2])

    def test_background_and_costume_changes_are_saved_with_same_text(self):
        w = self.watcher()
        self.feed(w, commu_frame(), commu_frame())
        for label, changed in (
            ("背景", commu_frame(bg="night")),
            ("立ち絵", commu_frame(bg="night", costume=(215, 25, 45))),
        ):
            with self.subTest(changed=label):
                before = self.store.stats()["frames"]
                results = self.feed(w, changed, changed, changed)
                # 切り替わった直後は待ち、次の静止フレームで保存する
                self.assertEqual([r["reason"] for r in results], ["moving", "saved", "unchanged"])
                self.assertEqual(self.store.stats()["frames"], before + 1)
                saved_id = next(r["frame_id"] for r in results if r["saved"])
                saved = self.store.get_frame(saved_id)["scene_vec"]
                expected = features.extract_all(changed)["scene"]
                self.assertAlmostEqual(float(saved @ expected), 1.0, places=5)

    def test_background_fade_is_saved_once_after_it_finishes(self):
        w = self.watcher()
        self.feed(w, commu_frame(), commu_frame())
        start, end = commu_frame(), commu_frame(bg="night")
        fading = self.feed(w, *(Image.blend(start, end, i / 8) for i in range(1, 9)))
        self.assertEqual([r["reason"] for r in fading], ["moving"] * 8)
        self.assertEqual(self.store.stats()["frames"], 1)

        still = self.feed(w, end, end, end)
        self.assertEqual([r["reason"] for r in still], ["saved", "unchanged", "unchanged"])
        self.assertEqual(self.store.stats()["frames"], 2)
        saved = self.store.get_frame(still[0]["frame_id"])["scene_vec"]
        self.assertAlmostEqual(float(saved @ features.extract_all(end)["scene"]), 1.0, places=5)

    def test_session_is_split_after_away_frames(self):
        w = self.watcher(away_frames=3)
        first = self.feed(w, commu_frame(), commu_frame())[-1]
        first_parent = w.parent_id
        self.assertTrue(first_parent.startswith(PENDING_PREFIX))

        # away_frames 未満の中断は同じセッションのまま
        self.feed(w, normal_frame(), normal_frame(), commu_frame(), commu_frame())
        self.assertEqual(w.parent_id, first_parent)
        self.assertEqual(self.store.stats()["frames"], 1)

        away = self.feed(w, normal_frame(), normal_frame(), normal_frame())
        self.assertEqual([r["reason"] for r in away],
                         ["not_commu", "not_commu", "session_closed"])
        self.assertEqual(w.session_id, "")

        second = self.feed(w, commu_frame(), commu_frame())[-1]
        self.assertTrue(second["saved"])
        self.assertNotEqual(second["session_id"], first["session_id"])
        self.assertTrue(w.parent_id.startswith(PENDING_PREFIX))
        self.assertNotEqual(w.parent_id, first_parent)
        self.assertEqual(self.store.stats()["pending_sessions"], 2)

    def test_title_confirms_session_and_promotes_saved_frames(self):
        w = self.watcher(ocr_backend=FakeOcr(), catalog=self.catalog)
        saved = self.feed(w, commu_frame(), commu_frame())[-1]
        self.assertTrue(saved["saved"])
        pending = w.parent_id
        self.assertTrue(pending.startswith(PENDING_PREFIX))

        self.feed(w, commu_frame(chars=12, title=True), commu_frame(chars=12, title=True))
        self.assertEqual((w.parent_id, w.ep, w.ep_title), (EP_PARENT, "ep02", EP_TITLE))
        self.assertEqual(self.store.list_frames(pending), [])
        self.assertEqual(self.store.stats()["pending_frames"], 0)
        frames = self.store.list_frames(EP_PARENT)
        self.assertEqual(len(frames), 2)
        self.assertIn(saved["frame_id"], [f["id"] for f in frames])
        for f in frames:
            self.assertEqual((f["ep"], f["ep_title"]), ("ep02", EP_TITLE))

    def test_unknown_title_stays_pending(self):
        w = self.watcher(ocr_backend=FakeOcr(title="どこにもない話"), catalog=self.catalog)
        self.feed(w, commu_frame(title=True), commu_frame(title=True))
        self.assertTrue(w.parent_id.startswith(PENDING_PREFIX))
        self.assertEqual(self.store.stats()["pending_frames"], 1)


# ---------------------------------------------------------------- ストア


class PendingSessionStoreTest(unittest.TestCase):
    OLD = PENDING_PREFIX + "20260101-000000_000"
    NEW = PENDING_PREFIX + "20260102-000000_000"

    def setUp(self):
        self.store = open_store(self, temp_dir(self) / "m.db")
        self.old_ids = [
            self.store.add_frame(self.OLD, seq=i + 1, speaker=SPEAKER if i % 2 else "",
                                 text=f"台詞{i}", ep_title="仮の題" if i == 3 else "")
            for i in range(10)
        ]
        self.new_ids = [self.store.add_frame(self.NEW, seq=1, speaker="風野灯織", text="別の台詞")]
        self.store.add_frame(EP_PARENT, ep="ep01", seq=1, text="確定済み")
        self.store.add_frame("xpending:not-a-session", text="前方一致しない")

    def test_list_pending_sessions(self):
        sessions = self.store.list_pending_sessions()
        self.assertEqual([s["parent_id"] for s in sessions], [self.NEW, self.OLD])
        old = sessions[1]
        self.assertEqual(old["session_id"], "20260101-000000_000")
        self.assertEqual((old["count"], old["first_frame_id"], old["last_frame_id"]),
                         (10, self.old_ids[0], self.old_ids[-1]))
        self.assertEqual(old["sample_frame_ids"], [self.old_ids[i] for i in (0, 3, 6, 9)])
        self.assertEqual(old["ep_title_guess"], "仮の題")
        self.assertEqual(old["speakers"], [SPEAKER])
        self.assertTrue(old["created_at"])
        self.assertEqual(sessions[0]["sample_frame_ids"], self.new_ids)

    def test_list_frames(self):
        frames = self.store.list_frames(self.OLD)
        self.assertEqual([f["id"] for f in frames], self.old_ids)
        self.assertEqual([f["seq"] for f in frames], list(range(1, 11)))
        self.assertEqual(len(self.store.list_frames(self.OLD, limit=3)), 3)
        self.assertEqual(len(self.store.list_frames(EP_PARENT, ep="ep01")), 1)
        self.assertEqual(self.store.list_frames(EP_PARENT, ep="ep02"), [])

    def test_reassign_parent_and_stats(self):
        stats = self.store.stats()
        self.assertEqual((stats["pending_sessions"], stats["pending_frames"]), (2, 11))

        self.assertEqual(self.store.reassign_parent(self.OLD, EP_PARENT, ep="ep02"), 10)
        moved = self.store.list_frames(EP_PARENT, ep="ep02")
        self.assertEqual([f["id"] for f in moved], self.old_ids)
        self.assertEqual([f["seq"] for f in moved], list(range(1, 11)))
        self.assertEqual(moved[3]["ep_title"], "仮の題")  # ep_title が空なら元の値を残す
        self.assertEqual(self.store.list_frames(self.OLD), [])

        stats = self.store.stats()
        self.assertEqual((stats["pending_sessions"], stats["pending_frames"]), (1, 1))
        self.assertEqual(self.store.reassign_parent(self.OLD, EP_PARENT), 0)
        with self.assertRaises(ValueError):
            self.store.reassign_parent(self.NEW, "")


# ---------------------------------------------------------------- スレッド制御と API


class WatcherControllerAndServerApiTest(unittest.TestCase):
    def setUp(self):
        block_real_capture(self)
        self.dir = temp_dir(self)
        self.db = self.dir / "m.db"

    # ---- WatcherController

    def controller(self, grab_fn, **kwargs):
        patch_grab(self, grab_fn)
        controller = watch.WatcherController(self.db, **kwargs)
        self.addCleanup(controller.stop)  # grab の差し替えを戻す前に止める
        return controller

    def test_start_status_stop(self):
        frame = commu_frame()
        saved = threading.Event()
        controller = self.controller(lambda *a: (frame, True), on_saved=lambda r: saved.set())
        self.assertFalse(controller.status()["running"])
        self.assertTrue(controller.stop())

        started = []
        threads = [
            threading.Thread(
                target=lambda: started.append(controller.start(interval=0.01, use_ocr=False))
            )
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertEqual(sorted(started), [False] * 7 + [True])

        self.assertTrue(saved.wait(20))
        wait_until(self, lambda: controller.status()["frames"] >= 5, "5 フレーム処理")
        status = controller.status()
        self.assertEqual(
            (status["running"], status["window_found"], status["in_commu"], status["saved_count"]),
            (True, True, True, 1),
        )
        self.assertTrue(status["parent_id"].startswith(PENDING_PREFIX))

        self.assertTrue(controller.stop())
        self.assertFalse(controller.running)
        self.assertFalse(controller.status()["running"])
        self.assertTrue(controller.start(interval=0.01, use_ocr=False))  # 再開できる
        self.assertTrue(controller.stop())

    def test_grab_error_and_missing_window_do_not_stop_the_thread(self):
        mode = {"value": "error"}

        def grab_fn(*args):
            if mode["value"] == "error":
                raise OSError("画面ロック中")
            return None, False

        controller = self.controller(grab_fn)
        with self.assertLogs("matcher.watch", "WARNING"):
            controller.start(interval=0.01, use_ocr=False)
            wait_until(self, lambda: controller.status()["error"], "エラーの記録")
        self.assertTrue(controller.running)
        mode["value"] = "missing"
        wait_until(self, lambda: controller.status()["reason"] == "not_commu", "回復")
        status = controller.status()
        self.assertEqual((status["error"], status["window_found"], status["frames"]), ("", False, 0))
        self.assertTrue(controller.stop())

    def test_invalid_interval(self):
        controller = self.controller(lambda *a: (None, False))
        with self.assertRaises(ValueError):
            controller.start(interval=0)
        self.assertFalse(controller.running)

    # ---- API

    def serve(self):
        server = create_server(port=0, db_path=self.db, ocr_prefer="null")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)

        self.addCleanup(stop)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def api(self, path, body=None, status=200):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {} if body is None else {"Content-Type": "application/json"}
        request = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=30) as res:
                code, raw = res.status, res.read()
        except urllib.error.HTTPError as e:
            with e:
                code, raw = e.code, e.read()
        self.assertEqual(code, status, raw)
        return json.loads(raw)

    def test_pending_assign_and_delete(self):
        keep, drop = PENDING_PREFIX + "keep", PENDING_PREFIX + "drop"
        with MatcherStore(self.db) as store:
            frame_id = store.add_frame(keep, seq=1, speaker=SPEAKER, text=LINE)
            auto = store.add_frame(keep, seq=None)  # 採番は最大値の次
            self.assertEqual(store.get_frame(auto)["seq"], 2)
            store.delete_frame(auto)
            store.add_frame(drop, seq=1, text="捨てる台詞です")
        self.serve()

        status = self.api("/api/watch/status")
        self.assertEqual((status["running"], status["saved_count"]), (False, 0))
        self.assertEqual({s["parent_id"] for s in self.api("/api/pending")}, {keep, drop})
        # 確定の前に一度検索して、キャッシュを作らせる
        self.assertEqual(self.api("/api/search", {"text": LINE})["hits"][0]["parent_id"], keep)

        for label, body in (
            ("未分類でない ID", {"old_parent_id": EP_PARENT, "new_parent_id": EP_PARENT}),
            ("接頭辞だけ", {"old_parent_id": PENDING_PREFIX, "new_parent_id": EP_PARENT}),
            ("存在しない親", {"old_parent_id": keep, "new_parent_id": "p:なし"}),
        ):
            with self.subTest(label):
                self.assertIn("error", self.api("/api/pending/assign", body, status=400))
        self.assertIn("error", self.api("/api/pending/delete", {"parent_id": EP_PARENT}, 400))
        self.assertEqual(len(self.api("/api/pending")), 2)

        result = self.api("/api/pending/assign",
                          {"old_parent_id": keep, "new_parent_id": EP_PARENT, "ep": "ep02"})
        self.assertEqual((result["updated"], result["stats"]["pending_sessions"]), (1, 1))

        hit = self.api("/api/search", {"text": LINE})["hits"][0]
        self.assertEqual(
            (hit["frame_id"], hit["parent_id"], hit["ep"], hit["ep_title"]),
            (frame_id, EP_PARENT, "ep02", EP_TITLE),  # ep_title はカタログから補う
        )
        self.assertEqual((hit["card"]["id"], hit["card"]["name"] != ""), (EP_PARENT, True))

        result = self.api("/api/pending/delete", {"parent_id": drop})
        self.assertEqual((result["deleted"], result["stats"]["frames"]), (1, 1))
        self.assertEqual(self.api("/api/pending"), [])

    def test_recording_session_cannot_be_moved_until_stopped(self):
        frame = commu_frame()
        patch_grab(self, lambda *a: (frame, True))
        self.serve()

        started = self.api("/api/watch/start", {"interval": 0.1, "use_ocr": False})
        self.assertTrue(started["started"])
        wait_until(self, lambda: self.api("/api/watch/status")["saved_count"] == 1, "1 件保存")
        parent_id = self.api("/api/watch/status")["parent_id"]
        assign = {"old_parent_id": parent_id, "new_parent_id": EP_PARENT, "ep": "ep02"}
        self.api("/api/pending/assign", assign, status=409)
        self.api("/api/pending/delete", {"parent_id": parent_id}, status=409)

        self.assertFalse(self.api("/api/watch/stop", {})["running"])
        self.assertEqual(self.api("/api/pending/assign", assign)["updated"], 1)


if __name__ == "__main__":
    unittest.main()
