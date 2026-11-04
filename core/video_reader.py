# -*- coding: utf-8 -*-
"""视频读取：探元信息 + 等距抽帧。

AstrBot 原生对视频只给模型一段文字 "[Video Attachment: name x.mp4, path ...]"，
模型其实看不到画面。所以视频理解必须自己抽帧。

抽帧策略（对齐 QQ Agent 的 video-reader.js / video-storyboard.js）：
  - 按时长决定抽几帧：短视频少抽（避免重复画面），长视频封顶。
  - 单次 ffmpeg 调用用 fps 滤镜等距出帧，比"每帧 spawn 一次 ffmpeg"快一个数量级。
  - 输出 PNG 走 stdout 管道（image2pipe），不落临时目录，天然无清理问题。
  - 缩放用 force_original_aspect_ratio=decrease，保持比例不拉伸。
  - 全程带超时；超时/失败一律降级成"只给文字说明"，绝不卡住会话。
"""

from __future__ import annotations

import io
import math

from astrbot.api import logger

from .ffmpeg_path import probe_media, resolve_ffmpeg, run_ffmpeg

try:
    from PIL import Image
except Exception:  # noqa: BLE001
    Image = None  # type: ignore

# 单帧最长边。480 是 QQ Agent 那边验证过的值：再大对模型没帮助，只是更费 token。
FRAME_MAX_EDGE = 480

# 每个"镜头"大致想要的秒数。视频越长，帧数越接近上限。
TARGET_SEC_PER_FRAME = 4.0

# 短于这个时长的视频不按用户上限抽满：几秒钟的视频抽 20 帧也全是同一张画面。
DENSE_MIN_DURATION = 16.0

_VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".flv", ".wmv", ".mpg", ".mpeg", ".ts", ".3gp"}


def is_video_path(path: str) -> bool:
    """按扩展名粗判是不是视频（AstrBot 已经把它归到 Video 组件了，这里只做二次保险）。"""
    lower = (path or "").lower()
    dot = lower.rfind(".")
    return dot >= 0 and lower[dot:] in _VIDEO_EXT


def pick_frame_count(
    duration_sec: float,
    max_frames: int,
    *,
    sec_per_frame: float = TARGET_SEC_PER_FRAME,
    force: bool = False,
) -> int:
    """按时长决定抽几帧。

    默认策略是「每 sec_per_frame 秒抽一帧，再夹到 max_frames」——短视频
    不会抽出一堆几乎一样的画面，长视频也不会爆。

    但用户显式要求「抽 24 帧」时，这个启发式反而会挡路（60 秒 / 4 秒 = 15
    帧，永远到不了 24）。所以 force=True 时跳过时长启发式，直接按
    max_frames 抽，让上层「用户说了算」。

    Args:
        duration_sec: 视频时长（秒）。
        max_frames: 上限。
        sec_per_frame: 每隔大约多少秒抽一帧。
        force: True 表示忽略时长启发式，按 max_frames 抽满。

    Returns:
        帧数，至少 2，至多 max_frames。
    """
    if max_frames < 2:
        max_frames = 2
    if force:
        return max_frames
    if duration_sec <= 0:
        return min(4, max_frames)
    if sec_per_frame <= 0:
        sec_per_frame = TARGET_SEC_PER_FRAME
    want = int(math.ceil(duration_sec / sec_per_frame))
    return max(2, min(max_frames, want))


def _png_blobs_to_images(blobs: list[bytes]) -> list["Image.Image"]:
    out: list = []
    for blob in blobs:
        try:
            out.append(Image.open(io.BytesIO(blob)).convert("RGB"))
        except Exception:  # noqa: BLE001
            continue
    return out


def extract_video_frames(
    path: str,
    *,
    max_frames: int = 9,
    max_edge: int = FRAME_MAX_EDGE,
    timeout: float = 90.0,
    sec_per_frame: float = TARGET_SEC_PER_FRAME,
    force_count: bool = False,
) -> dict:
    """从视频里等距抽帧。

    Args:
        path: 本地视频路径。
        max_frames: 最多抽几帧。
        max_edge: 单帧最长边。
        timeout: ffmpeg 超时秒数。
        sec_per_frame: 每隔大约多少秒抽一帧（短视频降采样用）。
        force_count: True 表示忽略时长启发式，按 max_frames 抽满。

    Returns:
        {
          ok: bool,                # 是否抽到了画面
          duration_sec: float,
          width: int, height: int,
          vcodec: str|None,
          frames: [(时间秒, PIL.Image)],
          reason: str,             # 失败原因（ok=True 时为空串）
        }
    """
    result = {
        "ok": False,
        "duration_sec": 0.0,
        "width": 0,
        "height": 0,
        "vcodec": None,
        "frames": [],
        "reason": "",
    }
    if Image is None:
        result["reason"] = "Pillow 不可用"
        return result

    meta = probe_media(path, timeout=min(20.0, timeout))
    duration = float(meta.get("duration_sec") or 0.0)
    result.update(
        duration_sec=duration,
        width=int(meta.get("width") or 0),
        height=int(meta.get("height") or 0),
        vcodec=meta.get("vcodec"),
    )
    if not meta.get("has_video"):
        result["reason"] = "这个文件里没有视频流"
        return result

    # 抽几帧：默认按「每 4 秒一帧」的密度，但用户把上限调到比这个密度更高时，
    # 说明他就是要看更细，这时按上限抽满。短视频例外 —— 2 秒的视频抽 24 帧
    # 全是同一张画面，没有信息量，所以短于 DENSE_MIN_DURATION 仍按密度抽。
    suggested = (
        int(math.ceil(duration / sec_per_frame))
        if duration > 0 and sec_per_frame > 0
        else 4
    )
    dense = force_count or (
        max_frames > suggested and duration >= DENSE_MIN_DURATION
    )
    count = pick_frame_count(
        duration,
        max_frames,
        sec_per_frame=sec_per_frame,
        force=dense,
    )

    # fps 滤镜等距出帧：fps = count / duration 时，ffmpeg 会在
    # 0, d/count, 2d/count, ... 这些时刻各取一帧，正好 count 帧。
    if duration > 0:
        fps_expr = f"{count}/{duration:.6f}"
    else:
        fps_expr = "1"

    vf = (
        f"fps={fps_expr},"
        f"scale='min({max_edge},iw)':'min({max_edge},ih)':"
        f"force_original_aspect_ratio=decrease"
    )
    args = [
        "-i", path,
        "-vf", vf,
        "-frames:v", str(count),
        "-f", "image2pipe",
        "-vcodec", "png",
        "-",
    ]
    code, out, err = run_ffmpeg(args, timeout=timeout)
    if code != 0 or not out:
        result["reason"] = f"抽帧失败（ffmpeg 退出码 {code}）{err.strip()[:200]}"
        logger.warning("视频抽帧失败：%s | %s", path, result["reason"])
        return result

    # image2pipe + png 输出的是一串 PNG，按 PNG 签名/结束标记切分
    blobs = _split_png_stream(out)
    images = _png_blobs_to_images(blobs)
    if not images:
        result["reason"] = "抽帧结果为空"
        return result

    # 时间戳按等距推算；fps 滤镜取的是每个区间的起始时刻
    step = (duration / len(images)) if duration > 0 else 0.0
    result["frames"] = [(i * step, img) for i, img in enumerate(images)]
    result["ok"] = True
    return result


def _scale_filter(max_edge: int) -> str:
    """保持比例缩到单边 max_edge 以内；max_edge<=0 表示不缩。"""
    if max_edge and max_edge > 0:
        return (
            f"scale='min({max_edge},iw)':'min({max_edge},ih)':"
            f"force_original_aspect_ratio=decrease"
        )
    return "null"


def extract_frames_at(
    path: str,
    times: list[float],
    *,
    max_edge: int = FRAME_MAX_EDGE,
    timeout: float = 90.0,
    fps: float = 0.0,
    ffmpeg_path: str = "",
) -> dict:
    """按给定时间点抽帧（第二遍，原分辨率）。

    优先用一次 ffmpeg + `select=eq(n,..)` 取全部帧；如果输出数量对不上
    （seek 精度、fps 滤镜边界等），退回逐时间点 `-ss` 抽，保证时间戳与画面
    尽量一致。返回的 `frames` 里时间戳就是传入的 `times`。

    Args:
        path: 视频路径。
        times: 要抽的时间点（秒），升序。
        max_edge: 单帧最长边。
        timeout: 单次 ffmpeg 超时。
        fps: 打分时的解码帧率；用于把时间点换算成帧号。<=0 时直接逐点抽。
        ffmpeg_path: 配置里的 ffmpeg 路径。
    """
    result = {"ok": False, "frames": [], "reason": ""}
    if Image is None:
        result["reason"] = "Pillow 不可用"
        return result
    if not times:
        result["reason"] = "没有要抽的时间点"
        return result
    exe = resolve_ffmpeg(ffmpeg_path)
    if not exe:
        result["reason"] = "ffmpeg 未找到"
        return result

    # 去重 + 夹到非负，保持升序
    clean: list[float] = []
    for t in times:
        t = max(0.0, float(t))
        if not clean or abs(clean[-1] - t) > 1e-6:
            clean.append(t)
    if not clean:
        result["reason"] = "时间点为空"
        return result

    scale = _scale_filter(max_edge)
    if fps and fps > 0:
        idx = [max(0, int(round(t * fps))) for t in clean]
        # 同一个帧号只留一次（时间点很密时可能撞车）
        uniq: list[int] = []
        for i in idx:
            if i not in uniq:
                uniq.append(i)
        expr = "+".join(r"eq(n\,%d)" % i for i in uniq)
        vf = "fps=%s,select='%s',%s" % (fps, expr, scale)
        args = [
            "-i", path,
            "-vf", vf,
            "-vsync", "0",
            "-frames:v", str(len(clean)),
            "-f", "image2pipe",
            "-vcodec", "png",
            "-",
        ]
        code, out, err = run_ffmpeg(args, timeout=timeout)
        if code == 0 and out:
            images = _png_blobs_to_images(_split_png_stream(out))
            if len(images) == len(clean):
                result["ok"] = True
                result["frames"] = list(zip(clean, images))
                return result
            logger.debug(
                "select 抽帧数量对不上（要 %d 张，拿到 %d 张），退回逐点抽",
                len(clean),
                len(images),
            )
        else:
            logger.debug("select 抽帧失败（退出码 %s）：%s", code, err.strip()[:200])

    # 逐时间点兜底。每点一个进程，慢一点，但 6–24 个点可以接受。
    frames: list[tuple[float, "Image.Image"]] = []
    for t in clean:
        args = [
            "-ss", f"{t:.3f}",
            "-i", path,
            "-frames:v", "1",
            "-vf", scale,
            "-f", "image2pipe",
            "-vcodec", "png",
            "-",
        ]
        code, out, _err = run_ffmpeg(args, timeout=min(30.0, timeout))
        if code != 0 or not out:
            continue
        blobs = _split_png_stream(out)
        imgs = _png_blobs_to_images(blobs[:1])
        if imgs:
            frames.append((t, imgs[0]))
    if frames:
        result["ok"] = True
        result["frames"] = frames
    else:
        result["reason"] = "逐点抽帧全部失败"
    return result


_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_IEND = b"IEND\xaeB\x60\x82"


def _split_png_stream(buf: bytes) -> list[bytes]:
    """把连续的 PNG 字节流切成单张 PNG。

    PNG 以 8 字节签名开头、以 IEND 块（含固定 CRC）结束，直接按这两个
    锚点扫描即可，不需要完整解析 chunk。
    """
    blobs: list[bytes] = []
    pos = 0
    n = len(buf)
    while pos < n:
        start = buf.find(_PNG_SIG, pos)
        if start < 0:
            break
        end = buf.find(_IEND, start)
        if end < 0:
            break
        end += len(_IEND)
        blobs.append(buf[start:end])
        pos = end
    return blobs


def grab_cover(path: str, *, max_edge: int = FRAME_MAX_EDGE, timeout: float = 30.0) -> "Image.Image | None":
    """取首帧当封面（抽帧整体失败时的最后兜底）。"""
    if Image is None:
        return None
    vf = (
        f"scale='min({max_edge},iw)':'min({max_edge},ih)':"
        f"force_original_aspect_ratio=decrease"
    )
    code, out, _err = run_ffmpeg(
        ["-i", path, "-frames:v", "1", "-vf", vf, "-f", "image2pipe", "-vcodec", "png", "-"],
        timeout=timeout,
    )
    if code != 0 or not out:
        return None
    blobs = _split_png_stream(out)
    imgs = _png_blobs_to_images(blobs[:1])
    return imgs[0] if imgs else None
