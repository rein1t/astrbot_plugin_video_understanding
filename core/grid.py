# -*- coding: utf-8 -*-
"""宫格拼图：把多帧拼成一张图，可选在每格左上角标时间戳。

为什么不用 ffmpeg 的 xstack 而用 Pillow：
  - 我们的帧已经是 PIL.Image 了（视频走管道解码），
    再喂回 ffmpeg 拼一次是多余的 IO 和进程开销。
  - Pillow 拼图可以精确控制留白、字号、描边，还能按内容自适应格子大小
    （横竖屏混在一起的视频不会出现大片黑边）。
  - 不依赖 ffmpeg 的 drawtext（那个需要 fontconfig，Windows 上经常翻车）。

关于尺寸的实测结论（改代码前务必先看）：
  1. 模型的视觉编码是按「每张图一个固定预算」算的，实测 1 张图约 750~1070
     token，跟图片多大、多少格几乎无关（1920×1080 的 16 格和 2880×1080 的
     24 格都约 1000~1060）。所以把画布做大本身不涨钱。
  2. 但总像素预算固定时，格子越多、每格分到的像素越少。单格宽低于约
     240 px 时小字（字幕、表格）就开始读错。所以「多格」换的是时间覆盖度，
     不是细节清晰度。单格小于 MIN_LEGIBLE_CELL_W 时要如实警告。
  3. 真正能加信息量的杠杆是「多发几张图」：1 张 821 token、2 张 1544、
     3 张 2267 —— 线性叠加，而不是往一张图里硬塞格子。
"""

from __future__ import annotations

import io
import math

from astrbot.api import logger

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # noqa: BLE001
    Image = ImageDraw = ImageFont = None  # type: ignore

FILL_COLOR = (16, 16, 16)
GAP = 6
LABEL_COLOR = (255, 255, 255)
LABEL_BG = (0, 0, 0)

# 视觉模型按 42px 一格切 patch 计 token（rows * (cols + 1) + 2）。
# 画布宽度不落在 42 的整数倍上，就会白付一整列的钱，所以统一向下对齐。
PATCH = 42

# 单格宽度低于这个值，小字（字幕/表格）基本读不准，需要在说明里警告用户。
MIN_LEGIBLE_CELL_W = 240

# 画布最长边的兜底上下限（auto 模式下用）。
EDGE_FLOOR = 640
EDGE_CEILING = 4096

# Windows 常见字体，按可用性依次尝试；找不到就用 Pillow 内置位图字体。
_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _load_font(size: int):
    if ImageFont is None:
        return None
    for cand in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(cand, size)
        except Exception:  # noqa: BLE001
            continue
    try:
        return ImageFont.load_default()
    except Exception:  # noqa: BLE001
        return None


def _label_text(seconds: float) -> str:
    if seconds < 0:
        seconds = 0.0
    if seconds < 10:
        return f"t={seconds:.1f}s"
    return f"t={seconds:.0f}s"


def _wrap_caption(
    draw, text: str, font, max_w: int, max_lines: int = 3
) -> list[str]:
    """把一句台词按像素宽折行，最多 max_lines 行，溢出补省略号。"""
    if not text or max_w <= 0 or max_lines <= 0:
        return []
    lines: list[str] = []
    cur = ""
    overflow = False
    for ch in text:
        trial = cur + ch
        try:
            fits = draw.textlength(trial, font=font) <= max_w
        except Exception:  # noqa: BLE001
            fits = len(trial) * 8 <= max_w
        if fits:
            cur = trial
            continue
        if not cur:  # 单字就超宽，硬塞一个，避免死循环
            cur = ch
            continue
        lines.append(cur)
        cur = ch
        if len(lines) >= max_lines:
            overflow = True
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    elif cur:
        overflow = True
    if overflow and lines:
        last = lines[-1]
        while last:
            try:
                fits = draw.textlength(last + "…", font=font) <= max_w
            except Exception:  # noqa: BLE001
                fits = True
            if fits:
                break
            last = last[:-1]
        lines[-1] = last + "…"
    return lines


def grid_layout(
    n: int,
    columns: int = 0,
    *,
    cell_aspect: float = 16.0 / 9.0,
) -> tuple[int, int]:
    """算出宫格 (列数, 行数)。

    columns>0 时按用户指定；columns<=0 时自动挑一个「空格子最少 + 形状不极端」
    的排法。

    为什么不能简单用 sqrt：sqrt 只看数量不看形状。16 格 sqrt 得到 4x4 正好，
    但 24 格 sqrt 得到 5x5（多一个空格、还是方块），而 6x4 既没空格又更贴合
    16:9 的画面。反过来 12 格 sqrt 得到 4x3 已经很好。所以这里按成本函数选：

        cost = 空格子数 * 3 + 宽高比越界惩罚

    宽高比在 [1.0, 4.0] 之间不罚（横条、方块、竖条都算可接受），越界才按
    对数距离罚，避免出现 1x24 这种没法看的极端排法。

    Args:
        n: 格子总数。
        columns: 指定列数，<=0 表示自动。
        cell_aspect: 单格宽高比，用来估算整张画布的形状（默认按 16:9 素材）。

    Returns:
        (列数, 行数)。
    """
    if n <= 0:
        return 1, 1
    if columns and columns > 0:
        cols = min(int(columns), n)
        return cols, math.ceil(n / cols)

    if cell_aspect <= 0:
        cell_aspect = 16.0 / 9.0
    best: tuple[float, int, int] | None = None
    for cols in range(1, n + 1):
        rows = math.ceil(n / cols)
        empty = cols * rows - n
        aspect = (cols * cell_aspect) / rows
        if aspect > 4.0:
            pen = math.log(aspect / 4.0)
        elif aspect < 1.0:
            pen = math.log(1.0 / aspect)
        else:
            pen = 0.0
        # 再给一个很轻的偏好：同样成本时选偏横的排法（屏幕内容大多是横的，
        # 竖长条在聊天窗口里也不好展开）。权重刻意压得很小，只当平手时的裁判。
        landscape = math.log((16.0 / 9.0) / aspect) if aspect < 16.0 / 9.0 else 0.0
        cost = empty * 3.0 + pen * 2.0 + max(0.0, landscape) * 0.05
        if best is None or cost < best[0]:
            best = (cost, cols, rows)
    assert best is not None
    return best[1], best[2]


def resolve_edge(
    cols: int,
    cell_w: int,
    *,
    max_edge: int = 0,
    edge_limit: int = 0,
) -> int:
    """算出这张宫格画布的目标最长边。

    max_edge > 0 时是硬上限（用户手填）；max_edge <= 0 时按「格子原始大小」
    自然铺开（auto），再用 edge_limit 兜住 —— edge_limit 是 AstrBot 全局
    图片压缩上限，超过它也没用，反正会被压回去（而且二次重采样更糊）。

    Args:
        cols: 列数。
        cell_w: 单格宽度（原始帧宽）。
        max_edge: 用户指定最长边，0 = 自动。
        edge_limit: 外部上限（AstrBot 的图片压缩上限），0 = 不限制。

    Returns:
        画布最长边像素。
    """
    if max_edge and max_edge > 0:
        target = int(max_edge)
    else:
        target = cols * max(1, int(cell_w)) + GAP * (cols + 1)
    if edge_limit and edge_limit > 0:
        target = min(target, int(edge_limit))
    target = max(EDGE_FLOOR // 2, min(EDGE_CEILING, target))
    # 先向下取到 42 的倍数，再让出最后一道留白：调用方用 target + GAP 当画布宽，
    # 正好落在 42 的整数倍上（见 _fit_canvas）。
    target = (target // PATCH) * PATCH
    return max(PATCH, target - GAP)


def _fit_canvas(cols: int, cell_w: int, cap: int = 0) -> tuple[int, int]:
    """把画布宽度对齐到 42 的整数倍，返回 (canvas_w, cell_w)。

    - 内容已经贴着预算（差 < 一个 patch）：直接用 cap（cap 本身是对齐值），
      省掉因取整白付的一整列；
    - 内容明显小于预算：向上取整到 42 的倍数，只加右侧留白，不缩图
      （向上取整不会增加 cols，token 不变）。
    """
    gap_total = GAP * (cols + 1)
    content = cols * max(1, int(cell_w)) + gap_total
    if cap and 0 <= cap - content < PATCH:
        cw = (cap - gap_total) // cols
        if cw >= 1:
            return cap, cw
    canvas_w = max(PATCH, ((content + PATCH - 1) // PATCH) * PATCH)
    return canvas_w, max(1, int(cell_w))


def plan_grid(
    n: int,
    frame_w: int,
    frame_h: int,
    *,
    columns: int = 0,
    max_edge: int = 0,
    edge_limit: int = 0,
) -> dict:
    """先算好这套图会长成什么样（不真正画），给上层写说明文字用。

    Args:
        n: 格子数。
        frame_w: 单帧原始宽。
        frame_h: 单帧原始高。
        columns: 列数，<=0 自动。
        max_edge: 画布最长边上限，0 = 自动。
        edge_limit: 外部上限（AstrBot 图片压缩上限），0 = 不限制。

    Returns:
        {cols, rows, cell_w, cell_h, canvas_w, canvas_h, legible}
    """
    fw = max(1, int(frame_w))
    fh = max(1, int(frame_h))
    cols, rows = grid_layout(n, columns, cell_aspect=fw / float(fh))
    target = resolve_edge(cols, fw, max_edge=max_edge, edge_limit=edge_limit)
    avail = max(1, target - GAP * cols)
    cap_w = max(1, avail // cols)
    cw, ch = fw, fh
    if cw > cap_w:
        scale = cap_w / float(cw)
        cw = max(1, int(cw * scale))
        ch = max(1, int(ch * scale))
    canvas_w, cw = _fit_canvas(cols, cw, target + GAP)
    canvas_h = rows * ch + GAP * (rows + 1)
    return {
        "cols": cols,
        "rows": rows,
        "cell_w": cw,
        "cell_h": ch,
        "canvas_w": canvas_w,
        "canvas_h": canvas_h,
        "legible": cw >= MIN_LEGIBLE_CELL_W,
    }


def compose_grid(
    frames: list,
    times: list[float] | None = None,
    *,
    columns: int = 0,
    max_edge: int = 0,
    edge_limit: int = 0,
    show_labels: bool = True,
    cell_size: tuple[int, int] | None = None,
    info: dict | None = None,
    captions: list[str | None] | None = None,
) -> bytes | None:
    """把多帧拼成一张宫格图，返回 PNG 字节。

    Args:
        frames: PIL.Image 列表（RGB 或 RGBA 都行）。
        times: 与 frames 等长的时间戳（秒），用于标注。
        columns: 列数，<=0 自动。
        max_edge: 输出图最长边上限，0 = 自动（按格子原始大小铺开）。
        edge_limit: 外部上限（AstrBot 图片压缩上限），0 = 不限制。
        show_labels: 是否在每格左上角写时间戳。
        cell_size: 强制每格尺寸；None 表示按内容自适应。
        info: 传入一个 dict 时，会把实际布局参数写进去（供上层写说明文字）。
        captions: 与 frames 等长的台词；None/空串表示这格没有台词，不画也不占位。

    Returns:
        PNG 字节；失败返回 None。
    """
    if Image is None or not frames:
        return None
    try:
        n = len(frames)
        if cell_size:
            cw, ch = int(cell_size[0]), int(cell_size[1])
        else:
            cw = max(im.width for im in frames)
            ch = max(im.height for im in frames)
        if cw <= 0 or ch <= 0:
            return None

        cols, rows = grid_layout(n, columns, cell_aspect=cw / float(ch))
        target = resolve_edge(cols, cw, max_edge=max_edge, edge_limit=edge_limit)

        # 按目标画布宽度反推单格宽度上限（扣掉格子之间的留白）。
        if cell_size is None:
            avail = max(1, target - GAP * cols)
            cap_w = max(1, avail // cols)
            if cw > cap_w:
                scale = cap_w / float(cw)
                cw = max(1, int(cw * scale))
                ch = max(1, int(ch * scale))
            canvas_w, cw = _fit_canvas(cols, cw, target + GAP)
        else:
            canvas_w = cols * cw + GAP * (cols + 1)
        canvas_h = rows * ch + GAP * (rows + 1)
        if info is not None:
            info.update(
                cols=cols,
                rows=rows,
                cells=n,
                cell_w=cw,
                cell_h=ch,
                canvas_w=canvas_w,
                canvas_h=canvas_h,
                legible=cw >= MIN_LEGIBLE_CELL_W,
            )

        canvas = Image.new("RGB", (canvas_w, canvas_h), FILL_COLOR)
        draw = ImageDraw.Draw(canvas)
        font = _load_font(max(11, min(20, ch // 14))) if show_labels else None

        for i, im in enumerate(frames):
            r, c = divmod(i, cols)
            cell_x = GAP + c * (cw + GAP)
            cell_y = GAP + r * (ch + GAP)
            frame = im.convert("RGB")
            # 等比缩放进格子，居中，不裁切
            if frame.size != (cw, ch):
                frame = frame.copy()
                frame.thumbnail((cw, ch), Image.LANCZOS)
            off_x = cell_x + (cw - frame.width) // 2
            off_y = cell_y + (ch - frame.height) // 2
            canvas.paste(frame, (off_x, off_y))

            if show_labels and font is not None and times and i < len(times):
                text = _label_text(times[i])
                try:
                    bbox = draw.textbbox((0, 0), text, font=font)
                    tw = bbox[2] - bbox[0]
                    th = bbox[3] - bbox[1]
                except Exception:  # noqa: BLE001
                    tw, th = 40, 14
                pad = 3
                bx, by = off_x + 4, off_y + 4
                draw.rectangle(
                    [bx, by, bx + tw + pad * 2, by + th + pad * 2],
                    fill=LABEL_BG,
                )
                draw.text((bx + pad, by + pad), text, fill=LABEL_COLOR, font=font)

                # 台词贴在角标下面：只有这一帧有台词时才画，没台词的格子
                # 不预留任何空间（否则格子会忽大忽小，画面本身也变小）。
                cap = captions[i] if captions and i < len(captions) else None
                if cap:
                    cap_font = _load_font(max(9, min(15, ch // 16)))
                    if cap_font is not None:
                        lines = _wrap_caption(
                            draw, str(cap), cap_font, max(32, cw - 8)
                        )
                        cap_y = by + th + pad * 2 + 2
                        for line in lines:
                            try:
                                cb = draw.textbbox((0, 0), line, font=cap_font)
                                lw, lh = cb[2] - cb[0], cb[3] - cb[1]
                            except Exception:  # noqa: BLE001
                                lw, lh = len(line) * 9, 13
                            if cap_y + lh + pad * 2 > off_y + ch:
                                break
                            draw.rectangle(
                                [bx, cap_y, bx + min(cw - 8, lw + pad * 2),
                                 cap_y + lh + pad * 2],
                                fill=LABEL_BG,
                            )
                            draw.text(
                                (bx + pad, cap_y + pad),
                                line,
                                fill=LABEL_COLOR,
                                font=cap_font,
                            )
                            cap_y += lh + pad * 2 + 1

        # 自动布局时尺寸已按 target 反推，不再二次缩放（会破坏 42 对齐）；
        # 强制 cell_size 时才做兜底缩放。
        if cell_size is not None and max(canvas.size) > target:
            canvas.thumbnail((target, target), Image.LANCZOS)

        buf = io.BytesIO()
        canvas.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        logger.warning("宫格拼图失败：%s", exc)
        return None


def single_png(frame, *, max_edge: int = 0, edge_limit: int = 0) -> bytes | None:
    """把单帧编码成 PNG 字节（宫格失败时的兜底）。"""
    if Image is None or frame is None:
        return None
    try:
        im = frame.convert("RGB")
        target = resolve_edge(1, im.width, max_edge=max_edge, edge_limit=edge_limit)
        if max(im.size) > target:
            im = im.copy()
            im.thumbnail((target, target), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        logger.warning("单帧编码失败：%s", exc)
        return None
