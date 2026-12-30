"""差し替え可能な OCR と、話者名の正規化。

OCR エンジンがなくても動く（その場合の認識結果は空文字）。
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import tempfile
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


_BACKENDS = {
    "rapidocr": RapidOcrBackend,
    "tesseract": NodeTesseractBackend,
    "tesseract-node": NodeTesseractBackend,
    "null": NullOcrBackend,
}


def get_ocr_backend(prefer: str = "auto") -> OcrBackend:
    """prefer: auto / rapidocr / tesseract / null。指定したものが使えなければ Null。"""
    if prefer == "auto":
        candidates = (RapidOcrBackend, NodeTesseractBackend)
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
