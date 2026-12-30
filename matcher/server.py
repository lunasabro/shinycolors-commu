"""ローカル専用の Web UI と API サーバー。

使い方:
  python -m matcher.server [--host 127.0.0.1] [--port 8765] [--db work/matcher.db]
                           [--ocr auto|winocr|rapidocr|tesseract|null]

POST は Content-Type: application/json だけを受け付ける（他サイトのページから
ブラウザ経由で DB を書き換えられないようにするため）。
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import logging
import math
import re
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageOps

from .features import VisualFeatureExtractor
from .layout import REGIONS, make_thumbnail_webp
from .ocr import extract_text_and_speaker, get_ocr_backend
from .search import CatalogLookup, MatcherEngine
from .store import DEFAULT_DB, PENDING_PREFIX, MatcherStore
from .watch import DEFAULT_WINDOW, WatcherController

log = logging.getLogger(__name__)

UI_PATH = Path(__file__).with_name("ui.html")
MAX_BODY = 20 * 1024 * 1024
_MAX_DRAIN = 4 * MAX_BODY  # 上限超過の本文は、この量までは読み捨ててから 413 を返す
_MAX_PIXELS = 40_000_000
_MIN_SIDE = 16
_MIN_INTERVAL, _MAX_INTERVAL = 0.1, 60.0
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
)


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- 入力の検査


def _string(body: dict, key: str, limit: int = 5000) -> str:
    value = body.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ApiError(f"{key} は文字列にしてください")
    if len(value) > limit:
        raise ApiError(f"{key} が長すぎます（{limit} 文字まで）")
    try:
        value.encode("utf-8")  # 対になっていないサロゲートは保存も返送もできない
    except UnicodeError:
        raise ApiError(f"{key} に不正な文字があります") from None
    return value.strip()


def _bool(body: dict, key: str, default: bool) -> bool:
    value = body.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ApiError(f"{key} は true か false にしてください")
    return value


def _top_k(body: dict) -> int:
    value = body.get("top_k")
    if value is None:
        return 10
    if type(value) is not int or not 1 <= value <= 100:
        raise ApiError("top_k は 1〜100 の整数にしてください")
    return value


def _weights(body: dict) -> dict | None:
    value = body.get("weights")
    if value is None:
        return None
    if not isinstance(value, dict) or not all(
        type(w) in (int, float) and 0 <= w <= 1e6 and math.isfinite(w) for w in value.values()
    ):
        raise ApiError("weights は 0 以上の数値を持つオブジェクトにしてください")
    return value


def _image(body: dict) -> Image.Image | None:
    """image_base64（data URL でもよい）を RGB 画像にする。指定がなければ None。"""
    raw = body.get("image_base64")
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ApiError("image_base64 は文字列にしてください")
    if raw.startswith("data:"):
        header, comma, raw = raw.partition(",")
        if not comma or not header.startswith("data:image/") or not header.endswith(";base64"):
            raise ApiError("data URL は data:image/...;base64,... の形にしてください")
    try:
        data = base64.b64decode("".join(raw.split()), validate=True)
    except ValueError:
        raise ApiError("image_base64 が不正な base64 です") from None
    try:
        with Image.open(io.BytesIO(data)) as opened:
            width, height = opened.size
            if width * height > _MAX_PIXELS:
                raise ApiError("画像が大きすぎます")
            if min(width, height) < _MIN_SIDE:
                raise ApiError("画像が小さすぎます")
            return ImageOps.exif_transpose(opened).convert("RGB")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ApiError("画像を読めません") from None


def _interval(body: dict) -> float:
    value = body.get("interval")
    if value is None:
        return 0.4
    # 範囲の比較は NaN や巨大な整数もここで弾ける
    if type(value) not in (int, float) or not _MIN_INTERVAL <= value <= _MAX_INTERVAL:
        raise ApiError(f"interval は {_MIN_INTERVAL}〜{_MAX_INTERVAL:g} の数値にしてください")
    return float(value)


def _frame_id(body: dict) -> int:
    value = body.get("frame_id")
    if type(value) is not int or not 1 <= value < 10**18:
        raise ApiError("frame_id は正の整数にしてください")
    return value


def _query_int(query: dict, key: str, default: int) -> int:
    try:
        return int(query.get(key, [str(default)])[0])
    except ValueError:
        raise ApiError(f"{key} は整数にしてください") from None


def _pending_id(body: dict, key: str) -> str:
    value = _string(body, key, 500)
    if not value.startswith(PENDING_PREFIX) or value == PENDING_PREFIX:
        raise ApiError(f"{key} は未分類セッション（{PENDING_PREFIX}…）の ID にしてください")
    return value


# ---------------------------------------------------------------- アプリ本体


class MatcherApp:
    """エンジンと DB を持つ。DB とエンジンに触る処理はすべて lock の中で行う。"""

    def __init__(self, db_path=DEFAULT_DB, ocr_prefer: str = "auto"):
        backend = get_ocr_backend(ocr_prefer)
        self.catalog = CatalogLookup()
        self.extractor = VisualFeatureExtractor()
        self.store = MatcherStore(db_path, check_same_thread=False)
        self.engine = MatcherEngine(
            self.store, catalog=self.catalog, extractor=self.extractor, ocr_backend=backend
        )
        self.lock = threading.RLock()
        self._data_version = self._read_data_version()
        self.ocr_prefer = ocr_prefer
        self.watcher = WatcherController(db_path, on_saved=self._on_saved)

    def close(self) -> None:
        # ウォッチャーのスレッドは on_saved で lock を取るので、止めるのは lock の外で
        self.watcher.stop()
        with self.lock:
            self.store.close()

    def _read_data_version(self) -> int:
        """他の接続（ingest の CLI など）が書き込むと値が変わる。"""
        return self.store.conn.execute("PRAGMA data_version").fetchone()[0]

    def stats(self) -> dict:
        with self.lock:
            return {
                "stats": self.store.stats(),
                "ocr_backend": self.engine.ocr_backend.name,
                "catalog_count": len(self.catalog),
                "regions": REGIONS,  # UI の検出領域オーバーレイ用
            }

    def find_catalog(self, query: str, limit: int) -> dict:
        return {"items": self.catalog.find(query, limit)}

    def thumbnail(self, frame_id: int) -> bytes | None:
        with self.lock:
            return self.store.get_thumbnail(frame_id)

    def search(self, body: dict) -> dict:
        text, speaker = _string(body, "text"), _string(body, "speaker", 100)
        top_k, weights = _top_k(body), _weights(body)
        use_ocr = _bool(body, "use_ocr", True)
        image = _image(body)
        if image is None and not (text or speaker):
            raise ApiError("画像・台詞・話者名のいずれかを指定してください")
        with self.lock:
            version = self._read_data_version()
            if version != self._data_version:
                self._data_version = version
                self.engine.invalidate_cache()
            try:
                return self.engine.search(
                    image=image, text=text, speaker=speaker, top_k=top_k,
                    weights=weights, use_ocr=use_ocr,
                )
            except ValueError as e:  # 未知の重み名など
                raise ApiError(str(e)) from None

    def ingest(self, body: dict) -> dict:
        parent_id = _string(body, "parent_id", 500)
        ep, ep_title = _string(body, "ep", 50), _string(body, "ep_title", 200)
        speaker, text = _string(body, "speaker", 100), _string(body, "text")
        use_ocr = _bool(body, "use_ocr", True)
        if not parent_id:
            raise ApiError("parent_id は必須です")
        if not self.catalog.has(parent_id):
            raise ApiError(f"カタログにない ID です: {parent_id}")
        image = _image(body)
        if image is None and not text:
            raise ApiError("画像か台詞テキストが必要です")

        record = {
            "parent_id": parent_id,
            "ep": ep,
            "ep_title": ep_title or self.catalog.episode(parent_id, ep)["title"],
        }
        with self.lock:
            if image is not None:
                features = self.extractor.extract_all(image)
                if use_ocr and not (text and speaker):
                    read = extract_text_and_speaker(features["regions"], self.engine.ocr_backend)
                    text = text or read["text"]
                    speaker = speaker or read["speaker"]
                record.update(
                    bg_vec=features["bg"],
                    chara_vec=features["chara"],
                    scene_vec=features["scene"],
                    thumb_webp=make_thumbnail_webp(image),
                )
            record.update(speaker=speaker, text=text, seq=None)  # seq はストアが採番する
            frame_id = self.store.add_frame(**record)
            self.engine.invalidate_cache()
            stats = self.store.stats()
        return {
            "frame_id": frame_id,
            "parent_id": parent_id,
            "ep": ep,
            "ep_title": record["ep_title"],
            "speaker": speaker,
            "text": text,
            "stats": stats,
        }

    # ---- 登録済みフレーム

    def _with_catalog(self, frame: dict) -> dict:
        """カード情報と話の表示名を足す。保存された話タイトルがなければカタログのもの。"""
        episode = self.catalog.episode(frame["parent_id"], frame["ep"])
        return {
            **frame,
            "ep_title": frame["ep_title"] or episode["title"],
            "ep_label": episode["label"],
            "card": self.catalog.card(frame["parent_id"]),
        }

    def frames(self, parent_id: str, q: str, limit: int, offset: int) -> dict:
        with self.lock:
            found = self.store.search_frames(parent_id, q, limit, offset)
        return {"total": found["total"], "items": [self._with_catalog(f) for f in found["items"]]}

    def frame_update(self, body: dict) -> dict:
        frame_id = _frame_id(body)
        limits = {"parent_id": 500, "ep": 50, "ep_title": 200, "speaker": 100, "text": 5000}
        # 省略（null）した項目は変えない。空文字はその項目を消す
        changes = {k: _string(body, k, n) for k, n in limits.items() if body.get(k) is not None}
        if not changes:
            raise ApiError("変更する項目を指定してください")
        if "parent_id" in changes and not self.catalog.has(changes["parent_id"]):
            raise ApiError(f"カタログにない ID です: {changes['parent_id']}")
        with self.lock:
            current = self.store.get_frame(frame_id)
            if current is None:
                raise ApiError("フレームがありません", 404)
            parent_id = changes.get("parent_id", current["parent_id"])
            ep = changes.get("ep", current["ep"])
            # カードや話を移したのに、前の話のタイトルが残らないようにする
            if (parent_id, ep) != (current["parent_id"], current["ep"]):
                changes.setdefault("ep_title", self.catalog.episode(parent_id, ep)["title"])
            if not self.store.update_frame(frame_id, **changes):
                raise ApiError("フレームがありません", 404)
            self.engine.invalidate_cache()
            row = self.store.get_frame(frame_id)
            stats = self.store.stats()
        keys = ("id", "parent_id", "ep", "ep_title", "seq", "speaker", "text", "created_at")
        frame = {k: row[k] for k in keys}
        frame["has_visual"] = any(row[k] is not None for k in ("bg_vec", "chara_vec", "scene_vec"))
        return {"updated": True, "frame": self._with_catalog(frame), "stats": stats}

    def frame_delete(self, body: dict) -> dict:
        frame_id = _frame_id(body)
        with self.lock:
            if not self.store.delete_frame(frame_id):
                raise ApiError("フレームがありません", 404)
            self.engine.invalidate_cache()
            return {"deleted": True, "stats": self.store.stats()}

    # ---- 自動収集

    def _on_saved(self, result: dict) -> None:
        with self.lock:
            self.engine.invalidate_cache()

    def watch_status(self) -> dict:
        return self.watcher.status()

    def watch_start(self, body: dict) -> dict:
        parent_id = _string(body, "parent_id", 500)
        ep, ep_title = _string(body, "ep", 50), _string(body, "ep_title", 200)
        if parent_id and not self.catalog.has(parent_id):
            raise ApiError(f"カタログにない ID です: {parent_id}")
        if (ep or ep_title) and not parent_id:
            raise ApiError("ep を指定するには parent_id が必要です")
        started = self.watcher.start(
            interval=_interval(body),
            window_keyword=_string(body, "window_keyword", 200) or DEFAULT_WINDOW,
            fullscreen=_bool(body, "fullscreen", False),
            ocr_prefer=self.ocr_prefer,
            catalog=self.catalog,
            preset_parent_id=parent_id,
            preset_ep=ep,
            preset_ep_title=ep_title,
            check_commu=_bool(body, "check_commu", True),
            use_ocr=_bool(body, "use_ocr", True),
        )
        # すでに動いていた場合、指定した設定は反映されない（started が False）
        return {"started": started, **self.watcher.status()}

    def watch_stop(self, body: dict) -> dict:
        self.watcher.stop()
        return self.watcher.status()

    # ---- 未分類セッション

    def pending(self) -> list[dict]:
        with self.lock:
            return self.store.list_pending_sessions()

    def _check_not_recording(self, parent_id: str) -> None:
        """記録中のセッションを動かすと、続きのコマが未分類に取り残される。"""
        status = self.watcher.status()
        if status["running"] and status["parent_id"] == parent_id:
            raise ApiError("このセッションは記録中です。自動収集を停止してから操作してください", 409)

    def pending_assign(self, body: dict) -> dict:
        old = _pending_id(body, "old_parent_id")
        new = _string(body, "new_parent_id", 500)
        ep, ep_title = _string(body, "ep", 50), _string(body, "ep_title", 200)
        if not self.catalog.has(new):
            raise ApiError(f"カタログにない ID です: {new}")
        ep_title = ep_title or self.catalog.episode(new, ep)["title"]
        with self.lock:
            self._check_not_recording(old)
            updated = self.store.reassign_parent(old, new, ep=ep, ep_title=ep_title)
            self.engine.invalidate_cache()
            return {"updated": updated, "stats": self.store.stats()}

    def pending_delete(self, body: dict) -> dict:
        parent_id = _pending_id(body, "parent_id")
        with self.lock:
            self._check_not_recording(parent_id)
            deleted = self.store.delete_by_parent(parent_id)
            self.engine.invalidate_cache()
            return {"deleted": deleted, "stats": self.store.stats()}


# ---------------------------------------------------------------- HTTP


class _Handler(BaseHTTPRequestHandler):
    server: "MatcherServer"
    server_version = "matcher"
    timeout = 60  # 本文を送り切らないクライアントがスレッドを占有し続けないように

    def do_GET(self) -> None:
        self._dispatch(self._get)

    def do_POST(self) -> None:
        self._dispatch(self._post)

    def _dispatch(self, handle) -> None:
        try:
            try:
                handle()
            except ApiError as e:
                self._json({"error": str(e)}, e.status)
            except (ConnectionError, TimeoutError):
                raise
            except Exception:
                log.exception("リクエストの処理に失敗しました: %s %s", self.command, self.path)
                self._json({"error": "サーバー内部でエラーが発生しました"}, 500)
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def _check_host(self) -> None:
        """ループバックで待ち受けるときは、DNS リバインディングを Host で弾く。"""
        if self.server.bind_host not in _LOOPBACK:
            return
        try:
            name = urlsplit("//" + self.headers.get("Host", "")).hostname
        except ValueError:
            name = None
        if name not in _LOOPBACK:
            raise ApiError("この Host からのアクセスは許可していません", 403)

    def _get(self) -> None:
        self._check_host()
        url = urlsplit(self.path)
        app = self.server.app
        if url.path == "/":
            self._send(200, UI_PATH.read_bytes(), "text/html; charset=utf-8",
                       {"Content-Security-Policy": _CSP})
        elif url.path == "/api/stats":
            self._json(app.stats())
        elif url.path == "/api/watch/status":
            self._json(app.watch_status())
        elif url.path == "/api/pending":
            self._json(app.pending())
        elif url.path == "/api/catalog":
            query = parse_qs(url.query)
            try:
                limit = int(query.get("limit", ["30"])[0])
            except ValueError:
                raise ApiError("limit は整数にしてください") from None
            self._json(app.find_catalog(query.get("q", [""])[0][:200], max(1, min(limit, 100))))
        elif url.path == "/api/frames":
            query = parse_qs(url.query)
            limit = max(1, min(_query_int(query, "limit", 50), 200))
            offset = max(0, min(_query_int(query, "offset", 0), 10**18))
            self._json(app.frames(query.get("parent_id", [""])[0][:500],
                                  query.get("q", [""])[0].strip()[:200], limit, offset))
        elif match := re.fullmatch(r"/api/thumb/([0-9]{1,18})", url.path):
            thumb = app.thumbnail(int(match[1]))
            if not thumb:
                raise ApiError("サムネイルがありません", 404)
            self._send(200, thumb, "image/webp")
        else:
            raise ApiError("見つかりません", 404)

    def _post(self) -> None:
        # 応答の前に本文を読み切る（残したまま閉じると、相手に応答が届かないことがある）
        data = self._read_body()
        self._check_host()
        app = self.server.app
        routes = {
            "/api/search": app.search,
            "/api/ingest": app.ingest,
            "/api/frames/update": app.frame_update,
            "/api/frames/delete": app.frame_delete,
            "/api/watch/start": app.watch_start,
            "/api/watch/stop": app.watch_stop,
            "/api/pending/assign": app.pending_assign,
            "/api/pending/delete": app.pending_delete,
        }
        action = routes.get(urlsplit(self.path).path)
        if action is None:
            raise ApiError("見つかりません", 404)
        if self.headers.get_content_type() != "application/json":
            raise ApiError("Content-Type は application/json にしてください", 415)
        try:
            body = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ApiError("JSON が不正です") from None
        if not isinstance(body, dict):
            raise ApiError("JSON のオブジェクトを送ってください")
        self._json(action(body))

    def _read_body(self) -> bytes:
        header = self.headers.get("Content-Length")
        if header is None:
            raise ApiError("Content-Length が必要です", 411)
        if not re.fullmatch(r"[0-9]{1,18}", header.strip()):
            raise ApiError("Content-Length が不正です")
        length = int(header)
        if length > MAX_BODY:
            remaining = min(length, _MAX_DRAIN)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            raise ApiError(f"リクエストが大きすぎます（{MAX_BODY // 1024 // 1024}MB まで）", 413)
        data = self.rfile.read(length)
        if len(data) != length:
            raise ApiError("本文が途中で切れています")
        return data

    def _json(self, payload: dict | list, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._send(status, data, "application/json; charset=utf-8")

    def _send(self, status: int, data: bytes, content_type: str, headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


class MatcherServer(ThreadingHTTPServer):
    # Windows の SO_REUSEADDR は、使用中のポートにも重ねて bind できてしまう
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, address: tuple[str, int], app: MatcherApp):
        self.app = app
        self.bind_host = address[0]
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, _Handler)

    def server_close(self) -> None:
        super().server_close()
        self.app.close()


def create_server(
    host: str = "127.0.0.1", port: int = 0, db_path=DEFAULT_DB, ocr_prefer: str = "auto"
) -> MatcherServer:
    """サーバーを作る（serve_forever は呼び出し側で）。port=0 なら空きポート。

    実際のポートは server.server_address[1]。終了は shutdown() と server_close()。
    """
    app = MatcherApp(db_path, ocr_prefer)
    try:
        return MatcherServer((host, port), app)
    except BaseException:
        app.close()
        raise


def main(argv=None) -> int:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m matcher.server", description="照合のローカル Web UI")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--ocr", choices=("auto", "winocr", "windows", "rapidocr", "tesseract", "null"),
                    default="auto")
    a = ap.parse_args(argv)

    try:
        server = create_server(a.host, a.port, a.db, a.ocr)
    except OSError as e:
        print(f"起動できません: {e}", file=sys.stderr)
        return 1
    if a.host not in _LOOPBACK:
        print("警告: 認証なしで他の端末からアクセスできる状態です", file=sys.stderr)
    shown = f"[{a.host}]" if ":" in a.host else a.host
    print(f"http://{shown}:{server.server_address[1]}/  (OCR: {server.app.engine.ocr_backend.name}, "
          "Ctrl+C で終了)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
