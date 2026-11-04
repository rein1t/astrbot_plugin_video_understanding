# -*- coding: utf-8 -*-
"""画面变化打分：64×36 网格 HSV 加权绝对差。

移植自 `SAOS-3624/dsh-see-now`（Apache-2.0）的 `src/cuts.js`，只把 JS 的
Float32Array 换成 Python 的 bytes（每格 H/S/V 各一字节，0–255），并保留：

  - `gridRgb`：把任意尺寸的 rgb24 帧降采样到 64×36，每格取 4 个采样点平均；
  - `rgbToHsv`：H 按 360° 归一到 0–255，S/V 归一到 0–255；
  - `scorePair`：色相环形差 + 饱和度/明度绝对差，低饱和像素的色相降权，
    最后除以「格数 × 3」，得到 0–255 的分数。

为什么保留 4 点采样而不是让 ffmpeg 直接缩到 64×36：
  4 点平均自带一点低通，能压掉压缩噪点和单像素闪白；直接缩到 64×36 时
  ffmpeg 的 bilinear 也会平均，但采样位置不同，分数会和 see-now 对不上。
  这里按原实现取样，方便拿同一段素材对拍。

numpy 是可选加速：AstrBot 自带 numpy 时走向量化，没有就走纯 Python。
两条路径输出同样的 bytes，单测会对拍。
"""

from __future__ import annotations

from typing import Iterable

try:  # numpy 在 AstrBot 环境里通常都有；没有也能跑，只是慢一点
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None  # type: ignore

SCAN_W = 64
SCAN_H = 36
SCAN_CELLS = SCAN_W * SCAN_H
SCAN_BYTES = SCAN_CELLS * 3

# 一帧 64×36 HSV 网格的字节数。selector 用它校验输入。
HSV_GRID_BYTES = SCAN_BYTES


def _clip(v: int, lo: int, hi: int) -> int:
    return lo if v < lo else (hi if v > hi else v)


def grid_rgb_py(rgb: bytes, width: int, height: int) -> list[int]:
    """纯 Python 版 `gridRgb`：width×height rgb24 → 64×36×3 的 0–255 整数。

    采样点和 JS 原版一致：每格取 (0.25, 0.25)、(0.75, 0.25)、(0.25, 0.75)、
    (0.75, 0.75) 四个位置的平均。坐标按 int() 向下取整。
    """
    if width <= 0 or height <= 0:
        return [0] * SCAN_BYTES
    need = width * height * 3
    if len(rgb) < need:
        raise ValueError("rgb 长度不足：需要 %d，实际 %d" % (need, len(rgb)))

    sx = width / float(SCAN_W)
    sy = height / float(SCAN_H)
    out = [0] * SCAN_BYTES
    max_x = width - 1
    max_y = height - 1
    for gy in range(SCAN_H):
        y0 = _clip(int((gy + 0.25) * sy), 0, max_y)
        y1 = _clip(int((gy + 0.75) * sy), 0, max_y)
        row0 = y0 * width
        row1 = y1 * width
        base = gy * SCAN_W * 3
        for gx in range(SCAN_W):
            x0 = _clip(int((gx + 0.25) * sx), 0, max_x)
            x1 = _clip(int((gx + 0.75) * sx), 0, max_x)
            a = (row0 + x0) * 3
            b = (row0 + x1) * 3
            c = (row1 + x0) * 3
            d = (row1 + x1) * 3
            i = base + gx * 3
            out[i] = (rgb[a] + rgb[b] + rgb[c] + rgb[d]) // 4
            out[i + 1] = (rgb[a + 1] + rgb[b + 1] + rgb[c + 1] + rgb[d + 1]) // 4
            out[i + 2] = (rgb[a + 2] + rgb[b + 2] + rgb[c + 2] + rgb[d + 2]) // 4
    return out


def grid_rgb(rgb: bytes, width: int, height: int) -> list[int]:
    """降采样到 64×36 网格（numpy 可用时走向量化）。"""
    if _np is None:
        return grid_rgb_py(rgb, width, height)
    if width <= 0 or height <= 0:
        return [0] * SCAN_BYTES
    need = width * height * 3
    if len(rgb) < need:
        raise ValueError("rgb 长度不足：需要 %d，实际 %d" % (need, len(rgb)))

    arr = _np.frombuffer(rgb, dtype=_np.uint8, count=need).reshape(height, width, 3)
    sx = width / float(SCAN_W)
    sy = height / float(SCAN_H)
    xs0 = _np.clip((( _np.arange(SCAN_W) + 0.25) * sx).astype(_np.intp), 0, width - 1)
    xs1 = _np.clip((( _np.arange(SCAN_W) + 0.75) * sx).astype(_np.intp), 0, width - 1)
    ys0 = _np.clip((( _np.arange(SCAN_H) + 0.25) * sy).astype(_np.intp), 0, height - 1)
    ys1 = _np.clip((( _np.arange(SCAN_H) + 0.75) * sy).astype(_np.intp), 0, height - 1)
    # 4 个采样点求平均；用 uint16 防止 4×255 溢出
    a = arr[_np.ix_(ys0, xs0)].astype(_np.uint16)
    b = arr[_np.ix_(ys0, xs1)].astype(_np.uint16)
    c = arr[_np.ix_(ys1, xs0)].astype(_np.uint16)
    d = arr[_np.ix_(ys1, xs1)].astype(_np.uint16)
    grid = (a + b + c + d) // 4
    return grid.reshape(-1).tolist()


def _rgb_to_hsv_py(rgb: list[int]) -> bytes:
    out = bytearray(SCAN_BYTES)
    for i in range(0, SCAN_BYTES, 3):
        r = rgb[i] / 255.0
        g = rgb[i + 1] / 255.0
        b = rgb[i + 2] / 255.0
        mx = max(r, g, b)
        mn = min(r, g, b)
        d = mx - mn
        h = 0.0
        if d != 0.0:
            if mx == r:
                h = ((g - b) / d) % 6.0
            elif mx == g:
                h = (b - r) / d + 2.0
            else:
                h = (r - g) / d + 4.0
            h *= 60.0
            if h < 0:
                h += 360.0
        out[i] = _clip(int(h / 360.0 * 255.0 + 0.5), 0, 255)
        out[i + 1] = _clip(int((0.0 if mx == 0 else d / mx * 255.0) + 0.5), 0, 255)
        out[i + 2] = _clip(int(mx * 255.0 + 0.5), 0, 255)
    return bytes(out)


def _rgb_to_hsv_np(rgb: list[int]) -> bytes:
    arr = _np.asarray(rgb, dtype=_np.float64).reshape(SCAN_CELLS, 3) / 255.0
    r = arr[:, 0]
    g = arr[:, 1]
    b = arr[:, 2]
    mx = _np.maximum(_np.maximum(r, g), b)
    mn = _np.minimum(_np.minimum(r, g), b)
    d = mx - mn
    h = _np.zeros(SCAN_CELLS, dtype=_np.float32)
    nz = d != 0
    # 和 JS 一样按「谁是 max」分支；三个分支都算，再按条件选，避免除零
    with _np.errstate(divide="ignore", invalid="ignore"):
        hr = ((g - b) / d) % 6.0
        hg = (b - r) / d + 2.0
        hb = (r - g) / d + 4.0
    h = _np.where(mx == r, hr, _np.where(mx == g, hg, hb))
    h = _np.where(nz, h * 60.0, 0.0)
    h = _np.where(h < 0, h + 360.0, h)
    s = _np.where(mx == 0, 0.0, d / _np.where(mx == 0, 1.0, mx))
    v = mx
    hsv = _np.stack(
        [
            _np.clip(_np.floor(h / 360.0 * 255.0 + 0.5), 0, 255),
            _np.clip(_np.floor(s * 255.0 + 0.5), 0, 255),
            _np.clip(_np.floor(v * 255.0 + 0.5), 0, 255),
        ],
        axis=1,
    ).astype(_np.uint8)
    return hsv.tobytes()


def rgb_to_hsv(rgb: list[int]) -> bytes:
    """64×36 网格 RGB（0–255）→ HSV bytes（H/S/V 各一字节）。"""
    if len(rgb) != SCAN_BYTES:
        raise ValueError("rgb 网格长度应为 %d，实际 %d" % (SCAN_BYTES, len(rgb)))
    if _np is None:
        return _rgb_to_hsv_py(rgb)
    return _rgb_to_hsv_np(rgb)


def frame_hsv(rgb: bytes, width: int, height: int) -> bytes:
    """一帧 rgb24 → 64×36 HSV 网格。"""
    return rgb_to_hsv(grid_rgb(rgb, width, height))


def score_pair_py(prev: bytes, cur: bytes) -> float:
    """纯 Python 版 `scorePair`，返回 0–255。"""
    n = min(len(prev), len(cur))
    if n < 3:
        return 0.0
    total = 0
    for i in range(0, n, 3):
        dh = cur[i] - prev[i]
        if dh < 0:
            dh = -dh
        hue_diff = dh if dh < 255 - dh else 255 - dh
        s_cur = cur[i + 1]
        s_prev = prev[i + 1]
        hue_weight = (s_cur if s_cur < s_prev else s_prev) / 255.0
        ds = s_cur - s_prev
        if ds < 0:
            ds = -ds
        dv = cur[i + 2] - prev[i + 2]
        if dv < 0:
            dv = -dv
        total += hue_diff * hue_weight + ds + dv
    cells = n // 3
    return total / float(cells * 3)


def score_pair(prev: bytes, cur: bytes) -> float:
    """两帧 HSV 网格的加权绝对差均值，0–255。"""
    if _np is None:
        return score_pair_py(prev, cur)
    n = min(len(prev), len(cur))
    if n < 3:
        return 0.0
    a = _np.frombuffer(prev, dtype=_np.uint8, count=n).astype(_np.int16)
    b = _np.frombuffer(cur, dtype=_np.uint8, count=n).astype(_np.int16)
    dh = _np.abs(b[0::3] - a[0::3])
    hue_diff = _np.minimum(dh, 255 - dh)
    s_prev = a[1::3]
    s_cur = b[1::3]
    hue_weight = _np.minimum(s_prev, s_cur).astype(_np.float32) / 255.0
    ds = _np.abs(s_cur - s_prev).astype(_np.float32)
    dv = _np.abs(b[2::3] - a[2::3]).astype(_np.float32)
    total = float(_np.sum(hue_diff.astype(_np.float32) * hue_weight + ds + dv))
    return total / float((n // 3) * 3)


def iter_pair_scores(frames: Iterable[bytes]) -> list[float | None]:
    """给一串 HSV 网格算相邻帧分数；首帧为 None（没有前帧可比）。"""
    out: list[float | None] = []
    prev: bytes | None = None
    for cur in frames:
        out.append(None if prev is None else score_pair(prev, cur))
        prev = cur
    return out
