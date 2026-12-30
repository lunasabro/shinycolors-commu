"""背景・立ち絵・シーン全体の視覚特徴抽出（CPU、numpy のみ）。

どのベクトルも DIM 次元・float32・L2 正規化済み（ゼロベクトルはゼロのまま）。
色・エッジ・低周波構造のブロックは個別に正規化してから重みを掛けて連結するので、
次元数の多いブロックが類似度を支配することはない。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

import numpy as np
from PIL import Image

from .layout import extract_regions

DIM = 256

_EPS = 1e-12


# ---------------------------------------------------------------- 基本演算


def _l2(v: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(v))
    if norm <= _EPS:
        return np.zeros_like(v, dtype=np.float32)
    return (v / norm).astype(np.float32)


def _combine(*blocks: tuple[np.ndarray, float]) -> np.ndarray:
    """(ベクトル, 重み) を連結して DIM 次元に揃え、L2 正規化する。"""
    joined = np.concatenate([_l2(v) * np.float32(w) for v, w in blocks])
    out = np.zeros(DIM, dtype=np.float32)
    n = min(DIM, joined.size)
    out[:n] = joined[:n]
    return _l2(out)


def _resize(img: Image.Image, width: int, height: int, mode: str = "RGB") -> np.ndarray:
    """固定サイズに縮小して 0..1 の float32 配列にする（入力解像度に依存させない）。"""
    small = img.convert(mode).resize((width, height), Image.Resampling.BILINEAR)
    return np.asarray(small, dtype=np.float32) / 255.0


def _rgb_to_hsv(rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(..., 3) の RGB (0..1) を H, S, V (各 0..1) にする。"""
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    v = rgb.max(axis=-1)
    delta = v - rgb.min(axis=-1)
    s = np.where(v > _EPS, delta / np.maximum(v, _EPS), 0.0)
    d = np.maximum(delta, _EPS)
    h = np.select(
        [v == r, v == g],
        [((g - b) / d) % 6.0, (b - r) / d + 2.0],
        default=(r - g) / d + 4.0,
    )
    h = np.where(delta > _EPS, h / 6.0, 0.0)
    return h, s, v


def _cell_index(height: int, width: int, grid_r: int, grid_c: int) -> np.ndarray:
    rows = np.arange(height) * grid_r // height
    cols = np.arange(width) * grid_c // width
    return rows[:, None] * grid_c + cols[None, :]


def _soft_hist(
    values: np.ndarray,
    cells: np.ndarray,
    n_cells: int,
    bins: int,
    weights: np.ndarray | None = None,
    circular: bool = False,
) -> np.ndarray:
    """セルごとのヒストグラム (n_cells, bins)。画素数で割った値を返す。

    values は 0..1。隣り合う 2 ビンに按分し、境界付近の小さな色ずれで
    値が飛ばないようにする。
    """
    pos = values.ravel() * bins - 0.5
    low = np.floor(pos).astype(np.int64)
    frac = pos - low
    high = low + 1
    if circular:
        low, high = low % bins, high % bins
    else:
        low, high = np.clip(low, 0, bins - 1), np.clip(high, 0, bins - 1)

    flat_cells = cells.ravel()
    w = np.ones(pos.shape) if weights is None else weights.ravel()
    size = n_cells * bins
    hist = np.bincount(flat_cells * bins + low, weights=w * (1.0 - frac), minlength=size)
    hist += np.bincount(flat_cells * bins + high, weights=w * frac, minlength=size)
    counts = np.maximum(np.bincount(flat_cells, minlength=n_cells), 1)
    return hist.reshape(n_cells, bins) / counts[:, None]


# ---------------------------------------------------------------- 特徴


def _color_hist_grid(
    img: Image.Image,
    grid_r: int,
    grid_c: int,
    h_bins: int,
    s_bins: int,
    v_bins: int,
) -> np.ndarray:
    """grid_r x grid_c の各セルの H/S/V ヒストグラムを行優先で連結する。

    色相は彩度×明度で重み付けする（灰色や黒の色相はノイズなので数えない）。
    値は平方根（Hellinger）にして、一色が大きく占める画面でも他の色の差を残す。
    """
    h, s, v = _rgb_to_hsv(_resize(img, 96, 96))
    cells = _cell_index(96, 96, grid_r, grid_c)
    n = grid_r * grid_c
    hist = np.concatenate(
        [
            _soft_hist(h, cells, n, h_bins, weights=s * v, circular=True),
            _soft_hist(s, cells, n, s_bins),
            _soft_hist(v, cells, n, v_bins),
        ],
        axis=1,
    )
    return np.sqrt(hist).astype(np.float32).ravel()


def _edge_structure_grid(
    img: Image.Image, grid_r: int = 4, grid_c: int = 4, bins: int = 4
) -> np.ndarray:
    """セルごとの方向別エッジ強度ヒストグラム（向きは 0..180 度）。"""
    g = _resize(img, 128, 128, "L")
    p = np.pad(g, 1, mode="edge")
    gx = (p[:-2, 2:] + 2 * p[1:-1, 2:] + p[2:, 2:]) - (
        p[:-2, :-2] + 2 * p[1:-1, :-2] + p[2:, :-2]
    )
    gy = (p[2:, :-2] + 2 * p[2:, 1:-1] + p[2:, 2:]) - (
        p[:-2, :-2] + 2 * p[:-2, 1:-1] + p[:-2, 2:]
    )
    magnitude = np.hypot(gx, gy)
    # 半ビンずらして、水平・垂直がビンの中心に来るようにする
    angle = (np.arctan2(gy, gx) / np.pi + 0.5 / bins) % 1.0
    cells = _cell_index(128, 128, grid_r, grid_c)
    hist = _soft_hist(angle, cells, grid_r * grid_c, bins, weights=magnitude, circular=True)
    return np.sqrt(hist).astype(np.float32).ravel()


def _dct_lowfreq(img: Image.Image, size: int = 32, keep: int = 8) -> np.ndarray:
    """2D-DCT の低周波 keep x keep 成分を、周波数の低い順に返す。

    輝度から 0.5 を引くので、直流成分は「明るい(+)/暗い(-)」を表す。
    直流は他より桁違いに大きくなりやすいため 1/4 に抑える。
    """
    g = _resize(img, size, size, "L") - 0.5
    k = np.arange(size)[:, None]
    basis = np.cos(np.pi * (2 * np.arange(size) + 1) * k / (2 * size))
    basis *= np.sqrt(2.0 / size)
    basis[0] /= np.sqrt(2.0)
    coeffs = (basis @ g @ basis.T)[:keep, :keep]
    coeffs[0, 0] *= 0.25
    u, v = np.indices(coeffs.shape)
    order = np.argsort((u + v).ravel(), kind="stable")
    return coeffs.ravel()[order].astype(np.float32)


# ---------------------------------------------------------------- 抽出器


class FeatureExtractor(ABC):
    """特徴抽出器の共通インターフェース（将来の ONNX 版もこれを継承する）。

    regions は layout.extract_regions() の戻り値。
    """

    dim: int = DIM

    @abstractmethod
    def extract_bg(self, regions: dict) -> np.ndarray:
        """背景の特徴 (DIM,)。"""

    @abstractmethod
    def extract_chara(self, regions: dict) -> np.ndarray:
        """立ち絵・衣装の特徴 (DIM,)。"""

    @abstractmethod
    def extract_scene(self, regions: dict) -> np.ndarray:
        """シーン全体の特徴 (DIM,)。"""

    def extract_all(self, img: Image.Image) -> dict:
        regions = extract_regions(img)
        return {
            "game_rect": regions["game_rect"],
            "bg": self.extract_bg(regions),
            "chara": self.extract_chara(regions),
            "scene": self.extract_scene(regions),
            "regions": regions,
        }


class VisualFeatureExtractor(FeatureExtractor):
    """色分布・エッジ・低周波構造による既定の抽出器。"""

    def extract_bg(self, regions: dict) -> np.ndarray:
        # (領域, 行, 列): 左右は縦に、上端は横に分ける
        layout = (("bg_left", 3, 1), ("bg_right", 3, 1), ("bg_top", 1, 4))
        color = [_color_hist_grid(regions[n], r, c, 8, 4, 4) for n, r, c in layout]
        edges = [
            _edge_structure_grid(regions["bg_left"], 2, 1),
            _edge_structure_grid(regions["bg_right"], 2, 1),
            _edge_structure_grid(regions["bg_top"], 1, 4),
        ]
        dct = [_dct_lowfreq(regions[n], keep=4) for n, _, _ in layout]
        # 160 + 32 + 48 = 240 次元（残りはゼロ埋め）
        return _combine(
            (np.concatenate(color), 1.0),
            (np.concatenate(edges), 0.6),
            (np.concatenate(dct), 0.6),
        )

    def extract_chara(self, regions: dict) -> np.ndarray:
        chara = regions["chara"]
        w, h = chara.size
        # (上端, 下端, 行数, 重み): 顔・髪 / 上半身衣装 / 下半身
        bands = ((0.0, 0.34, 1, 1.0), (0.34, 0.72, 2, 1.2), (0.72, 1.0, 1, 0.8))
        # 左右の列は背景が写り込むので、中央の列を重くする
        columns = np.array([0.6, 1.0, 0.6], dtype=np.float32)

        color = []
        for top, bottom, rows, weight in bands:
            y0 = min(int(h * top), h - 1)
            y1 = max(int(h * bottom), y0 + 1)
            hist = _color_hist_grid(chara.crop((0, y0, w, y1)), rows, 3, 8, 4, 4)
            cells = hist.reshape(rows, 3, -1) * columns[None, :, None] * weight
            color.append(cells.ravel())
        # 192 + 64 = 256 次元
        return _combine(
            (np.concatenate(color), 1.0),
            (_edge_structure_grid(chara, 4, 4), 0.6),
        )

    def extract_scene(self, regions: dict) -> np.ndarray:
        scene = regions["scene"]
        # 168 + 48 + 40 = 256 次元
        return _combine(
            (_color_hist_grid(scene, 3, 4, 8, 3, 3), 1.0),
            (_edge_structure_grid(scene, 3, 4), 0.6),
            (_dct_lowfreq(scene)[:40], 0.7),
        )


_DEFAULT = VisualFeatureExtractor()
extract_bg = _DEFAULT.extract_bg
extract_chara = _DEFAULT.extract_chara
extract_scene = _DEFAULT.extract_scene
extract_all = _DEFAULT.extract_all


# ---------------------------------------------------------------- 補助


def vec_to_bytes(v: np.ndarray) -> bytes:
    """float32 リトルエンディアンの生バイト列にする。"""
    return np.asarray(v, dtype="<f4").tobytes()


def bytes_to_vec(b: bytes) -> np.ndarray:
    """vec_to_bytes の逆。書き込み可能な配列を返す。"""
    return np.frombuffer(b, dtype="<f4").astype(np.float32)


def cosine_batch(matrix: np.ndarray, query: np.ndarray) -> np.ndarray:
    """matrix (N, D) の各行と query (D,) のコサイン類似度 (N,)。ゼロベクトルは 0。"""
    m = np.asarray(matrix, dtype=np.float32)
    q = np.asarray(query, dtype=np.float32).ravel()
    if m.size == 0:
        return np.zeros(0, dtype=np.float32)
    m = np.atleast_2d(m)
    denom = np.linalg.norm(m, axis=1) * np.linalg.norm(q)
    scores = np.divide(m @ q, denom, out=np.zeros(m.shape[0], dtype=np.float32), where=denom > _EPS)
    return scores.astype(np.float32)
