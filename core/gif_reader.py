# -*- coding: utf-8 -*-
"""GIF 读取：帧数/时长/循环次数 + 等距抽帧 + 首帧兜底。

为什么不照抄 QQ Agent 的纯字节切帧：
  那边是 Node 环境，没有可靠的 GIF 解码库，只能做字节级手术（保留文件头+
  全局色表+某一帧），代价是**不合成前帧残留**，少数动画首帧几乎是空白。
  这里是 Python，Pillow 原生支持 GIF 逐帧解码并自动合成（convert("RGBA")
  会应用 disposal 逻辑），所以直接用 Pillow —— 画面正确，还省掉 ffmpeg 依赖。

退路：
  Pillow 解不开（罕见：非标准 GIF、超大帧）时，退回纯字节解析只拿元信息，
  再用 ffmpeg 抽首帧。两条路都失败就返回 None，让上层只给文字说明。
"""

from __future__ import annotations

import io
import struct

from astrbot.api import logger

try:
    from PIL import Image
except Exception:  # noqa: BLE001 - Pillow 是 AstrBot 自带依赖，理论上不会缺
    Image = None  # type: ignore


# ---------------------------------------------------------------------------
# 纯字节解析：只读元信息，不解码像素。作为 Pillow 失败时的兜底。
# ---------------------------------------------------------------------------
def _skip_sub_blocks(buf: bytes, pos: int) -> int:
    """跳过 GIF 的数据子块序列（长度字节 + 数据，直到 0x00）。"""
    n = len(buf)
    while pos < n:
        size = buf[pos]
        pos += 1
        if size == 0:
            return pos
        pos += size
    return pos


def parse_gif_info(buf: bytes) -> dict | None:
    """纯字节解析 GIF 元信息（不依赖 Pillow）。

    Args:
        buf: GIF 文件字节。

    Returns:
        {frames, width, height, duration_ms, loop, version} 或 None（不是 GIF）。
    """
    if len(buf) < 13:
        return None
    magic = buf[:6]
    if magic not in (b"GIF87a", b"GIF89a"):
        return None
    width, height, packed = struct.unpack("<HHB", buf[6:11])
    pos = 13
    if packed & 0x80:  # 有全局色表
        pos += 3 * (2 ** ((packed & 0x07) + 1))

    frames = 0
    total_cs = 0
    loop: int | None = None
    pending_delay = 0
    n = len(buf)
    while pos < n:
        marker = buf[pos]
        if marker == 0x3B:  # trailer
            break
        if marker == 0x21:  # 扩展块
            if pos + 1 >= n:
                break
            label = buf[pos + 1]
            if label == 0xF9 and pos + 6 <= n:  # Graphic Control Extension
                # 结构：21 F9 04 <packed> <delay lo> <delay hi> <transparent> 00
                pending_delay = buf[pos + 4] | (buf[pos + 5] << 8)
                pos += 8
                continue
            if label == 0xFF and pos + 14 <= n:  # Application Extension
                app_id = buf[pos + 3 : pos + 14]
                if app_id.startswith(b"NETSCAPE2.0") or app_id.startswith(b"ANIMEXTS1.0"):
                    sub = pos + 14
                    if sub < n and buf[sub] >= 3 and sub + 4 <= n:
                        loop = buf[sub + 2] | (buf[sub + 3] << 8)
            pos += 2
            pos = _skip_sub_blocks(buf, pos)
            continue
        if marker == 0x2C:  # 图像描述符
            if pos + 10 > n:
                break
            _x, _y, _w, _h, ipacked = struct.unpack("<HHHHB", buf[pos + 1 : pos + 10])
            pos += 10
            if ipacked & 0x80:  # 局部色表
                pos += 3 * (2 ** ((ipacked & 0x07) + 1))
            pos += 1  # LZW 最小码长
            pos = _skip_sub_blocks(buf, pos)
            frames += 1
            total_cs += pending_delay
            pending_delay = 0
            continue
        # 未知字节：GIF 规范里不该出现，直接放弃
        break

    return {
        "frames": frames,
        "width": width,
        "height": height,
        "duration_ms": total_cs * 10,
        "loop": loop,
        "version": magic.decode("ascii"),
    }


# ---------------------------------------------------------------------------
# Pillow 路径：逐帧解码 + 合成
# ---------------------------------------------------------------------------
def probe_gif(data: bytes) -> dict:
    """读取 GIF 元信息，Pillow 优先，字节解析兜底。

    Args:
        data: GIF 字节。

    Returns:
        {frames, width, height, duration_ms, loop, version}；不是 GIF 时返回空字典。
    """
    if Image is not None:
        try:
            with Image.open(io.BytesIO(data)) as im:
                frames = getattr(im, "n_frames", 1)
                duration_ms = 0
                for i in range(frames):
                    try:
                        im.seek(i)
                    except EOFError:
                        break
                    duration_ms += int(im.info.get("duration", 0) or 0)
                info = parse_gif_info(data) or {}
                return {
                    "frames": frames,
                    "width": im.width,
                    "height": im.height,
                    "duration_ms": duration_ms or info.get("duration_ms", 0),
                    "loop": im.info.get("loop", info.get("loop")),
                    "version": info.get("version", "GIF"),
                }
        except Exception as exc:  # noqa: BLE001
            logger.debug("Pillow 读取 GIF 失败，改用字节解析：%s", exc)
    info = parse_gif_info(data)
    return info or {}


def sample_indices(total: int, want: int) -> list[int]:
    """在 [0, total-1] 上等距取 want 个下标，首尾必取。

    Args:
        total: 总帧数。
        want: 期望帧数。

    Returns:
        升序去重后的下标列表。
    """
    if total <= 0:
        return []
    if want <= 0:
        want = 1
    if want >= total:
        return list(range(total))
    if want == 1:
        return [0]
    # 等距 + 首尾必取：want 个点把 [0, total-1] 均分
    step = (total - 1) / (want - 1)
    idx = sorted({int(round(i * step)) for i in range(want)})
    idx[0] = 0
    idx[-1] = total - 1
    return idx


def extract_frames(
    data: bytes,
    *,
    max_frames: int = 9,
    max_edge: int = 640,
) -> list[tuple[int, float, "Image.Image"]]:
    """从 GIF 里等距抽出若干帧（已合成前帧残留，RGBA）。

    Args:
        data: GIF 字节。
        max_frames: 最多抽几帧。
        max_edge: 单帧最长边上限，超出则等比缩小；<=0 表示不限制
            （最终尺寸由拼图那层按 edge_limit 统一决定）。

    Returns:
        [(帧下标, 该帧累计时间秒, PIL.Image)]；失败返回空列表。
    """
    if Image is None:
        return []
    out: list[tuple[int, float, "Image.Image"]] = []
    try:
        with Image.open(io.BytesIO(data)) as im:
            total = getattr(im, "n_frames", 1)
            idx_list = sample_indices(total, max_frames)
            elapsed_ms = 0
            target = set(idx_list)
            last_needed = max(idx_list) if idx_list else 0
            times: dict[int, float] = {}
            for i in range(total):
                if i > last_needed:
                    break
                try:
                    im.seek(i)
                except EOFError:
                    break
                if i in target:
                    # 逐帧 convert("RGBA") 会让 Pillow 应用 disposal 合成前帧
                    frame = im.convert("RGBA")
                    # max_edge<=0 表示「不在这里缩」：拼图那层会用 edge_limit
                    # 统一按格子数反推尺寸，这里提前缩反而会丢掉分辨率。
                    if max_edge and max_edge > 0 and max(frame.size) > max_edge:
                        frame.thumbnail((max_edge, max_edge), Image.LANCZOS)
                    times[i] = elapsed_ms / 1000.0
                    out.append((i, times[i], frame.copy()))
                elapsed_ms += int(im.info.get("duration", 0) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("GIF 抽帧失败：%s", exc)
        return []
    return out


def is_gif(data: bytes) -> bool:
    """按魔数判断是不是 GIF（不信任扩展名）。"""
    return len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a")

