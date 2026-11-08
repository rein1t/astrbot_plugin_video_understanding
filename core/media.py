# -*- coding: utf-8 -*-
"""把视频转成「若干张宫格图 + 一段文字说明」。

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

try:
    from PIL import Image
except Exception:  # noqa: BLE001
    Image = None  # type: ignore

from .ffmpeg_path import probe_media, resolve_ffmpeg
from . import selector, transcript
from .grid import MIN_LEGIBLE_CELL_W, compose_grid, single_png
from .video_reader import extract_frames_at, extract_video_frames, grab_cover


def fit_image_bytes(data: bytes, max_bytes: int) -> tuple[bytes, str]:
    """把一张图压到字节预算以内，返回 (字节, 扩展名)。

    顺序：PNG 原样 → JPEG q=85 → JPEG q=70 → 逐次缩边（每次 0.85）重编
    JPEG。只压超出预算的图；预算内不动，避免无谓的再编码损失。缩小边长
    不省 token（视觉编码按 42px patch 计费），所以先降质量、后降尺寸。

    Args:
        data: 原始 PNG 字节。
        max_bytes: 预算（字节）；<=0 表示不限。

    Returns:
        (bytes, "png" | "jpg")；解码失败时原样返回 PNG。
    """
    if not data or max_bytes <= 0 or len(data) <= max_bytes:
        return data, "png"
    if Image is None:
        return data, "png"
    try:
        import io

        im = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception as exc:  # noqa: BLE001
        logger.debug("字节预算：图片解码失败，保持原样：%s", exc)
        return data, "png"

    best = data
    best_ext = "png"

    def _jpeg(img) -> bytes:
        import io

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=70, optimize=True)
        return buf.getvalue()

    for quality in (85, 70):
        try:
            import io

            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True)
            out = buf.getvalue()
        except Exception:  # noqa: BLE001
            continue
        if len(out) < len(best) or best_ext == "png":
            best, best_ext = out, "jpg"
        if len(out) <= max_bytes:
            return out, "jpg"

    cur = im
    for _ in range(12):
        w, h = cur.size
        if max(w, h) <= 320:
            break
        cur = cur.resize((max(1, int(w * 0.85)), max(1, int(h * 0.85))), Image.LANCZOS)
        try:
            out = _jpeg(cur)
        except Exception:  # noqa: BLE001
            break
        best, best_ext = out, "jpg"
        if len(out) <= max_bytes:
            return out, "jpg"
    return best, best_ext


def _apply_byte_budget(
    pngs: list[bytes], max_bytes: int
) -> tuple[list[bytes], list[str]]:
    """对一组宫格图逐张执行字节预算，返回 (图, 格式) 两个等长列表。"""
    if not pngs:
        return [], []
    if max_bytes <= 0:
        return list(pngs), ["png"] * len(pngs)
    out: list[bytes] = []
    formats: list[str] = []
    for png in pngs:
        data, ext = fit_image_bytes(png, max_bytes)
        out.append(data)
        formats.append(ext)
    return out, formats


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
    captions: list[str | None] | None = None,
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
        captions: 与 images 等长的台词，贴到对应格子的角标下面；None = 无台词。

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
        # 先塞满再拆：从第一张开始按 cells_per_grid 装满，最后一张装余数。
        # 9 帧 / 每张 4 格 → 4+4+1（旧版均衡成 3+3+3，白白少发两张图的信息量）。
        # 只有张数会超过 max_images 时才退回均分，否则会丢帧。
        chunks_needed = (total + per - 1) // per
        if chunks_needed > limit:
            per = (total + limit - 1) // limit
    out: list[bytes] = []
    for start in range(0, total, per):
        if len(out) >= limit:
            break
        chunk = images[start:start + per]
        chunk_times = None
        if times:
            chunk_times = list(times[start:start + per])
        chunk_captions = None
        if captions:
            chunk_captions = list(captions[start:start + per])
        info: dict = {}
        png = compose_grid(
            chunk,
            chunk_times,
            columns=columns,
            max_edge=max_edge,
            edge_limit=edge_limit,
            show_labels=show_labels,
            info=info,
            captions=chunk_captions,
        )
        if png:
            out.append(png)
            if plans is not None and info:
                plans.append(info)
    return out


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
    cues: list | None = None,
) -> dict:
    """解析视频，产出宫格图与文字说明。

    默认走「变化分选帧」：先按档位把视频解成小图逐帧打分，挑出硬切、
    积分补帧和兜底帧，再按原分辨率抽那几帧拼宫格。等距抽帧仍保留：
    `select_mode="uniform"`、超时长、或打分失败时自动降级。

    Args:
        path: 本地视频路径。
        conf: 面板配置字典；给了它就忽略下面那组兼容参数。
        edge_limit: AstrBot 图片压缩上限，0 = 不限制。
        cues: 带时间的字幕/转写片段；按时间窗贴到对应帧的角标下面。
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
                "请确认 imageio-ffmpeg 已安装，或在插件配置里填 ffmpeg_path。"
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
            if png:
                png, _ext = fit_image_bytes(
                    png, int(opts.get("image_max_bytes") or 0) * 1024
                )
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
    # 台词贴帧：把每句按时间窗分给覆盖它的那一帧，渲染在角标下面。
    # 失败只记日志，宫格照常出（文字增强永远是锦上添花）。
    captions = None
    if cues:
        try:
            captions = transcript.assign_cues_to_frames(
                cues,
                times,
                max_chars=int((conf or {}).get("transcript_max_chars") or 2000),
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("视频理解：台词贴帧失败（不影响画面）：%s", exc)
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
        captions=captions,
    )
    max_bytes = int(opts.get("image_max_bytes") or 0) * 1024
    pngs, formats = _apply_byte_budget(pngs, max_bytes)
    if not pngs:
        png = single_png(images[0], max_edge=int(opts["max_edge"]), edge_limit=edge_limit)
        pngs, _formats = _apply_byte_budget([png] if png else [], max_bytes)
        png = pngs[0] if pngs else None
        note = head + "。宫格拼图失败，只附上了首帧。"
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
            "image_formats": formats,
        },
    }


def save_png_temp(png: bytes, *, prefix: str = "media_reader_") -> str | None:
    """把图片字节写到临时文件，返回绝对路径。

    字节预算可能把图转成 JPEG，所以后缀按文件头判断（JPEG 的 FF D8 FF），
    不能让 .png 后缀配 JPEG 内容——有的客户端会按后缀解析。

    Args:
        png: PNG 或 JPEG 字节。
        prefix: 文件名前缀。

    Returns:
        str | None: 绝对路径；写盘失败返回 None。
    """
    if not png:
        return None
    try:
        suffix = ".jpg" if png[:3] == b"\xff\xd8\xff" else ".png"
        fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
        with os.fdopen(fd, "wb") as fh:
            fh.write(png)
        return path
    except Exception as exc:  # noqa: BLE001
        logger.warning("临时图片写盘失败：%s", exc)
        return None
