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


# ---------------------------------------------------------------- 运动补偿
# 以下三个函数移植自 see-now 的 `mcStats` / `bgStats` / `bgKeep`（cuts.js）。
# 关键点：mc 不是「和同位置比」，而是「在邻域里找得到对应就算没变」。
# 整屏平移时邻域能吸收位移，mc 天然偏低；真换镜头时哪都找不到对应，mc 高。
# 因此 mc 高 = 像换镜头，而不是像运镜。

MC_TAU = 15  # 单格 HSV 加权差 ≤ 它就算匹配上
MC_RADIUS = 2  # 打分口径的邻域半径（与 see-now scoreMode:'mc' 一致）
GATE_RADIUS = 4  # 切点门控的邻域半径（9×9，能吸收 8 格平移）
BG_STABLE_RANGE = 24  # 6 帧窗内逐通道极差 > 它 = 该格一直在动，不算背景
BG_WINDOW = 6  # 背景模型用的帧窗


def _cell_diff(prev: bytes, p: int, cur: bytes, q: int) -> float:
    dh = cur[q] - prev[p]
    if dh < 0:
        dh = -dh
    hue_diff = dh if dh < 255 - dh else 255 - dh
    s_cur = cur[q + 1]
    s_prev = prev[p + 1]
    hue_weight = (s_cur if s_cur < s_prev else s_prev) / 255.0
    ds = cur[q + 1] - prev[p + 1]
    if ds < 0:
        ds = -ds
    dv = cur[q + 2] - prev[p + 2]
    if dv < 0:
        dv = -dv
    return (hue_diff * hue_weight + ds + dv) / 3.0


def mc_stats_py(
    prev: bytes, cur: bytes, *, tau: float = MC_TAU, radius: int = MC_RADIUS
) -> dict:
    """纯 Python 版 `mcStats`：返回变化格占比、包围盒和纵向跨度。"""
    changed = 0
    min_x, min_y = SCAN_W, SCAN_H
    max_x, max_y = -1, -1
    r = max(0, int(radius))
    for y in range(SCAN_H):
        base = y * SCAN_W
        for x in range(SCAN_W):
            p = (base + x) * 3
            matched = _cell_diff(prev, p, cur, p) <= tau
            if not matched:
                for dy in range(-r, r + 1):
                    yy = y + dy
                    if yy < 0 or yy >= SCAN_H:
                        continue
                    row = yy * SCAN_W
                    for dx in range(-r, r + 1):
                        if dx == 0 and dy == 0:
                            continue
                        xx = x + dx
                        if xx < 0 or xx >= SCAN_W:
                            continue
                        q = (row + xx) * 3
                        if _cell_diff(prev, p, cur, q) <= tau:
                            matched = True
                            break
                    if matched:
                        break
            if not matched:
                changed += 1
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    return _mc_result(changed, min_x, min_y, max_x, max_y)


def _mc_result(changed: int, min_x: int, min_y: int, max_x: int, max_y: int) -> dict:
    if changed <= 0:
        return {
            "score": 0.0,
            "bbox": 0.0,
            "fill": 0.0,
            "span_y": 0.0,
            "box": None,
            "changed": 0,
        }
    w = max_x - min_x + 1
    h = max_y - min_y + 1
    return {
        "score": changed / float(SCAN_CELLS) * 255.0,
        "bbox": (w * h) / float(SCAN_CELLS) * 255.0,
        "fill": changed / float(w * h),
        "span_y": h / float(SCAN_H),
        "box": (min_x, min_y, max_x, max_y),
        "changed": changed,
    }


def mc_stats_np(
    prev: bytes, cur: bytes, *, tau: float = MC_TAU, radius: int = MC_RADIUS
) -> dict:
    """numpy 版 `mcStats`：对每个邻域位移做一次切片比较，再按位或。"""
    p = _np.frombuffer(prev, dtype=_np.uint8, count=SCAN_BYTES).reshape(
        SCAN_H, SCAN_W, 3
    ).astype(_np.int16)
    c = _np.frombuffer(cur, dtype=_np.uint8, count=SCAN_BYTES).reshape(
        SCAN_H, SCAN_W, 3
    ).astype(_np.int16)
    matched = _np.zeros((SCAN_H, SCAN_W), dtype=bool)
    r = max(0, int(radius))
    for dy in range(-r, r + 1):
        ys0 = max(0, -dy)
        ys1 = min(SCAN_H, SCAN_H - dy)
        if ys0 >= ys1:
            continue
        for dx in range(-r, r + 1):
            xs0 = max(0, -dx)
            xs1 = min(SCAN_W, SCAN_W - dx)
            if xs0 >= xs1:
                continue
            cc = c[ys0 + dy:ys1 + dy, xs0 + dx:xs1 + dx]
            pp = p[ys0:ys1, xs0:xs1]
            dh = _np.abs(cc[..., 0] - pp[..., 0])
            hue_diff = _np.minimum(dh, 255 - dh)
            hue_weight = _np.minimum(cc[..., 1], pp[..., 1]) / 255.0
            d = (
                hue_diff * hue_weight
                + _np.abs(cc[..., 1] - pp[..., 1])
                + _np.abs(cc[..., 2] - pp[..., 2])
            ) / 3.0
            matched[ys0:ys1, xs0:xs1] |= d <= tau
    changed_mask = ~matched
    changed = int(_np.count_nonzero(changed_mask))
    if changed == 0:
        return _mc_result(0, 0, 0, 0, 0)
    ys, xs = _np.nonzero(changed_mask)
    return _mc_result(
        changed, int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
    )


def mc_stats(prev: bytes, cur: bytes, *, tau: float = MC_TAU, radius: int = MC_RADIUS) -> dict:
    """运动补偿：邻域匹配后仍找不到对应的格子占比 ×255（0–255）。

    返回 score / bbox / fill / span_y / box；没有变化时 score=0。
    """
    if _np is None:
        return mc_stats_py(prev, cur, tau=tau, radius=radius)
    return mc_stats_np(prev, cur, tau=tau, radius=radius)


def bg_stats_py(
    history: list[bytes],
    cur: bytes,
    *,
    stable_range: float = BG_STABLE_RANGE,
    tau: float = MC_TAU,
) -> dict:
    """纯 Python 版 `bgStats`：6 帧窗里每格逐通道取极差，稳的格子才算背景。"""
    if not history:
        return {"score": None, "stable": 0, "changed": 0, "model": None}
    k = len(history)
    model = [0] * SCAN_BYTES
    stable = 0
    changed = 0
    for cell in range(SCAN_CELLS):
        base = cell * 3
        stable_cell = True
        for ch in range(3):
            i = base + ch
            lo = hi = history[0][i]
            for f in range(1, k):
                v = history[f][i]
                if v < lo:
                    lo = v
                elif v > hi:
                    hi = v
            if hi - lo > stable_range:
                stable_cell = False
                break
        if not stable_cell:
            continue
        # 中值：k 很小，直接排序取中间（偶数取偏小的那个，和 numpy 版一致）
        for ch in range(3):
            i = base + ch
            vals = sorted(history[f][i] for f in range(k))
            model[i] = vals[(k - 1) // 2]
        stable += 1
        dh = cur[base] - model[base]
        if dh < 0:
            dh = -dh
        hue_diff = dh if dh < 255 - dh else 255 - dh
        hue_weight = (cur[base + 1] if cur[base + 1] < model[base + 1] else model[base + 1]) / 255.0
        ds = cur[base + 1] - model[base + 1]
        if ds < 0:
            ds = -ds
        dv = cur[base + 2] - model[base + 2]
        if dv < 0:
            dv = -dv
        if (hue_diff * hue_weight + ds + dv) / 3.0 > tau:
            changed += 1
    score = None if stable == 0 else changed / float(stable) * 255.0
    return {"score": score, "stable": stable, "changed": changed, "model": bytes(model)}


def bg_stats_np(
    history: list[bytes],
    cur: bytes,
    *,
    stable_range: float = BG_STABLE_RANGE,
    tau: float = MC_TAU,
) -> dict:
    if not history:
        return {"score": None, "stable": 0, "changed": 0, "model": None}
    arr = _np.frombuffer(b"".join(history), dtype=_np.uint8).reshape(
        len(history), SCAN_CELLS, 3
    )
    lo = arr.min(axis=0).astype(_np.int16)
    hi = arr.max(axis=0).astype(_np.int16)
    stable_mask = _np.all((hi - lo) <= stable_range, axis=1)
    stable = int(_np.count_nonzero(stable_mask))
    if stable == 0:
        return {"score": None, "stable": 0, "changed": 0, "model": None}
    med = _np.sort(arr.astype(_np.float64), axis=0)[(len(history) - 1) // 2]
    model = _np.clip(_np.floor(med + 0.5), 0, 255).astype(_np.uint8)
    c = _np.frombuffer(cur, dtype=_np.uint8, count=SCAN_BYTES).reshape(SCAN_CELLS, 3).astype(_np.int16)
    m = model.reshape(SCAN_CELLS, 3).astype(_np.int16)
    dh = _np.abs(c[:, 0] - m[:, 0])
    hue_diff = _np.minimum(dh, 255 - dh)
    hue_weight = _np.minimum(c[:, 1], m[:, 1]) / 255.0
    d = (
        hue_diff * hue_weight
        + _np.abs(c[:, 1] - m[:, 1])
        + _np.abs(c[:, 2] - m[:, 2])
    ) / 3.0
    changed = int(_np.count_nonzero((d > tau) & stable_mask))
    score = changed / float(stable) * 255.0
    return {"score": score, "stable": stable, "changed": changed, "model": model.tobytes()}


def bg_stats(
    history: list[bytes],
    cur: bytes,
    *,
    stable_range: float = BG_STABLE_RANGE,
    tau: float = MC_TAU,
) -> dict:
    """稳定背景模型：history 里逐通道极差小的格子取中值；返回背景变化占比。"""
    if _np is None:
        return bg_stats_py(history, cur, stable_range=stable_range, tau=tau)
    return bg_stats_np(history, cur, stable_range=stable_range, tau=tau)


def bg_keep_py(model: bytes, candidate: bytes, future: bytes, *, tau: float = MC_TAU) -> dict:
    """候选帧改掉的稳定背景格，到 future 还有多少没回来（占比 ×255）。"""
    changed = 0
    kept = 0
    for i in range(0, SCAN_BYTES, 3):
        if _cell_diff(model, i, candidate, i) > tau:
            changed += 1
            if _cell_diff(model, i, future, i) > tau:
                kept += 1
    score = None if changed == 0 else kept / float(changed) * 255.0
    return {"score": score, "changed": changed, "kept": kept}


def bg_keep_np(model: bytes, candidate: bytes, future: bytes, *, tau: float = MC_TAU) -> dict:
    m = _np.frombuffer(model, dtype=_np.uint8, count=SCAN_BYTES).reshape(SCAN_CELLS, 3).astype(_np.int16)
    c = _np.frombuffer(candidate, dtype=_np.uint8, count=SCAN_BYTES).reshape(SCAN_CELLS, 3).astype(_np.int16)
    f = _np.frombuffer(future, dtype=_np.uint8, count=SCAN_BYTES).reshape(SCAN_CELLS, 3).astype(_np.int16)

    def _diff(a, b):
        dh = _np.abs(a[:, 0] - b[:, 0])
        hue_diff = _np.minimum(dh, 255 - dh)
        hue_weight = _np.minimum(a[:, 1], b[:, 1]) / 255.0
        return (
            hue_diff * hue_weight
            + _np.abs(a[:, 1] - b[:, 1])
            + _np.abs(a[:, 2] - b[:, 2])
        ) / 3.0

    changed_mask = _diff(m, c) > tau
    changed = int(_np.count_nonzero(changed_mask))
    if changed == 0:
        return {"score": None, "changed": 0, "kept": 0}
    kept = int(_np.count_nonzero(changed_mask & (_diff(m, f) > tau)))
    return {"score": kept / float(changed) * 255.0, "changed": changed, "kept": kept}


def bg_keep(model: bytes, candidate: bytes, future: bytes, *, tau: float = MC_TAU) -> dict:
    if _np is None:
        return bg_keep_py(model, candidate, future, tau=tau)
    return bg_keep_np(model, candidate, future, tau=tau)


def guard_height_ratio(hsv: bytes) -> float:
    """有效画面高度占比（去掉上下黑边）；暗场有亮内容时返回 1。"""
    h = SCAN_H
    dark = [False] * h
    for y in range(h):
        base = y * SCAN_W * 3
        mx = 0
        total = 0
        for x in range(SCAN_W):
            v = hsv[base + x * 3 + 2]
            total += v
            if v > mx:
                mx = v
        dark[y] = mx < 24 and (total / float(SCAN_W)) < 12
    top = 0
    while top < h and dark[top]:
        top += 1
    bottom = 0
    while bottom < h - top and dark[h - 1 - bottom]:
        bottom += 1
    ratio = (h - top - bottom) / float(h)
    if ratio < 0.25:
        # 全黑帧 ratio=0；暗场但中间有亮内容（字幕、夜晚画面）按满高算
        mid_max = 0
        for y in range(h // 4, (3 * h) // 4):
            base = y * SCAN_W * 3
            for x in range(SCAN_W):
                v = hsv[base + x * 3 + 2]
                if v > mid_max:
                    mid_max = v
        if mid_max >= 48:
            return 1.0
    return ratio
