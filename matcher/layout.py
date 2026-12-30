"""16:9 コミュ画面のレイアウト分解。

比率座標は extension/offscreen.js の実測値（text / title）と揃えてある。
座標はすべてゲーム 16:9 画面に対する割合 (x, y, w, h)。
"""

from __future__ import annotations

import io
import math
from typing import Sequence, Union

import numpy as np
from PIL import Image

Box = tuple[float, float, float, float]
Rect = tuple[int, int, int, int]

REGIONS: dict[str, Box] = {
    "speaker": (0.18, 0.745, 0.32, 0.065),  # 台詞枠左上の話者名プレート
    "text": (0.19, 0.815, 0.57, 0.155),  # 台詞本文枠
    "title": (0.118, 0.135, 0.29, 0.055),  # 左上のタイトル帯
    "scene": (0.0, 0.0, 1.0, 0.72),  # 台詞枠を除いた上部シーン全体
    "bg_left": (0.0, 0.0, 0.22, 0.72),
    "bg_right": (0.78, 0.0, 0.22, 0.72),
    "bg_top": (0.0, 0.0, 1.0, 0.16),
    "chara": (0.20, 0.08, 0.60, 0.66),  # 中央の立ち絵・衣装
}

_ASPECT = 16 / 9
_ASPECT_TOLERANCE = 0.01  # 相対誤差
_BAR_MAX_STD = 3.0
_BAR_DARK_MEAN = 16.0
_BAR_LIGHT_MEAN = 239.0


def _round(value: float) -> int:
    """JavaScript の Math.round と同じ四捨五入（offscreen.js と 1px もずらさない）。"""
    return math.floor(value + 0.5)


def _is_16_9(w: int, h: int) -> bool:
    return abs(w / h / _ASPECT - 1.0) <= _ASPECT_TOLERANCE


def _bar_lines(gray: np.ndarray) -> np.ndarray:
    """gray の各行が単色の黒帯/白帯かどうか。"""
    mean = gray.mean(axis=1)
    flat = gray.std(axis=1) <= _BAR_MAX_STD
    return flat & ((mean <= _BAR_DARK_MEAN) | (mean >= _BAR_LIGHT_MEAN))


def _content_span(is_bar: np.ndarray) -> tuple[int, int]:
    """両端から続く帯を除いた [start, end)。全部が帯なら全体を返す。"""
    content = np.flatnonzero(~is_bar)
    if content.size == 0:
        return 0, int(is_bar.size)
    return int(content[0]), int(content[-1]) + 1


def find_game_rect(img: Image.Image) -> Rect:
    """画像内のゲーム 16:9 画面を (x, y, w, h) で返す。

    端の黒帯/白帯を除いた範囲の中央に、最大の 16:9 矩形を置く。
    """
    width, height = img.size
    gray = np.asarray(img.convert("L"), dtype=np.float32)

    # 上下の帯を先に除く。残った行だけで左右を見ないと、角の余白で判定が濁る。
    top, bottom = _content_span(_bar_lines(gray))
    left, right = _content_span(_bar_lines(gray[top:bottom].T))
    top, bottom = _content_span(_bar_lines(gray[:, left:right]))
    box_w, box_h = right - left, bottom - top

    # 暗転や白い空を帯と取り違えた場合の保険:
    # 削りすぎ、または元が 16:9 なのに削ると 16:9 でなくなるなら、全面を使う。
    too_small = box_w < width * 0.4 or box_h < height * 0.4
    broke_aspect = _is_16_9(width, height) and not _is_16_9(box_w, box_h)
    if too_small or broke_aspect:
        left, top, box_w, box_h = 0, 0, width, height

    if _is_16_9(box_w, box_h):
        return left, top, box_w, box_h

    w = max(1, min(box_w, _round(box_h * _ASPECT)))
    h = max(1, min(box_h, _round(w / _ASPECT)))
    return left + _round((box_w - w) / 2), top + _round((box_h - h) / 2), w, h


def crop_region(
    img: Image.Image,
    game_rect: Sequence[int],
    region_name_or_box: Union[str, Sequence[float]],
) -> Image.Image:
    """game_rect 内の相対座標で切り出して RGB 画像を返す。

    画像の外にはみ出す指定は内側に丸め、最低 1x1 を保証する。
    """
    if isinstance(region_name_or_box, str):
        box = REGIONS[region_name_or_box]
    else:
        box = region_name_or_box
    gx, gy, gw, gh = game_rect
    rx, ry, rw, rh = box

    x0 = min(max(_round(gx + gw * rx), 0), img.width - 1)
    y0 = min(max(_round(gy + gh * ry), 0), img.height - 1)
    x1 = min(max(x0 + _round(gw * rw), x0 + 1), img.width)
    y1 = min(max(y0 + _round(gh * rh), y0 + 1), img.height)
    return img.crop((x0, y0, x1, y1)).convert("RGB")


def extract_regions(img: Image.Image) -> dict:
    """game_rect と REGIONS の全クロップ画像を返す。"""
    rgb = img.convert("RGB")
    game_rect = find_game_rect(rgb)
    regions: dict = {name: crop_region(rgb, game_rect, name) for name in REGIONS}
    regions["game_rect"] = game_rect
    return regions


def make_thumbnail_webp(
    img: Image.Image, size: tuple[int, int] = (320, 180), quality: int = 75
) -> bytes:
    """ゲーム画面の WebP サムネイルを bytes で返す。"""
    rgb = img.convert("RGB")
    game = crop_region(rgb, find_game_rect(rgb), (0.0, 0.0, 1.0, 1.0))
    buf = io.BytesIO()
    game.resize(size, Image.Resampling.LANCZOS).save(buf, format="WEBP", quality=quality)
    return buf.getvalue()
