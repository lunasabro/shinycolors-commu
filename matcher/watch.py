"""無操作ウォッチャー: コミュ画面の静止フレームを自動で DB に保存する。

使い方:
  python -m matcher.watch [--window シャイニーカラーズ] [--fullscreen] [--parent-id ID] [--ep ep01]
                          [--interval 0.4] [--ocr auto|winocr|rapidocr|tesseract|null]
                          [--no-check-commu] [--db work/matcher.db]

親 ID を指定しないと、コミュごとに未分類（_pending:<日時>）として保存する。
話タイトルを OCR で読めて 1 件に絞れたときは、その親と話に付け替える。
画面の取得は Windows 専用（import とフレームの処理はどの OS でも動く）。
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import logging
import re
import sys
import threading
import time
from typing import Callable

import numpy as np
from PIL import Image, ImageGrab

from .features import FeatureExtractor, VisualFeatureExtractor
from .layout import REGIONS, crop_region, find_game_rect, make_thumbnail_webp
from .ocr import NullOcrBackend, OcrBackend, extract_text_and_speaker, get_ocr_backend
from .search import CatalogLookup
from .store import DEFAULT_DB, PENDING_PREFIX, MatcherStore, normalize_commu_text

log = logging.getLogger(__name__)

DEFAULT_WINDOW = "シャイニーカラーズ"
COMMU_FF_REGION = (0.84, 0.87, 0.06, 0.10)  # 右下の「早送り×4」（extension/offscreen.js と同じ）

_TITLE_FRAMES = 20  # タイトル帯はコミュの始まりにしか出ない
_TITLE_WHITENESS = 0.45
# Chrome / Edge のページ表示部分の子ウィンドウ
_VIEWPORT_CLASS = "Chrome_RenderWidgetHostHWND"


# ---------------------------------------------------------------- 画面の取得


_dpi_done = False


def _user32():
    """Windows の user32。使えない OS では None。"""
    global _dpi_done
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")  # windll と違い、argtypes の設定が他に影響しない
    if not _dpi_done:
        _dpi_done = True
        try:
            user32.SetProcessDPIAware()  # 拡大表示でも矩形と画素の位置を一致させる
        except (AttributeError, OSError):
            pass
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = (proc, wintypes.LPARAM)
    user32.EnumChildWindows.argtypes = (wintypes.HWND, proc, wintypes.LPARAM)
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.IsIconic.argtypes = (wintypes.HWND,)
    user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    user32.proc_type = proc
    return user32


def _rect_of(user32, hwnd) -> tuple[int, int, int, int] | None:
    from ctypes import wintypes

    r = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    if r.right - r.left < 64 or r.bottom - r.top < 64:
        return None
    return r.left, r.top, r.right, r.bottom


def find_window_rect(keyword: str = DEFAULT_WINDOW) -> tuple[int, int, int, int] | None:
    """タイトルに keyword（カンマ区切りはいずれか）を含む、一番手前のウィンドウの矩形。

    Chrome / Edge はタブやアドレスバーを除いたページ表示部分を返す（含めると
    ゲーム画面の位置を割り出せない）。それ以外はウィンドウ全体。
    """
    words = [w.strip().casefold() for w in str(keyword or "").split(",") if w.strip()]
    user32 = _user32()
    if user32 is None or not words:
        return None
    found: list = []

    def visit(hwnd, _):
        if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
            title = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title, len(title))
            if any(w in title.value.casefold() for w in words):
                rect = _rect_of(user32, hwnd)
                if rect:
                    found.append((hwnd, rect))
                    return False  # 列挙は手前から順なので、最初の 1 件でよい
        return True

    user32.EnumWindows(user32.proc_type(visit), 0)
    if not found:
        return None
    hwnd, rect = found[0]
    viewports: list = []

    def visit_child(child, _):
        name = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(child, name, len(name))
        if name.value == _VIEWPORT_CLASS and user32.IsWindowVisible(child):
            r = _rect_of(user32, child)
            if r:
                viewports.append(r)
        return True

    user32.EnumChildWindows(hwnd, user32.proc_type(visit_child), 0)
    return max(viewports, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]), default=rect)


def grab_screen(
    window_keyword: str = DEFAULT_WINDOW, fullscreen: bool = False
) -> tuple[Image.Image | None, bool]:
    """(画像, 取得できたか)。対象ウィンドウがなければ (None, False)。"""
    if fullscreen:
        _user32()  # DPI の設定
        return ImageGrab.grab(), True
    rect = find_window_rect(window_keyword)
    if rect is None:
        return None, False
    return ImageGrab.grab(bbox=rect, all_screens=True), True  # 2 枚目以降のモニタも撮る


# ---------------------------------------------------------------- 判定と指紋


def region_whiteness(img: Image.Image, game_rect, region) -> float:
    """領域内の白っぽい（明るく色の薄い）画素の割合。region は名前か比率の矩形。"""
    a = np.asarray(crop_region(img, game_rect, region), dtype=np.int16)
    mx = a.max(axis=2)
    return float(((mx > 205) & (mx - a.min(axis=2) < 45)).mean())


def is_commu_screen(img: Image.Image, game_rect) -> bool:
    """右下に「早送り×4」のボタン（白地に青い ON/OFF）があるか。"""
    if region_whiteness(img, game_rect, COMMU_FF_REGION) <= 0.5:
        return False
    a = np.asarray(crop_region(img, game_rect, COMMU_FF_REGION), dtype=np.int16)
    blue = (a[..., 2] > a[..., 0] + 40) & (a[..., 2] > 150)
    return bool(blue.mean() > 0.04)


def _dark_bits(img: Image.Image, game_rect, region, size) -> np.ndarray:
    small = crop_region(img, game_rect, region).resize(size, Image.Resampling.BILINEAR)
    return np.asarray(small, dtype=np.int16).sum(axis=2) < 300


def text_fingerprint(img: Image.Image, game_rect) -> tuple[np.ndarray, int]:
    """台詞枠の文字の形（暗い画素の配置）と、暗い画素の数。"""
    bits = _dark_bits(img, game_rect, REGIONS["text"], (256, 48))
    return bits, int(bits.sum())


def scene_fingerprint(img: Image.Image, game_rect) -> np.ndarray:
    small = crop_region(img, game_rect, "scene").resize((32, 18), Image.Resampling.BILINEAR)
    return np.asarray(small, dtype=np.float32)


def _bit_diff(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.mean(a != b))


# ---------------------------------------------------------------- ステートマシン


class CommuWatcher:
    """フレームを順に受け取り、止まっていて内容が変わったものだけを保存する。

    スレッドセーフではない。1 つのスレッドから使うこと。
    """

    def __init__(
        self,
        store: MatcherStore,
        catalog: CatalogLookup | None = None,
        extractor: FeatureExtractor | None = None,
        ocr_backend: OcrBackend | None = None,
        preset_parent_id: str = "",
        preset_ep: str = "",
        preset_ep_title: str = "",
        check_commu: bool = True,
        still_threshold: float = 0.004,
        text_change_threshold: float = 0.015,
        scene_change_threshold: float = 12.0,
        away_frames: int = 8,
        min_dark_pixels: int = 30,
        use_ocr: bool = True,
        scene_still_threshold: float = 3.0,
    ):
        self.store = store
        self.extractor = extractor or VisualFeatureExtractor()
        self.use_ocr = use_ocr
        self.ocr_backend = (ocr_backend or get_ocr_backend()) if use_ocr else NullOcrBackend()
        self.preset_parent_id = preset_parent_id
        self.preset_ep = preset_ep
        self.preset_ep_title = preset_ep_title
        self.check_commu = check_commu
        self.still_threshold = still_threshold
        self.text_change_threshold = text_change_threshold
        self.scene_change_threshold = scene_change_threshold
        self.scene_still_threshold = scene_still_threshold
        self.away_frames = away_frames
        self.min_dark_pixels = min_dark_pixels

        # タイトルからの推定が要るときだけ、カタログを読む
        self._infer = (
            not preset_parent_id and use_ocr and not isinstance(self.ocr_backend, NullOcrBackend)
        )
        if catalog is None and (self._infer or (preset_parent_id and preset_ep)):
            catalog = CatalogLookup()
        self.catalog = catalog
        if catalog and preset_parent_id and preset_ep and not preset_ep_title:
            self.preset_ep_title = catalog.episode(preset_parent_id, preset_ep)["title"]
        self._titles = self._title_index() if self._infer else {}
        self._last_session_stamp = ""
        self._reset()

    def _title_index(self) -> dict[str, set]:
        """正規化した話タイトル → {(parent_id, ep, title)}。"""
        index: dict[str, set] = {}
        for (parent_id, ep), e in self.catalog._episodes.items():
            key = normalize_commu_text(e["title"])
            if key:
                index.setdefault(key, set()).add((parent_id, ep, e["title"]))
        return index

    def _reset(self) -> None:
        self.session_id = self.parent_id = self.ep = self.ep_title = ""
        self.commu_frames = self.away_count = 0
        self._prev_text = self._prev_scene = None
        self._saved_text = self._saved_scene = self._title_bits = None

    def _start_session(self) -> None:
        now = datetime.datetime.now()
        stamp = now.strftime("%Y%m%d-%H%M%S_") + f"{now.microsecond // 1000:03d}"
        if stamp <= self._last_session_stamp.split("-r")[0]:
            stamp = f"{self._last_session_stamp}-r"  # 同じミリ秒に作り直しても混ざらないように
        self._last_session_stamp = self.session_id = stamp
        self.parent_id = self.preset_parent_id or PENDING_PREFIX + stamp
        self.ep, self.ep_title = self.preset_ep, self.preset_ep_title

    def _result(self, reason: str, in_commu: bool, frame_id: int | None = None) -> dict:
        return {
            "saved": frame_id is not None,
            "reason": reason,
            "frame_id": frame_id,
            "session_id": self.session_id,
            "in_commu": in_commu,
        }

    def mark_away(self) -> dict:
        """コミュ画面でない（ウィンドウがない場合を含む）フレームを 1 つ数える。"""
        self._prev_text = self._prev_scene = None  # 静止の判定は、続けて撮れた 2 枚で行う
        self.away_count += 1
        if self.session_id and self.away_count >= self.away_frames:
            self._reset()
            return self._result("session_closed", False)
        return self._result("not_commu", False)

    def _infer_episode(self, img: Image.Image, game_rect) -> None:
        """タイトル帯の話タイトルが 1 件に一致したら、親と話を確定する。"""
        if region_whiteness(img, game_rect, "title") <= _TITLE_WHITENESS:
            return
        bits = _dark_bits(img, game_rect, "title", (128, 24))
        if self._title_bits is not None and _bit_diff(bits, self._title_bits) < 0.01:
            return  # 同じ絵は読み直さない
        self._title_bits = bits

        lines = self.ocr_backend.recognize(crop_region(img, game_rect, "title")).splitlines()
        matches: set = set()
        for text in [*lines, "".join(lines)]:
            # 帯の左端のアイコンを英数字 1 文字と読むことがある
            trimmed = re.sub(r"^\s*[0-9A-Za-z|!]\s*(?=[^\x00-\x7f])", "", text)
            for candidate in (text, trimmed):
                matches |= self._titles.get(normalize_commu_text(candidate), set())
        if len(matches) != 1:
            return
        parent_id, ep, title = matches.pop()
        self.store.reassign_parent(self.parent_id, parent_id, ep=ep, ep_title=title)
        self.parent_id, self.ep, self.ep_title = parent_id, ep, title
        log.info("タイトル「%s」から確定しました: %s %s", title, parent_id, ep)

    def process_frame(self, img: Image.Image) -> dict:
        img = img.convert("RGB")
        game_rect = find_game_rect(img)
        if self.check_commu and not is_commu_screen(img, game_rect):
            return self.mark_away()

        self.away_count = 0
        self.commu_frames += 1
        if not self.session_id:
            self._start_session()

        if (self._infer and self.parent_id.startswith(PENDING_PREFIX)
                and self.commu_frames <= _TITLE_FRAMES):
            self._infer_episode(img, game_rect)

        text_bits, dark = text_fingerprint(img, game_rect)
        scene = scene_fingerprint(img, game_rect)
        previous, self._prev_text = self._prev_text, text_bits
        previous_scene, self._prev_scene = self._prev_scene, scene
        # 台詞枠に加えて、背景や立ち絵のフェード・移動も終わるまで待つ
        if (previous is None
                or _bit_diff(text_bits, previous) > self.still_threshold
                or float(np.abs(scene - previous_scene).mean()) > self.scene_still_threshold):
            return self._result("moving", True)

        first = self._saved_text is None
        scene_changed = (not first and
                         float(np.abs(scene - self._saved_scene).mean())
                         >= self.scene_change_threshold)
        if not (first or scene_changed
                or _bit_diff(text_bits, self._saved_text) >= self.text_change_threshold):
            return self._result("unchanged", True)
        if dark < self.min_dark_pixels and not scene_changed:
            return self._result("blank", True)

        frame_id = self._save(img)
        self._saved_text, self._saved_scene = text_bits, scene
        return self._result("saved", True, frame_id)

    def _save(self, img: Image.Image) -> int:
        features = self.extractor.extract_all(img)
        speaker = text = ""
        if self.use_ocr:
            read = extract_text_and_speaker(features["regions"], self.ocr_backend)
            speaker, text = read["speaker"], read["text"]
        return self.store.add_frame(
            self.parent_id,
            ep=self.ep,
            ep_title=self.ep_title,
            seq=None,  # ストアが採番する
            speaker=speaker,
            text=text,
            bg_vec=features["bg"],
            chara_vec=features["chara"],
            scene_vec=features["scene"],
            thumb_webp=make_thumbnail_webp(img),
        )


# ---------------------------------------------------------------- スレッド制御


class WatcherController:
    """ウォッチャーを裏のスレッドで動かす。どのスレッドから呼んでもよい。

    DB はサーバーとは別の接続を開く。on_saved は保存のたびに、process_frame の
    戻り値を引数にしてウォッチャーのスレッドから呼ぶ。
    """

    def __init__(self, db_path=DEFAULT_DB, on_saved: Callable[[dict], None] | None = None):
        self.db_path = db_path
        self.on_saved = on_saved
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = self._initial_state()

    @staticmethod
    def _initial_state() -> dict:
        return {
            "window_found": False, "in_commu": False, "reason": "", "session_id": "",
            "parent_id": "", "ep": "", "ep_title": "", "frames": 0, "saved_count": 0,
            "last_frame_id": None, "error": "", "started_at": "",
        }

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(
        self,
        interval: float = 0.4,
        window_keyword: str = DEFAULT_WINDOW,
        fullscreen: bool = False,
        ocr_prefer: str = "auto",
        **watcher_options,
    ) -> bool:
        """開始する。すでに動いていれば何もせず False。

        watcher_options は CommuWatcher の引数（preset_parent_id など）。
        """
        if not interval > 0:
            raise ValueError("interval は 0 より大きくしてください")
        with self._lock:
            if self.running:
                return False
            if watcher_options.get("use_ocr", True):
                watcher_options.setdefault("ocr_backend", get_ocr_backend(ocr_prefer))
            store = MatcherStore(self.db_path, check_same_thread=False)  # 以後はスレッドだけが使う
            try:
                watcher = CommuWatcher(store, **watcher_options)
                self._stop = threading.Event()
                self._state = self._initial_state()
                self._state["started_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                self._thread = threading.Thread(
                    target=self._run, name="commu-watcher", daemon=True,
                    args=(watcher, self._stop, interval, window_keyword, fullscreen),
                )
                self._thread.start()
            except BaseException:
                store.close()
                raise
            return True

    def stop(self, timeout: float = 10.0) -> bool:
        """止まれば True。OCR が長引くと timeout で False（処理後に止まる）。"""
        with self._lock:
            thread = self._thread
            self._stop.set()
        # status の更新が待たされないよう、join は lock の外で
        if thread is None or thread is threading.current_thread():
            return thread is None
        thread.join(timeout)
        return not thread.is_alive()

    def status(self) -> dict:
        with self._lock:
            return {"running": self.running, **self._state}

    def _run(self, watcher, stop, interval, window_keyword, fullscreen) -> None:
        try:
            while not stop.is_set():
                started = time.monotonic()
                self._step(watcher, stop, window_keyword, fullscreen)
                stop.wait(max(0.0, interval - (time.monotonic() - started)))
        finally:
            watcher.store.close()

    def _step(self, watcher, stop, window_keyword, fullscreen) -> None:
        try:
            image, found = grab_screen(window_keyword, fullscreen)
            if stop.is_set():
                return
            result = watcher.process_frame(image) if found else watcher.mark_away()
        except Exception as e:  # 画面ロック中の取得失敗などで止まらないように
            message = f"{type(e).__name__}: {e}"
            with self._lock:
                if message != self._state["error"]:
                    log.warning("フレームの処理に失敗しました: %s", message)
                self._state["error"] = message
            return

        with self._lock:
            s = self._state
            s.update(
                window_found=found, in_commu=result["in_commu"], reason=result["reason"],
                session_id=result["session_id"], parent_id=watcher.parent_id, ep=watcher.ep,
                ep_title=watcher.ep_title, error="",
            )
            s["frames"] += found
            if result["saved"]:
                s["saved_count"] += 1
                s["last_frame_id"] = result["frame_id"]
        if result["saved"] and self.on_saved:
            try:
                self.on_saved(result)
            except Exception:
                log.exception("on_saved に失敗しました")


# ---------------------------------------------------------------- CLI


def main(argv=None) -> int:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser(prog="python -m matcher.watch", description="コミュ画面の自動保存")
    ap.add_argument("--window", default=DEFAULT_WINDOW, help="ウィンドウ名の一部（カンマ区切り可）")
    ap.add_argument("--fullscreen", action="store_true", help="画面全体を撮る")
    ap.add_argument("--parent-id", default="", help="保存先の親 ID（省略すると未分類）")
    ap.add_argument("--ep", default="", help="例: ep01（--parent-id と一緒に使う）")
    ap.add_argument("--interval", type=float, default=0.4, help="撮る間隔（秒）")
    ap.add_argument("--ocr", choices=("auto", "winocr", "windows", "rapidocr", "tesseract", "null"),
                    default="auto")
    ap.add_argument("--no-check-commu", dest="check_commu", action="store_false",
                    help="コミュ画面の判定をしない")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    a = ap.parse_args(argv)

    if not a.fullscreen and sys.platform != "win32":
        ap.error("ウィンドウの検出は Windows 専用です（--fullscreen を使ってください）")
    if not a.interval > 0:
        ap.error("--interval は 0 より大きくしてください")
    if a.ep and not a.parent_id:
        ap.error("--ep には --parent-id が必要です")
    catalog = CatalogLookup()
    if a.parent_id and not catalog.has(a.parent_id):
        ap.error(f"カタログにない ID です: {a.parent_id}")

    saved: list[int] = []
    sessions: set[str] = set()

    def on_saved(result: dict) -> None:
        saved.append(result["frame_id"])
        sessions.add(result["session_id"])
        s = controller.status()
        where = f"{s['parent_id']} {s['ep']}".strip()
        print(f"保存 #{result['frame_id']}  {where}", flush=True)

    controller = WatcherController(a.db, on_saved=on_saved)
    controller.start(
        interval=a.interval, window_keyword=a.window, fullscreen=a.fullscreen,
        ocr_prefer=a.ocr, catalog=catalog, preset_parent_id=a.parent_id, preset_ep=a.ep,
        check_commu=a.check_commu,
    )
    print("監視を始めました（Ctrl+C で終了）", flush=True)

    shown = None
    try:
        while controller.running:
            s = controller.status()
            if s["frames"] or s["reason"] or s["error"]:
                state = ("エラー" if s["error"] else
                         "ウィンドウが見つかりません" if not s["window_found"] else
                         "コミュを記録中" if s["in_commu"] else "コミュの画面を待っています")
                if state != shown:
                    shown = state
                    print(state, flush=True)
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        controller.stop()

    with MatcherStore(a.db) as store:
        stats = store.stats()
    print(f"\n保存 {len(saved)} 件 / セッション {len(sessions)} 件"
          f"（未分類の合計: {stats['pending_sessions']} セッション {stats['pending_frames']} フレーム）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
