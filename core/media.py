# -*- coding: utf-8 -*-
"""把 GIF / 视频统一转成「若干张宫格图 + 一段文字说明」。

这一层只做纯计算，不碰 AstrBot 的事件对象，方便脱离框架单测。

尺寸策略（为什么有 edge_limit 这个参数）：
  AstrBot 在把图片发给模型之前会过一遍 prepare_request_images，按
  provider_settings.image_compress_options.max_size 再压一次。如果我们的
  宫格图比这个值大，就会被二次重采样 —— 白画的大图反而更糊。所以这里接受
  一个 edge_limit（AstrBot 的实际上限），把画布尺寸压在它以内，一次到位。
"""

from __future__ import annotations

import os
import tempfile

from astrbot.api import logger

from .ffmpeg_path import probe_media, resolve_ffmpeg
from .gif_reader import extract_frames as extract_gif_frames
from .gif_reader import is_gif, probe_gif, sample_indices
from . import selector
from .grid import MIN_LEGIBLE_CELL_W, compose_grid, single_png
from .video_reader import extract_frames_at, extract_video_frames, grab_cover, is_video_path


def human_size(n: int) -> str:
    """把字节数变成人能读的大小。"""
    if n < 1024:
        return str(n) + " B"
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%.1f MB" % (n / 1024.0 / 1024.0)


def fmt_sec(sec: float) -> str:
    """把秒数变成人能读的时长。"""
    if sec < 0:
        sec = 0.0
    if sec < 1:
        return "%.0f 毫秒" % (sec * 1000)
    if sec < 60:
        return "%.2f 秒" % sec
    m = int(sec // 60)
    s = sec - m * 60
    return "%d 分 %.1f 秒" % (m, s)


def _grid_count_word(n: int) -> str:
    """把宫格张数说成人话，插进说明文字里。"""
    if n <= 1:
        return "这张图"
    return "这 %d 张图（按顺序依次对应时间先后）" % n


def _layout_sentence(plans: list[dict]) -> str:
    """把实际布局说清楚：几列几行、每格多大、字够不够看清。

    为什么要说「每格多大」：单格越小，图里的文字越读不准。与其让模型
    （和用户）误以为格子越多看得越清，不如把真实像素数摆出来。
    """
    if not plans:
        return ""
    p = plans[0]
    parts = ["每张 %d 列 × %d 行" % (p["cols"], p["rows"])]
    parts.append("单格约 %d×%d 像素" % (p["cell_w"], p["cell_h"]))
    text = "，".join(parts)
    if not p.get("legible", True):
        text += (
            "（单格小于 %d 像素，图里的小字/字幕可能看不清，"
            "只能看个大概动作和场景）" % MIN_LEGIBLE_CELL_W
        )
    return text


def compose_grids(
    images: list,
    times: list[float] | None,
    *,
    columns: int = 0,
    cells_per_grid: int = 0,
    max_images: int = 1,
    max_edge: int = 0,
    edge_limit: int = 0,
    show_labels: bool = True,
    plans: list[dict] | None = None,
) -> list[bytes]:
    """把多帧拆成若干张宫格图。

    为什么要拆：单张宫格塞太多格子，每格就小到看不清；塞太少又抓不住
    动作。所以按 cells_per_grid 切块，每块单独拼一张，最多 max_images 张。

    注意：模型的视觉预算是按「每张图」算的（实测每张约 750~1070 token，
    与图多大几乎无关），多出一张图才会多花一份预算。所以「多出几张图」
    是唯一真正能加信息量的杠杆，往一张图里硬塞格子只是让格子变小。

    Args:
        images: PIL.Image 列表。
        times: 与 images 等长的时间戳（秒）。
        columns: 每张宫格的列数，0 = 自动。
        cells_per_grid: 每张宫格最多几格；<=0 表示不拆（全塞一张）。
        max_images: 最多出几张图；<=0 当 1。
        max_edge: 每张图最长边，0 = 自动。
        edge_limit: 外部上限（AstrBot 图片压缩上限），0 = 不限制。
        show_labels: 是否标时间戳。
        plans: 传入列表时，把每张图的实际布局参数追加进去。

    Returns:
        PNG 字节列表，可能为空。
    """
    if not images:
        return []
    total = len(images)
    per = int(cells_per_grid or 0)
    if per <= 0 or per >= total:
        per = total
        limit = 1
    else:
        limit = max(1, int(max_images or 1))
        # 均衡拆图：9 帧 / 每张 4 格不该切成 4+4+1（最后一张只有一个格子，
        # 既浪费一张图的 token 又难看），应该切成 3+3+3。
        chunks_needed = (total + per - 1) // per
        chunks = min(limit, chunks_needed)
        per = (total + chunks - 1) // chunks
    out: list[bytes] = []
    for start in range(0, total, per):
        if len(out) >= limit:
            break
        chunk = images[start:start + per]
        chunk_times = None
        if times:
            chunk_times = list(times[start:start + per])
        info: dict = {}
        png = compose_grid(
            chunk,
            chunk_times,
            columns=columns,
            max_edge=max_edge,
            edge_limit=edge_limit,
            show_labels=show_labels,
            info=info,
        )
        if png:
            out.append(png)
            if plans is not None and info:
                plans.append(info)
    return out


def describe_gif(
    data: bytes,
    *,
    max_frames: int = 9,
    columns: int = 0,
    max_edge: int = 0,
    edge_limit: int = 0,
    show_labels: bool = True,
    cells_per_grid: int = 0,
    max_images: int = 1,
) -> dict:
    """解析 GIF，产出宫格图与文字说明。

    Args:
        data: GIF 字节。
        max_frames: 最多抽几帧。
        columns: 宫格列数，<=0 自动。
        max_edge: 输出图最长边，0 = 自动。
        edge_limit: 外部上限（AstrBot 图片压缩上限），0 = 不限制。
        show_labels: 是否标时间戳。
        cells_per_grid: 每张宫格最多几格，<=0 不拆。
        max_images: 最多出几张宫格图。

    Returns:
        dict: ok / pngs / png / note / meta。pngs 是 PNG 字节列表，
        png 是第一张（没有则为 None，为兼容单图调用方保留）。
    """
    if not is_gif(data):
        return {"ok": False, "pngs": [], "png": None, "note": "这不是一个 GIF 文件。", "meta": {}}

    info = probe_gif(data)
    frames_total = int(info.get("frames") or 0)
    duration_ms = int(info.get("duration_ms") or 0)
    loop = info.get("loop")
    width = int(info.get("width") or 0)
    height = int(info.get("height") or 0)

    head = "[GIF] %d×%d，共 %d 帧，总时长 %s，文件 %s" % (
        width,
        height,
        frames_total,
        fmt_sec(duration_ms / 1000.0),
        human_size(len(data)),
    )
    if loop is None:
        head += "，不循环"
    elif int(loop) == 0:
        head += "，无限循环"
    else:
        head += "，循环 %d 次" % int(loop)

    if frames_total <= 1:
        png = None
        try:
            import io as _io

            from PIL import Image

            with Image.open(_io.BytesIO(data)) as im:
                png = single_png(im.convert("RGB"), max_edge=max_edge, edge_limit=edge_limit)
        except Exception as exc:  # noqa: BLE001
            logger.debug("静态 GIF 解码失败：%s", exc)
        note = head + "。这是一张静态图，没有动画帧。"
        pngs = [png] if png else []
        return {"ok": png is not None, "pngs": pngs, "png": png, "note": note, "meta": info}

    picked = extract_gif_frames(data, max_frames=max_frames, max_edge=max_edge or 0)
    if not picked:
        logger.warning("GIF 抽帧失败，尝试用 ffmpeg 取首帧")
        png = _ffmpeg_first_frame(data, max_edge=max_edge or 640)
        note = head + "。抽帧失败，只附上了首帧。"
        pngs = [png] if png else []
        return {"ok": png is not None, "pngs": pngs, "png": png, "note": note, "meta": info}

    times = [t for (_i, t, _im) in picked]
    images = [im for (_i, _t, im) in picked]
    plans: list[dict] = []
    pngs = compose_grids(
        images,
        times,
        columns=columns,
        cells_per_grid=cells_per_grid,
        max_images=max_images,
        max_edge=max_edge,
        edge_limit=edge_limit,
        show_labels=show_labels,
        plans=plans,
    )
    if not pngs:
        png = single_png(images[0], max_edge=max_edge, edge_limit=edge_limit)
        note = head + "。宫格拼图失败，只附上了首帧。"
        pngs = [png] if png else []
        return {"ok": png is not None, "pngs": pngs, "png": png, "note": note, "meta": info}

    idx_desc = "、".join(str(i) for i in sample_indices(frames_total, len(picked)))
    note = (
        head
        + "。下面%s按时间顺序等距抽取了 %d 帧（第 %s 帧）" % (_grid_count_word(len(pngs)), len(picked), idx_desc)
        + ("，%s" % _layout_sentence(plans) if plans else "")
        + "。每格左上角标注了该帧在动画里的时间点，请按格子顺序理解动作变化。"
    )
    return {"ok": True, "pngs": pngs, "png": pngs[0], "note": note, "meta": info}


def _ffmpeg_first_frame(data: bytes, *, max_edge: int = 640) -> bytes | None:
    """GIF 用 ffmpeg 取首帧（Pillow 失败时的兜底）。"""
    from .ffmpeg_path import run_ffmpeg
    from .video_reader import _png_blobs_to_images, _split_png_stream

    vf = (
        "scale='min(%d,iw)':'min(%d,ih)':force_original_aspect_ratio=decrease"
        % (max_edge, max_edge)
    )
    code, out, _err = run_ffmpeg(
        [
            "-i", "pipe:0",
            "-frames:v", "1",
            "-vf", vf,
            "-f", "image2pipe",
            "-vcodec", "png",
            "-",
        ],
        timeout=20.0,
        input_bytes=data,
    )
    if code != 0 or not out:
        return None
    imgs = _png_blobs_to_images(_split_png_stream(out)[:1])
    return single_png(imgs[0], max_edge=max_edge) if imgs else None


def describe_video(
    path: str,
    *,
    conf: dict | None = None,
    edge_limit: int = 0,
    # 兼容旧调用方：conf 为空时用这些参数，行为等同旧版等距抽帧
    max_frames: int = 9,
    columns: int = 0,
    max_edge: int = 0,
    show_labels: bool = True,
    timeout: float = 90.0,
    max_duration_sec: int = 1800,
    cells_per_grid: int = 0,
    max_images: int = 1,
    sec_per_frame: float = 0.0,
    select_mode: str = "uniform",
    quality_tier: str = "low",
    decode_fps: int = 0,
    cut_abs: int = 0,
    cut_min_gap_ms: int = 0,
    integral_seconds: int = 0,
    ffmpeg_path: str = "",
) -> dict:
    """解析视频，产出宫格图与文字说明。

    默认走「变化分选帧」：先按档位把视频解成小图逐帧打分，挑出硬切、
    积分补帧和兜底帧，再按原分辨率抽那几帧拼宫格。等距抽帧仍保留：
    `select_mode="uniform"`、超时长、或打分失败时自动降级。

    Args:
        path: 本地视频路径。
        conf: 面板配置字典；给了它就忽略下面那组兼容参数。
        edge_limit: AstrBot 图片压缩上限，0 = 不限制。
        其余参数: 兼容旧调用方（conf 为空时生效）。

    Returns:
        dict: ok / pngs / png / note / meta。
    """
    if not os.path.isfile(path):
        return {"ok": False, "pngs": [], "png": None, "note": "视频文件不存在：%s" % path, "meta": {}}

    if conf is None:
        conf = {
            "quality_tier": quality_tier,
            "select_mode": select_mode,
            "video_max_frames": max_frames,
            "video_grid_columns": columns,
            "video_cells_per_grid": cells_per_grid,
            "max_images": max_images,
            "image_max_edge": max_edge,
            "video_max_duration_sec": max_duration_sec,
            "video_timeout_sec": timeout,
            "video_sec_per_frame": sec_per_frame,
            "decode_fps": decode_fps,
            "cut_abs": cut_abs,
            "cut_min_gap_ms": cut_min_gap_ms,
            "integral_seconds": integral_seconds,
            "show_labels": show_labels,
            "ffmpeg_path": ffmpeg_path,
        }
    opts = selector.resolve_options(conf)

    if not resolve_ffmpeg(opts["ffmpeg_path"]):
        return {
            "ok": False,
            "pngs": [],
            "png": None,
            "note": (
                "[视频] 收到视频，但本机没有可用的 ffmpeg，无法抽帧看画面。"
                "（GIF 不受影响，走 Pillow 解码。）"
            ),
            "meta": {},
        }

    size = os.path.getsize(path)
    probe = probe_media(path, timeout=min(20.0, float(opts["timeout_sec"])))
    duration = float(probe.get("duration_sec") or 0.0)
    width = int(probe.get("width") or 0)
    height = int(probe.get("height") or 0)
    vcodec = probe.get("vcodec")

    head = "[视频] %s" % os.path.basename(path)
    if width and height:
        head += "，%d×%d" % (width, height)
    if duration:
        head += "，时长 %s" % fmt_sec(duration)
    if vcodec:
        head += "，编码 %s" % vcodec
    head += "，文件 %s" % human_size(size)

    if not probe.get("has_video"):
        return {
            "ok": False,
            "pngs": [],
            "png": None,
            "note": head + "。这个文件里没有视频流，无法抽帧。",
            "meta": {"duration_sec": duration},
        }

    selection = selector.select_video_frames(path, opts, probe=probe)
    frames: list = []
    used_mode = "uniform"
    reason = ""
    stats: dict = {}
    picks: list = []

    if selection.get("ok"):
        used_mode = str(selection.get("mode") or "uniform")
        reason = str(selection.get("reason") or "")
        stats = dict(selection.get("stats") or {})
        picks = list(selection.get("picks") or [])
        extracted = extract_frames_at(
            path,
            list(selection.get("times") or []),
            max_edge=int(opts["max_edge"]),
            timeout=float(opts["timeout_sec"]),
            fps=float(opts["decode_fps"]) if used_mode != "uniform" else 0.0,
            ffmpeg_path=str(opts["ffmpeg_path"]),
        )
        if extracted.get("ok"):
            frames = list(extracted.get("frames") or [])
        else:
            reason = "选中帧抽图失败（%s）" % (extracted.get("reason") or "未知原因")
    else:
        reason = str(selection.get("reason") or "未知原因")

    # 变化分选失败 / 选中帧抽图失败：退回底座原来的等距抽帧
    if not frames:
        out = extract_video_frames(
            path,
            max_frames=min(12, int(opts["max_frames"])),
            max_edge=int(opts["max_edge"]) or 480,
            timeout=float(opts["timeout_sec"]),
            sec_per_frame=float(opts["sec_per_frame"]),
        )
        if out.get("ok"):
            frames = list(out.get("frames") or [])
            used_mode = "uniform"
            picks = []
            stats = {"decoded": 0, "cuts": 0, "marks": 0, "floors": 0, "dups": 0, "frames": len(frames)}
            reason = "变化分选帧不可用，已降级为等距抽帧（%s）" % reason
        else:
            cover = grab_cover(path, max_edge=int(opts["max_edge"]) or 480, timeout=min(30.0, float(opts["timeout_sec"])))
            png = single_png(cover, max_edge=int(opts["max_edge"]), edge_limit=edge_limit) if cover is not None else None
            note = head + "。抽帧失败（%s）" % (reason or out.get("reason") or "未知原因")
            note += "，只附上了首帧。" if png else "，无法看到画面，只能给出元信息层面的判断。"
            pngs = [png] if png else []
            return {
                "ok": png is not None,
                "pngs": pngs,
                "png": png,
                "note": note,
                "meta": {"duration_sec": duration, "width": width, "height": height, "vcodec": vcodec},
            }

    times = [float(t) for (t, _im) in frames]
    images = [im for (_t, im) in frames]
    plans: list[dict] = []
    pngs = compose_grids(
        images,
        times,
        columns=int(opts["grid_columns"]),
        cells_per_grid=int(opts["cells_per_grid"]),
        max_images=int(opts["max_images"]),
        max_edge=int(opts["max_edge"]),
        edge_limit=edge_limit,
        show_labels=bool(opts["show_labels"]),
        plans=plans,
    )
    if not pngs:
        png = single_png(images[0], max_edge=int(opts["max_edge"]), edge_limit=edge_limit)
        note = head + "。宫格拼图失败，只附上了首帧。"
        pngs = [png] if png else []
        return {
            "ok": png is not None,
            "pngs": pngs,
            "png": png,
            "note": note,
            "meta": {"duration_sec": duration, "width": width, "height": height, "vcodec": vcodec},
        }

    if used_mode == "uniform":
        note = (
            head
            + "。下面%s按时间顺序等距抽取了 %d 帧" % (_grid_count_word(len(pngs)), len(images))
            + ("，%s" % _layout_sentence(plans) if plans else "")
            + "。每格左上角标注了该帧在视频里的时间点，请结合用户的问题，按格子顺序理解画面变化与情节推进，并给出分析或评价。"
        )
        if reason:
            note += "（%s）" % reason
    else:
        # 只统计最终留下来的帧，避免「候选 21 个硬切、实际只展示 6 帧」这种误导。
        shown = {"cut": 0, "mark": 0, "floor": 0, "fill": 0, "start": 0, "end": 0, "other": 0}
        for pick in picks:
            via = str((pick or {}).get("via") or "other")
            shown[via if via in shown else "other"] += 1
        detail = "硬切 %d、积分补帧 %d、静止兜底 %d、首尾 %d" % (
            shown["cut"],
            shown["mark"],
            shown["floor"],
            shown["start"] + shown["end"],
        )
        if shown["fill"]:
            detail += "、补位 %d" % shown["fill"]
        if shown["other"]:
            detail += "、其他 %d" % shown["other"]
        if stats.get("dups"):
            detail += "、去重跳过 %d" % int(stats.get("dups") or 0)
        mode_word = "只保留切点" if used_mode == "scene" else "变化分选"
        note = (
            head
            + "。下面%s按画面%s，共 %d 帧（%s）" % (_grid_count_word(len(pngs)), mode_word, len(images), detail)
            + ("，%s" % _layout_sentence(plans) if plans else "")
            + "。每格左上角标注了该帧在视频里的时间点，请结合用户的问题，按格子顺序理解画面变化与情节推进，并给出分析或评价。"
        )
        if reason:
            note += "（%s）" % reason

    return {
        "ok": True,
        "pngs": pngs,
        "png": pngs[0],
        "note": note,
        "meta": {
            "duration_sec": duration,
            "width": width,
            "height": height,
            "vcodec": vcodec,
            "mode": used_mode,
            "tier": opts["tier"],
            "stats": stats,
            "picks": picks,
            "times": times,
        },
    }


def save_png_temp(png: bytes, *, prefix: str = "media_reader_") -> str | None:
    """把 PNG 字节写到临时文件，返回绝对路径。

    Args:
        png: PNG 字节。
        prefix: 文件名前缀。

    Returns:
        str | None: 绝对路径；写盘失败返回 None。
    """
    if not png:
        return None
    try:
        fd, path = tempfile.mkstemp(prefix=prefix, suffix=".png")
        with os.fdopen(fd, "wb") as fh:
            fh.write(png)
        return path
    except Exception as exc:  # noqa: BLE001
        logger.warning("临时 PNG 写盘失败：%s", exc)
        return None


def read_file_bytes(path: str, *, limit: int = 64 * 1024 * 1024) -> bytes | None:
    """读文件字节，超过 limit 直接拒绝（防止几百 MB 的 GIF 打满内存）。"""
    try:
        if os.path.getsize(path) > limit:
            logger.warning("文件超过 %s，拒绝读取：%s", human_size(limit), path)
            return None
        with open(path, "rb") as fh:
            return fh.read()
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取文件失败 %s：%s", path, exc)
        return None


def sniff_kind(path: str) -> str:
    """判断路径是 gif / video / image / unknown。"""
    if is_video_path(path):
        return "video"
    try:
        with open(path, "rb") as fh:
            head = fh.read(6)
    except Exception:  # noqa: BLE001
        return "unknown"
    if head in (b"GIF87a", b"GIF89a"):
        return "gif"
    return "image"
