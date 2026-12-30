"""差し替え可能な OCR と、話者名の正規化。

OCR エンジンがなくても動く（その場合の認識結果は空文字）。
"""

from __future__ import annotations

import atexit
import base64
import json
import logging
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unicodedata
from abc import ABC, abstractmethod
from pathlib import Path

import numpy as np
from PIL import Image

from pipeline.models import ROOT, load_master, similar

log = logging.getLogger(__name__)

OCR_DIR = ROOT / "scripts" / "ocr"

_MIN_HEIGHT = 96  # これより低い画像（話者名プレートなど）は拡大してから読む
_SPEAKER_THRESHOLD = 0.65
_EXTRA_SPEAKERS = ("プロデューサー", "七草はづき", "天井努")
# 台詞枠の話者名は下の名前だけのことがある。master.yaml に姓名の区切りがないので持っておく
_GIVEN_NAMES = {
    "櫻木真乃": "真乃", "風野灯織": "灯織", "八宮めぐる": "めぐる",
    "月岡恋鐘": "恋鐘", "田中摩美々": "摩美々", "白瀬咲耶": "咲耶",
    "三峰結華": "結華", "幽谷霧子": "霧子",
    "小宮果穂": "果穂", "園田智代子": "智代子", "西城樹里": "樹里",
    "杜野凛世": "凛世", "有栖川夏葉": "夏葉",
    "大崎甘奈": "甘奈", "大崎甜花": "甜花", "桑山千雪": "千雪",
    "芹沢あさひ": "あさひ", "黛冬優子": "冬優子", "和泉愛依": "愛依",
    "浅倉透": "透", "樋口円香": "円香", "福丸小糸": "小糸", "市川雛菜": "雛菜",
    "七草にちか": "にちか", "緋田美琴": "美琴",
    "斑鳩ルカ": "ルカ", "鈴木羽那": "羽那", "郁田はるき": "はるき",
    "七草はづき": "はづき",
}
# 日本語の文字に挟まれた空白（Tesseract は 1 文字ごとに空白を入れることがある）
_CJK_GAP = re.compile(r"(?<=[^\x00-\x7f])[ \t]+(?=[^\x00-\x7f])")


def _clean_lines(text: str) -> str:
    """行ごとに前後と日本語間の空白を除き、空行を捨てる。"""
    lines = (_CJK_GAP.sub("", line.strip()) for line in (text or "").splitlines())
    return "\n".join(line for line in lines if line)


def _prepare(img: Image.Image) -> Image.Image:
    rgb = img.convert("RGB")
    if 0 < rgb.height < _MIN_HEIGHT:
        scale = _MIN_HEIGHT / rgb.height
        rgb = rgb.resize((round(rgb.width * scale), _MIN_HEIGHT), Image.Resampling.LANCZOS)
    return rgb


# ---------------------------------------------------------------- バックエンド


class OcrBackend(ABC):
    name: str = "base"

    @classmethod
    def available(cls) -> bool:
        return True

    @abstractmethod
    def recognize(self, img: Image.Image) -> str:
        """画像内の文字を改行区切りで返す。読めなければ空文字（例外は出さない）。"""


class NullOcrBackend(OcrBackend):
    name = "null"

    def recognize(self, img: Image.Image) -> str:
        return ""


class RapidOcrBackend(OcrBackend):
    """rapidocr_onnxruntime を使う。

    options は RapidOCR() にそのまま渡す。同梱の認識モデルは中国語・英語向けなので、
    日本語モデルを使うときは rec_model_path などを指定する。
    """

    name = "rapidocr"
    _engines: dict = {}  # options ごとの RapidOCR（モデル読み込みは重いので使い回す）

    def __init__(self, **options):
        self.options = options

    @classmethod
    def available(cls) -> bool:
        try:
            import rapidocr_onnxruntime  # noqa: F401
        except Exception:  # 未導入のほか、DLL の読み込み失敗もありうる
            return False
        return True

    def _engine(self):
        key = tuple(sorted((k, str(v)) for k, v in self.options.items()))
        if key not in self._engines:
            from rapidocr_onnxruntime import RapidOCR

            self._engines[key] = RapidOCR(**self.options)
        return self._engines[key]

    def recognize(self, img: Image.Image) -> str:
        try:
            bgr = np.ascontiguousarray(np.asarray(_prepare(img))[:, :, ::-1])
            result, _ = self._engine()(bgr)
        except Exception as e:
            log.warning("RapidOCR に失敗しました: %s", e)
            return ""
        return _clean_lines("\n".join(str(item[1]) for item in result or []))


class NodeTesseractBackend(OcrBackend):
    """scripts/ocr/ocr.js（tesseract.js）を呼び出す。"""

    name = "tesseract-node"

    def __init__(self, timeout: float = 120.0):
        self.timeout = timeout

    @classmethod
    def available(cls) -> bool:
        return (
            (OCR_DIR / "ocr.js").is_file()
            and (OCR_DIR / "node_modules").is_dir()
            and shutil.which("node") is not None
        )

    def recognize(self, img: Image.Image) -> str:
        try:
            with tempfile.TemporaryDirectory(prefix="matcher-ocr-") as tmp:
                png = Path(tmp) / "input.png"
                _prepare(img).save(png)
                proc = subprocess.run(
                    [shutil.which("node") or "node", str(OCR_DIR / "ocr.js"), str(png)],
                    capture_output=True, encoding="utf-8", errors="replace",
                    timeout=self.timeout, check=True,
                )
        except subprocess.CalledProcessError as e:
            log.warning("Tesseract OCR に失敗しました: %s", (e.stderr or "").strip()[-500:])
            return ""
        except Exception as e:
            log.warning("Tesseract OCR に失敗しました: %s", e)
            return ""
        return _clean_lines(proc.stdout)


# 常駐ワーカ。標準入力の 1 行（PNG の絶対パス）ごとに、JSON を 1 行返す。
# 最初の 1 行は準備の結果。WinRT を使うので Windows PowerShell（powershell.exe）専用
_WINOCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$utf8 = New-Object System.Text.UTF8Encoding($false)
$stdin = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8)
$stdout = New-Object System.IO.StreamWriter([Console]::OpenStandardOutput(), $utf8)
$stdout.AutoFlush = $true

function Send($text, $message) {
    $stdout.WriteLine((ConvertTo-Json -Compress @{ text = [string]$text; error = [string]$message }))
}

try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
    $null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics, ContentType = WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime]
    $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    } | Select-Object -First 1

    function Await($operation, [type]$type) {
        if ($null -eq $operation) { throw "WinRT async operation was null for $type" }
        $task = $asTask.MakeGenericMethod($type).Invoke($null, @($operation))
        $task.GetAwaiter().GetResult()
    }

    $language = New-Object Windows.Globalization.Language 'ja'
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
    if ($null -eq $engine) { throw 'Japanese OCR recognizer is not installed' }
} catch {
    Send '' $_.Exception.Message
    exit 1
}
Send '' ''

while ($null -ne ($path = $stdin.ReadLine())) {
    $fs = $null
    $stream = $null
    $bitmap = $null
    $outText = ''
    $outErr = ''
    try {
        $fs = [System.IO.File]::OpenRead($path)
        $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($fs)
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $outText = (($result.Lines | ForEach-Object { $_.Text }) -join "`n")
    } catch {
        $outErr = $_.Exception.Message
    } finally {
        if ($bitmap) { $bitmap.Dispose() }
        if ($stream) { $stream.Dispose() }
        if ($fs) { $fs.Dispose() }
    }
    Send $outText $outErr
}
"""
_WINOCR_MAX_SIDE = 2600  # OcrEngine.MaxImageDimension の下限


class _WinOcrWorker:
    """常駐 PowerShell 1 プロセス。排他は呼び出し側で行う。"""

    def __init__(self, timeout: float):
        """起動して準備を待つ。使えなければ RuntimeError か OSError。"""
        encoded = base64.b64encode(_WINOCR_SCRIPT.encode("utf-16-le")).decode("ascii")
        self.proc = subprocess.Popen(
            [shutil.which("powershell") or "powershell", "-NoProfile", "-NonInteractive",
             "-EncodedCommand", encoded],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        # パイプの読み取りには時間制限を付けられないので、別スレッドで読む
        self._replies: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, name="winocr-reader", daemon=True).start()
        try:
            ready = self._reply(timeout)
            if ready["error"]:
                raise RuntimeError(ready["error"])
        except BaseException:
            self.close()
            raise

    def _read(self) -> None:
        try:
            for line in self.proc.stdout:
                self._replies.put(line)
        except (OSError, ValueError):
            pass
        self._replies.put(None)  # 終了した

    def _reply(self, timeout: float) -> dict:
        try:
            line = self._replies.get(timeout=timeout)
        except queue.Empty:
            raise RuntimeError("OCR ワーカが応答しません") from None
        if line is None:
            raise RuntimeError("OCR ワーカが終了しました")
        return json.loads(line)

    def request(self, path: str, timeout: float) -> dict:
        self.proc.stdin.write(path + "\n")
        self.proc.stdin.flush()
        return self._reply(timeout)

    def close(self) -> None:
        try:
            self.proc.stdin.close()  # ワーカは入力の終わりでループを抜ける
            self.proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()


class WindowsOcrBackend(OcrBackend):
    """Windows 10/11 標準の OCR（Windows.Media.Ocr の日本語認識器）。追加パッケージは不要。

    ワーカは全インスタンスで 1 つを共有する。どのスレッドから呼んでもよい。
    """

    name = "winocr"
    _lock = threading.Lock()
    _worker: _WinOcrWorker | None = None
    _available: bool | None = None

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    @classmethod
    def is_available(cls) -> bool:
        """ja の認識器が使えるか。結果は覚えておき、起動したワーカはそのまま使う。"""
        with cls._lock:
            if cls._available is None:
                cls._available = False
                if sys.platform == "win32" and shutil.which("powershell"):
                    try:
                        cls._worker = _WinOcrWorker(timeout=30.0)
                        cls._available = True
                    except Exception as e:
                        log.info("Windows OCR は使えません: %s", e)
            return cls._available

    @classmethod
    def available(cls) -> bool:
        return cls.is_available()

    @classmethod
    def shutdown(cls) -> None:
        with cls._lock:
            cls._discard()

    @classmethod
    def _discard(cls) -> None:
        worker, cls._worker = cls._worker, None
        if worker:
            worker.close()

    def _request(self, path: str) -> dict:
        """ワーカが落ちていた、固まった場合は、作り直して 1 回だけやり直す。"""
        cls = type(self)
        with cls._lock:
            for retry in (False, True):
                try:
                    if cls._worker is None:
                        cls._worker = _WinOcrWorker(self.timeout)
                    return cls._worker.request(path, self.timeout)
                except Exception:
                    cls._discard()
                    if retry:
                        raise

    def recognize(self, img: Image.Image) -> str:
        try:
            with tempfile.TemporaryDirectory(prefix="matcher-ocr-") as tmp:
                png = Path(tmp).resolve() / "input.png"
                prepared = _prepare(img)
                prepared.thumbnail((_WINOCR_MAX_SIDE, _WINOCR_MAX_SIDE), Image.Resampling.LANCZOS)
                prepared.save(png, compress_level=1)
                reply = self._request(str(png))
        except Exception as e:
            log.warning("Windows OCR に失敗しました: %s", e)
            return ""
        if reply["error"]:
            log.warning("Windows OCR に失敗しました: %s", reply["error"])
            return ""
        return _clean_lines(reply["text"])


atexit.register(WindowsOcrBackend.shutdown)


_BACKENDS = {
    "winocr": WindowsOcrBackend,
    "windows": WindowsOcrBackend,
    "rapidocr": RapidOcrBackend,
    "tesseract": NodeTesseractBackend,
    "tesseract-node": NodeTesseractBackend,
    "null": NullOcrBackend,
}


def get_ocr_backend(prefer: str = "auto") -> OcrBackend:
    """prefer: auto / winocr (windows) / rapidocr / tesseract / null。使えなければ Null。"""
    if prefer == "auto":
        candidates = (WindowsOcrBackend, RapidOcrBackend, NodeTesseractBackend)
    elif prefer in _BACKENDS:
        candidates = (_BACKENDS[prefer],)
    else:
        raise ValueError(f"未知の OCR バックエンドです: {prefer!r}")
    for cls in candidates:
        if cls.available():
            return cls()
    if prefer != "auto":
        log.warning("OCR バックエンド %s は使えないため、OCR なしで動作します", prefer)
    return NullOcrBackend()


# ---------------------------------------------------------------- 話者名


def _clean_speaker(raw: str) -> str:
    """文字と数字、伏せ名の「?」、連名の「・&」だけを残す。"""
    s = unicodedata.normalize("NFKC", raw or "")
    s = "".join(c for c in s if c in "?・&" or unicodedata.category(c)[0] in "LMN")
    return s.strip("・&")


def _speaker_aliases(master: dict) -> dict[str, str]:
    """表記（姓名・下の名前）→ 正規化話者名。"""
    names = [n for members in (master.get("units") or {}).values() for n in members]
    names += list(master.get("idol_colors") or {})
    names += _EXTRA_SPEAKERS
    aliases = {}
    for name in dict.fromkeys(names):
        aliases[name] = name
        if name in _GIVEN_NAMES:
            aliases[_GIVEN_NAMES[name]] = name
    return aliases


def resolve_speaker(raw_text: str, master: dict | None = None) -> str:
    """OCR で読んだ話者名を正規化する。

    完全一致、部分一致、類似度の順に照合する。候補が 1 人に絞れないときや
    一致しないときは、記号を除いた元の文字列を返す。
    """
    cleaned = _clean_speaker(raw_text)
    if not cleaned:
        return ""
    aliases = _speaker_aliases(master or load_master())
    if cleaned in aliases:
        return aliases[cleaned]
    if "・" in cleaned or "&" in cleaned:  # 連名は 1 人に丸めない
        return cleaned

    # 部分一致。1 文字や、長い文字列のごく一部が当たっただけのものは除く
    partial = {
        name
        for alias, name in aliases.items()
        for short, long in [sorted((alias, cleaned), key=len)]
        if len(short) >= 2 and short in long and len(short) * 2 >= len(long)
    }
    if partial:
        return partial.pop() if len(partial) == 1 else cleaned

    scored = [(similar(cleaned, alias), name) for alias, name in aliases.items()]
    best = max(score for score, _ in scored)
    if best >= _SPEAKER_THRESHOLD:
        top = {name for score, name in scored if score == best}
        if len(top) == 1:
            return top.pop()
    return cleaned


def extract_text_and_speaker(
    regions: dict, backend: OcrBackend | None = None, master: dict | None = None
) -> dict:
    """regions（layout.extract_regions の戻り値）の話者名と本文を読む。"""
    backend = backend or get_ocr_backend()
    speaker_raw = backend.recognize(regions["speaker"]).replace("\n", " ").strip()
    return {
        "speaker": resolve_speaker(speaker_raw, master) if speaker_raw else "",
        "speaker_raw": speaker_raw,
        "text": backend.recognize(regions["text"]).strip(),
        "ocr_backend": backend.name,
    }
