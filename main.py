# -*- coding: utf-8 -*-
"""AstrBot 插件：视频理解（GIF / 视频）。

背景：AstrBot 原生对视频只把一段文字 "[Video Attachment: name x.mp4, path ...]"
塞给模型，模型其实看不到画面；GIF 虽然会走自带的三宫格，但没有时间戳、没有
帧数/时长说明，模型只能猜。本插件把 QQ Agent 那套 GIF / 视频阅读能力搬过来：

  1. 自动注入（on_llm_request 钩子）
     用户发来的 GIF / 视频在请求模型之前就被处理好 —— 抽帧、拼宫格、标注
     时间点、附一段元信息说明，直接塞进本次请求。模型无需任何工具调用。
  2. AI 工具（read_gif / read_video）
     聊天里可以让 Bot 主动读取某个本地路径或链接的 GIF / 视频。
  3. /vustatus 指令
     查看 ffmpeg 是否找到、当前配置，装机时自检用。

设计纪律（都是踩过的坑）：
  - initialize() 里不发任何网络请求、不 spawn 进程：AstrBot 启动时插件初始化
    是串行的，卡住会拖死整个启动。ffmpeg 探测改成首次使用时懒加载。
  - 所有同步重活（ffmpeg、Pillow）一律丢 asyncio.to_thread，外层再套
    asyncio.wait_for 超时，绝不让一个坏文件卡死事件循环。
  - 配置全部经过 _cfg_int / _cfg_str / _cfg_bool 钳制，用户把配置写成
    null / "abc" / 负数都不会炸。

关于 token 的一个实测事实（决定了默认配置怎么给）：
  模型的视觉预算按「每张图」算，单图约 750~1070 token 封顶，跟图片尺寸、
  格数几乎无关；多一张图才多一份预算。而单格宽度低于约 240 px 时图里的小字
  就读不准了。所以默认值刻意选「12 帧塞进一张 4×3 的图」（单格 480 px，
  既看得清又只花一张图的预算），而不是「把 40 帧硬塞进一张大图」。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from pathlib import Path

import mcp.types

import astrbot.api.star as star
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Reply, Video
from astrbot.api.provider import ProviderRequest
from astrbot.core.agent.message import ImageURLPart, TextPart
from astrbot.core.config.astrbot_config import AstrBotConfig

from .core import links as links_mod
from .core import media as media_mod
from .core import sessions as sessions_mod
from .core import selector
from .core import vision
from .core.ffmpeg_path import resolve_ffmpeg
from .core.gif_reader import is_gif
from .core.grid import EDGE_CEILING, MIN_LEGIBLE_CELL_W
from .core.video_reader import is_video_path

# 同时处理的媒体数量上限：一个消息里塞 10 个视频时不至于把 CPU 打满。
_MAX_CONCURRENCY = 1

# 单个媒体文件的读取上限（GIF 超过这个大小基本是恶搞/攻击）。
_MAX_GIF_BYTES = 32 * 1024 * 1024

# 单个媒体最多抽几帧（配置里再往上调也不会超过这个硬上限，
# 否则一次抽 200 帧会把内存和 token 都打爆）。
_MAX_FRAMES = 48

# 单张宫格最多几格。实测 32 格是坏档位（行太多，模型基本放弃逐格读），
# 24 格是能稳住的最高值。
_MAX_CELLS_PER_GRID = 24

# 自动模式（image_max_edge=0）下我们想要的画布最长边。实测模型在 2048 宽
# 以上就不再涨 token，再大纯属浪费带宽。
_AUTO_EDGE_WANT = 2048

# 插件名与内置链接缓存目录：B 站/抖音解析结果落在 data/plugin_data/<插件>/link_cache。
_PLUGIN_NAME = "astrbot_plugin_video_understanding"
_LINK_CACHE_DIR = "link_cache"
_LINK_CACHE_DAYS = 7

# 会话级「链接解析」开关（/开启解析、/关闭解析）落盘的文件名，
# 与 link_cache 同级：data/plugin_data/<插件名>/sessions.json。
_SESSION_STATE_FILE = "sessions.json"


def _component_texts(comp) -> list[str]:
    """把消息段里可读的文字/卡片 JSON 抽出来（找链接用）。

    QQ 的分享卡片是 Json 段，链接藏在卡片字段里（如 qqdocurl），
    所以这里把整个 data 序列化后一并交给链接提取。
    """
    text = getattr(comp, "text", None)
    if isinstance(text, str) and text.strip():
        return [text]
    data = getattr(comp, "data", None)
    if isinstance(data, dict):
        try:
            return [json.dumps(data, ensure_ascii=False)]
        except (TypeError, ValueError):
            return []
    return []


def _effective_frames(want: int, opts: dict, key: str = "cells_per_grid") -> int:
    """把「想抽几帧」压到「真正能装下的帧数」以内。

    拆图后总容量 = 每张宫格格数 × 最多几张图。多抽的帧拼不进任何一张图，
    白白多解一遍码，所以这里先砍掉。
    """
    capacity = int(opts.get(key) or 0) * int(opts.get("max_images") or 1)
    if capacity <= 0:
        return want
    return max(2, min(want, capacity))


def _cfg_int(cfg, key: str, default: int, lo: int, hi: int) -> int:
    """读整数配置，任何脏值都退回默认值并夹到 [lo, hi]。"""
    try:
        raw = cfg.get(key, default) if cfg is not None else default
        if isinstance(raw, bool):
            return default
        val = int(raw)
    except Exception:  # noqa: BLE001
        return default
    return max(lo, min(hi, val))


def _cfg_bool(cfg, key: str, default: bool) -> bool:
    """读布尔配置，接受 true/false/1/0/yes/no 等写法。"""
    try:
        raw = cfg.get(key, default) if cfg is not None else default
    except Exception:  # noqa: BLE001
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on", "y")
    return default


def _cfg_str(cfg, key: str, default: str = "") -> str:
    """读字符串配置，None 当空串。"""
    try:
        raw = cfg.get(key, default) if cfg is not None else default
    except Exception:  # noqa: BLE001
        return default
    if raw is None:
        return default
    return str(raw)


def _read_global_image_limit(cfg) -> int:
    """读 AstrBot 全局的图片压缩上限（provider_settings.image_compress_options.max_size）。"""
    try:
        opts = (cfg.get("provider_settings") or {}).get("image_compress_options") or {}
        return int(opts.get("max_size") or 0)
    except Exception:  # noqa: BLE001
        return 0


class VideoUnderstandingPlugin(star.Star):
    """GIF / 视频阅读插件。"""

    def __init__(self, context: star.Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config
        self._sem = asyncio.Semaphore(_MAX_CONCURRENCY)
        self._ffmpeg_ready = False
        self._cache: dict[tuple, dict] = {}
        # 同一条消息可能被 agent 循环多次请求，链接只解析一次，避免重复下载。
        self._link_cache: dict[str, tuple[list[str], list[str], dict[str, str]]] = {}
        # 同一条消息的解析在途任务（on_message 与 on_llm_request 共用）。
        self._link_tasks: dict[str, asyncio.Task] = {}
        # 会话级链接解析开关：umo -> False 表示该会话关掉了；缺省 = 开。
        self._session_links: dict[str, bool] = {}
        self._edge_limit_cache: int | None = None
        self._edge_limit_key: int | None = None
        self._limit_raised_to = 0

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def initialize(self) -> None:
        """插件加载：只做轻量检查 + 预热图片压缩上限，绝不做网络请求、绝不 spawn 进程。

        AstrBot 启动时插件初始化是串行的，这里卡住会拖死整个启动，所以
        initialize() 里唯一允许的写操作就是改一个整数配置（约 5 毫秒）。
        """
        logger.info(
            "视频理解插件已加载：GIF=%s，视频=%s，链接解析=%s（内置），自动注入=%s",
            _cfg_bool(self.config, "enable_gif", True),
            _cfg_bool(self.config, "enable_video", True),
            _cfg_bool(self.config, "enable_link_parse", True),
            _cfg_bool(self.config, "auto_inject", True),
        )
        try:
            self._cleanup_link_cache(self._link_cache_dir())
        except Exception as exc:  # noqa: BLE001
            logger.debug("视频理解：清理链接缓存失败（不影响使用）：%s", exc)
        self._load_session_links()
        # 预热图片压缩上限。AstrBot 是在调用 on_llm_request 钩子「之前」就把
        # image_compress_options.max_size 读进局部变量的，所以我们等到第一次
        # 真处理媒体时才抬升已经来不及 —— 第一张宫格图仍会被压回 1280，每格
        # 从 480 px 掉到 320 px。这里在加载时先算一次（只改一个整数 + 落盘一个
        # 几十 KB 的 json），保证用户发的第一张图就是清楚的。
        try:
            self._edge_limit(self._opts())
        except Exception as exc:  # noqa: BLE001
            logger.debug("预热图片压缩上限失败（不影响使用）：%s", exc)

    async def terminate(self) -> None:
        """插件卸载时清缓存。"""
        self._cache.clear()

    # ------------------------------------------------------------------
    # ffmpeg 懒加载
    # ------------------------------------------------------------------
    async def _ensure_ffmpeg(self) -> str | None:
        """首次使用时才去探测 ffmpeg（imageio-ffmpeg 首次调用可能会解压）。"""
        if self._ffmpeg_ready:
            return resolve_ffmpeg(_cfg_str(self.config, "ffmpeg_path", ""))
        configured = _cfg_str(self.config, "ffmpeg_path", "")
        try:
            exe = await asyncio.wait_for(
                asyncio.to_thread(resolve_ffmpeg, configured), timeout=120.0
            )
        except asyncio.TimeoutError:
            logger.warning("ffmpeg 探测超时（120s），视频抽帧暂不可用")
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("ffmpeg 探测失败：%s", exc)
            return None
        self._ffmpeg_ready = True
        return exe

    # ------------------------------------------------------------------
    # 配置快照
    # ------------------------------------------------------------------
    def _opts(self) -> dict:
        """把当前配置读成一份带钳制的快照。

        视频相关先交给 selector.resolve_options 按精度档位展开，再回填到
        旧字段名，保证 _process_gif / /vustatus 这些地方不用跟着改。
        """
        raw = self.config
        eff = selector.resolve_options(raw)
        link_quality = (_cfg_str(raw, "link_quality", "480p") or "").strip().lower()
        if link_quality not in ("360p", "480p", "720p", "1080p"):
            link_quality = "480p"
        return {
            "enable_gif": _cfg_bool(raw, "enable_gif", True),
            "enable_video": _cfg_bool(raw, "enable_video", True),
            "enable_link_parse": _cfg_bool(raw, "enable_link_parse", True),
            "send_link_video": _cfg_bool(raw, "send_link_video", True),
            "link_timeout": _cfg_int(raw, "link_timeout", 90, 30, 600),
            "link_quality": link_quality,
            "link_max_mb": _cfg_int(raw, "link_max_mb", 80, 10, 300),
            "link_max_minutes": _cfg_int(raw, "link_max_minutes", 10, 1, 60),
            "bili_cookies": _cfg_str(raw, "bili_cookies", "").strip(),
            "douyin_cookies": _cfg_str(raw, "douyin_cookies", "").strip(),
            "auto_inject": _cfg_bool(raw, "auto_inject", True),
            "gif_max_frames": _cfg_int(raw, "gif_max_frames", 12, 2, _MAX_FRAMES),
            "gif_grid_columns": _cfg_int(raw, "gif_grid_columns", 0, 0, 6),
            "gif_cells_per_grid": _cfg_int(
                raw, "gif_cells_per_grid", 9, 0, _MAX_CELLS_PER_GRID
            ),
            "video_max_frames": eff["max_frames"],
            "video_grid_columns": eff["grid_columns"],
            "video_cells_per_grid": eff["cells_per_grid"],
            "max_images": eff["max_images"],
            "image_max_edge": eff["max_edge"],
            "video_sec_per_frame": int(eff["sec_per_frame"]),
            "video_max_duration_sec": eff["max_duration_sec"],
            "video_timeout_sec": eff["timeout_sec"],
            "show_labels": _cfg_bool(raw, "show_labels", True),
            "raise_image_compress_limit": _cfg_bool(
                raw, "raise_image_compress_limit", True
            ),
            "quality_tier": eff["tier"],
            "select_mode": eff["select_mode"],
            "video_provider_id": _cfg_str(raw, "video_provider_id", "").strip(),
            "decode_fps": eff["decode_fps"],
            "cut_abs": int(eff["cut_abs"]),
            "cut_min_gap_ms": int(round(eff["cut_min_gap"] * 1000)),
            "integral_seconds": int(eff["integral_seconds"]),
            "ffmpeg_path": eff["ffmpeg_path"],
        }

    def _edge_limit(self, opts: dict) -> int:
        """算出这张宫格图允许的最大边长。

        AstrBot 在发给模型之前会按 provider_settings.image_compress_options.max_size
        再压一次。我们的图如果比它大，就会被二次重采样 —— 白画的大图反而更糊。
        所以这里读那个值当上限；如果它太小（默认 1280 会把 4 列宫格压到每格
        312 px），就在用户允许的前提下把它抬到够用的值。

        注意时序：AstrBot 在调用 on_llm_request 钩子之前就把这个 max_size 读进
        局部变量了（internal.py 先读配置再 call_event_hook），所以「处理媒体时
        再抬升」对当次请求无效。抬升必须在插件加载阶段完成，见 initialize()。
        """
        want = int(opts.get("image_max_edge") or 0) or _AUTO_EDGE_WANT
        if self._edge_limit_cache is not None and self._edge_limit_key == want:
            return self._edge_limit_cache
        cfg = None
        try:
            cfg = self.context.get_config()
        except Exception as exc:  # noqa: BLE001
            logger.debug("读不到 AstrBot 全局配置：%s", exc)
        cur = _read_global_image_limit(cfg) if cfg is not None else 0
        if (
            cur > 0
            and want > cur
            and _cfg_bool(self.config, "raise_image_compress_limit", True)
        ):
            raised = self._raise_global_image_limit(cfg, min(want, _AUTO_EDGE_WANT))
            if raised:
                cur = raised
        self._edge_limit_cache = cur if cur > 0 else EDGE_CEILING
        self._edge_limit_key = want
        return self._edge_limit_cache

    def _raise_global_image_limit(self, cfg, want: int) -> int:
        """把 AstrBot 的图片压缩上限抬到 want（只升不降），成功返回新值。"""
        try:
            ps = cfg.get("provider_settings") or {}
            opts = ps.get("image_compress_options") or {}
            cur = int(opts.get("max_size") or 0)
            if cur >= want:
                return cur
            opts["max_size"] = int(want)
            ps["image_compress_options"] = opts
            cfg["provider_settings"] = ps
            save = getattr(cfg, "save_config", None)
            if callable(save):
                save()
            self._limit_raised_to = int(want)
            logger.info(
                "视频理解：已把 AstrBot 图片压缩上限从 %d 抬到 %d（否则宫格图会被二次压缩变糊）。"
                "可在插件配置里关掉 raise_image_compress_limit。",
                cur,
                int(want),
            )
            return int(want)
        except Exception as exc:  # noqa: BLE001
            logger.warning("抬升 AstrBot 图片压缩上限失败（不影响使用）：%s", exc)
            return 0

    # ------------------------------------------------------------------
    # 核心处理
    # ------------------------------------------------------------------
    async def _process_gif(self, path: str, opts: dict) -> dict:
        """处理一个本地 GIF 文件，返回 {ok, pngs, png, note}。"""
        # 注意：read_file_bytes 的 limit 是 keyword-only，位置传会 TypeError。
        data = await asyncio.to_thread(
            media_mod.read_file_bytes, path, limit=_MAX_GIF_BYTES
        )
        if not data:
            return {"ok": False, "pngs": [], "png": None, "note": "GIF 文件读不出来或超过 32 MB。"}
        return await asyncio.to_thread(
            media_mod.describe_gif,
            data,
            max_frames=_effective_frames(
                opts["gif_max_frames"], opts, "gif_cells_per_grid"
            ),
            columns=opts["gif_grid_columns"],
            max_edge=opts["image_max_edge"],
            edge_limit=self._edge_limit(opts),
            show_labels=opts["show_labels"],
            cells_per_grid=opts["gif_cells_per_grid"],
            max_images=opts["max_images"],
        )

    async def _process_video(self, path: str, opts: dict) -> dict:
        """处理一个本地视频文件，返回 {ok, pngs, png, note}。"""
        if await self._ensure_ffmpeg() is None:
            return {
                "ok": False,
                "pngs": [],
                "png": None,
                "note": "[视频] 收到视频，但本机没有可用的 ffmpeg，无法抽帧看画面。",
            }
        return await asyncio.to_thread(
            media_mod.describe_video,
            path,
            conf=opts,
            edge_limit=self._edge_limit(opts),
        )

    async def _process_path(self, path: str, kind: str, opts: dict) -> dict:
        """按 kind 分派处理，带信号量限流与异常兜底。"""
        key = None
        try:
            st = os.stat(path)
            key = (path, st.st_size, int(st.st_mtime), kind, tuple(sorted(opts.items())))
        except OSError:
            key = None
        if key is not None and key in self._cache:
            return self._cache[key]

        async with self._sem:
            try:
                if kind == "gif":
                    result = await self._process_gif(path, opts)
                elif kind == "video":
                    result = await self._process_video(path, opts)
                else:
                    result = {"ok": False, "pngs": [], "png": None, "note": "不支持的文件类型。"}
            except asyncio.TimeoutError:
                result = {"ok": False, "pngs": [], "png": None, "note": "处理超时，已跳过画面。"}
            except Exception as exc:  # noqa: BLE001
                logger.warning("处理媒体失败 %s：%s", path, exc, exc_info=True)
                result = {
                    "ok": False,
                    "pngs": [],
                    "png": None,
                    "note": "处理这个文件时出错了：%s" % exc,
                }
        if key is not None:
            if len(self._cache) > 64:
                self._cache.clear()
            self._cache[key] = result
        return result

    # ------------------------------------------------------------------
    # 自动注入：on_llm_request
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message_links(self, event: AstrMessageEvent) -> None:
        """不唤醒 Bot 也生效：群里只发一条 B 站/抖音链接，也把视频发回群里。

        和「万能解析器」的行为对齐：裸链接不需要 @、不需要唤醒前缀。
        这里只负责下载 + 转发；抽帧喂模型仍然走 on_llm_request（要唤醒）。
        """
        opts = self._opts()
        if not opts["enable_link_parse"] or not opts["send_link_video"]:
            return
        if not opts["enable_video"] or not self._session_link_enabled(event):
            return
        # 只看本条消息自身（不展开引用链）：避免 Bot 回复里带了引用原文时
        # 又把同一条链接下一遍、发一遍视频。
        texts = [getattr(event, "message_str", "") or ""]
        for comp in list(getattr(event.message_obj, "message", []) or []):
            if not isinstance(comp, Reply):
                texts.extend(_component_texts(comp))
        urls = [
            u
            for u in links_mod.extract_links(*texts)[:2]
            if links_mod.is_media_link(u)
        ]
        if not urls:
            return
        try:
            await self._collect_link_videos(event, opts)
        except Exception as exc:  # noqa: BLE001
            # 链接解析失败不该影响群里其他消息，失败原因已经写进日志。
            logger.warning("视频理解：处理裸链接消息失败：%s", exc)

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """在请求发给模型之前，把 GIF / 视频替换成「宫格图 + 元信息说明」。

        AstrBot 的管线顺序是：
          collect_initial_request（收集附件）
          -> OnLLMRequestEvent 钩子（这里）
          -> prepare_request_images（压缩图片）
        => 钩子里塞进去的 ImageURLPart 会照常被压缩，尺寸不会失控。
        """
        opts = self._opts()
        if not opts["auto_inject"]:
            return
        if not (opts["enable_gif"] or opts["enable_video"]):
            return

        # 1. 收集本消息（含引用消息）里的 Image / Video 组件
        gif_paths: list[str] = []
        video_paths: list[str] = []
        for comp in list(getattr(event.message_obj, "message", []) or []):
            await self._collect_comp(comp, opts, gif_paths, video_paths)
            if isinstance(comp, Reply):
                for sub in list(getattr(comp, "chain", []) or []):
                    await self._collect_comp(sub, opts, gif_paths, video_paths)

        # 1b. B 站/抖音链接：内置解析器把视频落到本地，再走同一条处理链。
        link_notes: list[str] = []
        link_descs: dict[str, str] = {}
        if opts["enable_video"] and self._session_link_enabled(event):
            link_paths, link_notes, link_descs = await self._collect_link_videos(
                event, opts
            )
            for path in link_paths:
                if path not in video_paths:
                    video_paths.append(path)

        if not gif_paths and not video_paths and not link_notes:
            return

        # 2. 并发处理（信号量在 _process_path 里控制并发度）
        items = [("gif", p) for p in gif_paths] + [("video", p) for p in video_paths]
        tasks = [self._process_path(p, kind, opts) for kind, p in items]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        notes: list[str] = list(link_notes)
        images: list[bytes] = []
        for (kind, path), res in zip(items, results):
            if isinstance(res, Exception):
                logger.warning("媒体处理异常：%s", res)
                continue
            pngs = list(res.get("pngs") or ([] if not res.get("png") else [res["png"]]))
            base_note = res.get("note") or ""
            desc = link_descs.get(path)
            if desc:
                base_note = desc + "\n" + base_note
            # 配了「视频理解模型」时，先让它看宫格图生成分析文字；成功就不塞图，
            # 主模型不需要支持视觉也能回答。失败则回退到底座原来的直接塞图。
            if kind == "video" and opts["video_provider_id"] and res.get("ok") and pngs:
                analysis = await self._analyze_video(res, opts, req.prompt or "")
                if analysis:
                    notes.append(
                        base_note
                        + "\n\n<video_analysis>\n"
                        + analysis
                        + "\n</video_analysis>"
                    )
                    logger.info(
                        "视频理解：已用 %s 生成分析（%d 字），本次不再塞图",
                        opts["video_provider_id"],
                        len(analysis),
                    )
                    continue
                notes.append(
                    base_note
                    + "\n（视频理解模型没有返回内容，已回退为直接看图。）"
                )
                images.extend(pngs)
                continue
            notes.append(base_note)
            images.extend(pngs)

        # 3. GIF 原图要从 image_urls 里摘掉，否则模型会同时看到
        #    「AstrBot 自带的三宫格」和「我们带时间戳的宫格」两张重复图。
        for path in gif_paths:
            try:
                while path in req.image_urls:
                    req.image_urls.remove(path)
            except Exception:  # noqa: BLE001
                pass
        removed_texts = set()
        for path in gif_paths:
            removed_texts.add("[Image Attachment: path %s]" % path)
            removed_texts.add("[Image Attachment in quoted message: path %s]" % path)
        if removed_texts:
            req.extra_user_content_parts = [
                p
                for p in req.extra_user_content_parts
                if not (isinstance(p, TextPart) and p.text in removed_texts)
            ]

        # 4. 写入说明文字 + 图片
        for note in notes:
            req.extra_user_content_parts.append(TextPart(text=note))
        for png in images:
            tmp = await asyncio.to_thread(media_mod.save_png_temp, png)
            if not tmp:
                continue
            try:
                event.track_temporary_local_file(tmp)
            except Exception:  # noqa: BLE001
                pass
            req.extra_user_content_parts.append(
                ImageURLPart(
                    image_url=ImageURLPart.ImageURL(
                        url="file:///" + tmp.replace("\\", "/").lstrip("/"),
                        id="media_reader",
                    )
                )
            )
        logger.info(
            "视频理解：注入 %d 张图、%d 段说明（GIF %d 个，视频 %d 个，链接 %d 个）",
            len(images),
            len(notes),
            len(gif_paths),
            len(video_paths),
            len(link_descs),
        )

    async def _collect_comp(
        self,
        comp,
        opts: dict,
        gif_paths: list[str],
        video_paths: list[str],
    ) -> None:
        """把一个消息组件归类进 gif_paths / video_paths。"""
        try:
            if isinstance(comp, Image):
                if not opts["enable_gif"]:
                    return
                path = await comp.convert_to_file_path()
                if not path or not os.path.isfile(path):
                    return
                if is_gif(await asyncio.to_thread(_read_head, path)):
                    if path not in gif_paths:
                        gif_paths.append(path)
            elif isinstance(comp, Video):
                if not opts["enable_video"]:
                    return
                path = await comp.convert_to_file_path()
                if path and os.path.isfile(path) and path not in video_paths:
                    video_paths.append(path)
        except Exception as exc:  # noqa: BLE001
            logger.debug("解析媒体组件失败：%s", exc)

    # ------------------------------------------------------------------
    # B 站 / 抖音链接（内置解析：core/bili.py、core/douyin.py）
    # ------------------------------------------------------------------
    def _link_cache_dir(self) -> Path:
        """链接视频的落盘目录（data/plugin_data/<插件名>/link_cache）。"""
        try:
            from astrbot.core.utils.astrbot_path import (
                get_astrbot_plugin_data_path,
            )

            root = Path(get_astrbot_plugin_data_path()) / _PLUGIN_NAME
        except Exception:  # noqa: BLE001
            root = Path(os.getcwd()) / "data" / "plugin_data" / _PLUGIN_NAME
        cache = root / _LINK_CACHE_DIR
        try:
            cache.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("视频理解：创建链接缓存目录失败：%s", exc)
        return cache

    @staticmethod
    def _cleanup_link_cache(cache: Path, days: int = _LINK_CACHE_DAYS) -> None:
        """清掉超过 N 天的链接缓存（只删本插件下载的 mp4/.part）。"""
        cutoff = time.time() - max(1, days) * 86400
        try:
            for item in cache.iterdir():
                if not item.is_file() or item.suffix not in (".mp4", ".part"):
                    continue
                try:
                    if item.stat().st_mtime < cutoff:
                        item.unlink()
                except OSError:
                    continue
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 会话级链接解析开关（/开启解析、/关闭解析）
    # ------------------------------------------------------------------
    def _session_state_path(self) -> Path:
        """sessions.json 的路径（与 link_cache 同级）。"""
        return self._link_cache_dir().parent / _SESSION_STATE_FILE

    def _load_session_links(self) -> None:
        """从 sessions.json 恢复各会话的开关；坏文件当没配过。"""
        self._session_links = sessions_mod.load(self._session_state_path())
        if self._session_links:
            logger.info(
                "视频理解：已恢复 %d 个会话的链接解析开关",
                len(self._session_links),
            )

    def _save_session_links(self) -> None:
        """原子写回 sessions.json（临时文件 + os.replace）。"""
        if not sessions_mod.save(self._session_state_path(), self._session_links):
            logger.warning("视频理解：保存会话开关失败（下次启动会恢复默认）")

    def _session_link_enabled(self, event: AstrMessageEvent) -> bool:
        """全局开关打开时，再看本会话有没有被 /关闭解析 关掉。"""
        if not _cfg_bool(self.config, "enable_link_parse", True):
            return False
        umo = getattr(event, "unified_msg_origin", "") or ""
        return self._session_links.get(umo, True)

    def _set_session_links(self, event: AstrMessageEvent, enabled: bool) -> None:
        """写会话开关：开 = 删除该会话的关闭记录（回到默认开）。"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        if not umo:
            return
        if enabled:
            self._session_links.pop(umo, None)
        else:
            self._session_links[umo] = False
        self._save_session_links()

    @staticmethod
    def _message_texts(event: AstrMessageEvent) -> list[str]:
        """当前消息文本 + 引用消息里的文本，用来找视频链接。"""
        texts: list[str] = []
        msg = getattr(event, "message_str", "") or ""
        if msg.strip():
            texts.append(msg)
        chain = list(
            getattr(getattr(event, "message_obj", None), "message", []) or []
        )
        for comp in chain:
            if isinstance(comp, Reply):
                # 引用消息：纯文本在 message_str / chain 的文本段里，
                # QQ 分享卡片则是 Json（链接藏在卡片字段里，如 qqdocurl）。
                quoted = getattr(comp, "message_str", "") or ""
                if quoted.strip():
                    texts.append(quoted)
                for sub in list(getattr(comp, "chain", []) or []):
                    texts.extend(_component_texts(sub))
            else:
                texts.extend(_component_texts(comp))
        return texts

    @staticmethod
    def _event_key(event: AstrMessageEvent) -> str:
        """同一条消息的唯一标识，用来给链接解析去重。"""
        try:
            return "%s:%s" % (
                getattr(event, "unified_msg_origin", "") or "",
                getattr(getattr(event, "message_obj", None), "message_id", "") or "",
            )
        except Exception:  # noqa: BLE001
            return ""

    async def _collect_link_videos(
        self, event: AstrMessageEvent, opts: dict
    ) -> tuple[list[str], list[str], dict[str, str]]:
        """把消息里的 B 站/抖音链接解析成本地视频（最多前 2 条）。

        返回 (本地路径列表, 失败说明列表, 路径 -> 说明)。解析下载由插件
        内置的 core/bili.py、core/douyin.py 完成，不再依赖别的插件；同一条
        消息的下载结果会落盘复用。agent 循环可能对同一条消息多次调用这个
        钩子，按 event 去重，避免第二次又去网络解析。
        """
        key = self._event_key(event)
        if key:
            cached = self._link_cache.get(key)
            if cached is not None:
                return cached
            # 同一条消息可能同时被 on_message（不唤醒也发视频）和
            # on_llm_request（唤醒后抽帧）处理：共用一个在途任务，
            # 保证只下载一次、只发一次。
            task = self._link_tasks.get(key)
            if task is None:
                task = asyncio.create_task(self._parse_links(event, opts))
                self._link_tasks[key] = task
            try:
                return await task
            finally:
                if self._link_tasks.get(key) is task:
                    self._link_tasks.pop(key, None)
        return await self._parse_links(event, opts)

    async def _parse_links(
        self, event: AstrMessageEvent, opts: dict
    ) -> tuple[list[str], list[str], dict[str, str]]:
        """真正去网络解析链接并下载；结果按 event 缓存，视频只发一次。"""
        key = self._event_key(event)

        def remember(
            value: tuple[list[str], list[str], dict[str, str]]
        ) -> tuple[list[str], list[str], dict[str, str]]:
            if key:
                if len(self._link_cache) >= 64:
                    self._link_cache.clear()
                self._link_cache[key] = value
            return value

        urls = links_mod.extract_links(*self._message_texts(event))[:2]
        if not urls:
            return remember(([], [], {}))
        cache_dir = self._link_cache_dir()
        results = await asyncio.gather(
            *[
                links_mod.fetch_video(
                    url,
                    cache_dir=cache_dir,
                    timeout=float(opts["link_timeout"]),
                    max_mb=int(opts["link_max_mb"]),
                    max_minutes=int(opts["link_max_minutes"]),
                    quality=opts["link_quality"],
                    bili_cookies=opts["bili_cookies"],
                    douyin_cookies=opts["douyin_cookies"],
                    # 要把视频转发回群里时才下音频；只抽帧看图不需要。
                    with_audio=bool(opts["send_link_video"]),
                    ffmpeg=opts["ffmpeg_path"],
                )
                for url in urls
            ]
        )
        paths: list[str] = []
        notes: list[str] = []
        descs: dict[str, str] = {}
        for url, res in zip(urls, results):
            if res.ok and res.path:
                if res.path in descs:
                    continue
                descs[res.path] = res.note
                paths.append(res.path)
                logger.info("视频理解：链接已解析 %s -> %s", url, res.path)
            else:
                notes.append("[链接 %s] %s" % (url, res.note))
                logger.warning("视频理解：链接解析失败 %s：%s", url, res.note)
        # 像万能解析器那样把成品发到群里（每条消息只发一次；重复请求命中
        # 上面的 _link_cache 后不会走到这里，所以不会二次刷屏）。
        if paths and opts.get("send_link_video", True):
            for path in paths:
                await self._send_parsed_video(event, path)
        return remember((paths, notes, descs))

    async def _send_parsed_video(self, event: AstrMessageEvent, path: str) -> None:
        """把解析好的本地视频作为一条视频消息发到当前会话。"""
        try:
            await event.send(MessageChain([Video.fromFileSystem(path)]))
            logger.info("视频理解：已把解析结果发到会话 %s", path)
        except Exception as exc:  # noqa: BLE001
            # 发不出去不影响模型看图，最多是群里少一条视频。
            logger.warning("视频理解：把解析结果发到会话失败：%s", exc)

    # ------------------------------------------------------------------
    # 视频理解模型（可选）
    # ------------------------------------------------------------------
    def _video_provider(self, opts: dict):
        """按配置取「视频理解模型」；留空返回 None（跟随当前对话模型）。"""
        pid = (opts.get("video_provider_id") or "").strip()
        if not pid:
            return None
        try:
            provider = self.context.get_provider_by_id(pid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("视频理解：取视频理解模型 %s 失败：%s", pid, exc)
            return None
        if provider is None:
            logger.warning("视频理解：配置的视频理解模型 %s 不存在", pid)
        return provider

    async def _analyze_video(self, res: dict, opts: dict, question: str) -> str | None:
        """用配置的视频理解模型看宫格图，失败返回 None（调用方回退塞图）。"""
        provider = self._video_provider(opts)
        if provider is None:
            return None
        pngs = list(res.get("pngs") or [])
        if not pngs and res.get("png"):
            pngs = [res["png"]]
        if not pngs:
            return None
        try:
            return await vision.analyze_video(
                provider,
                pngs,
                note=res.get("note") or "",
                question=question or "",
                timeout=120.0,
            )
        except asyncio.TimeoutError:
            logger.warning("视频理解：视频理解模型调用超时（120s），本次回退为直接看图")
        except Exception as exc:  # noqa: BLE001
            logger.warning("视频理解：视频理解模型调用失败：%s", exc, exc_info=True)
        return None

    # ------------------------------------------------------------------
    # AI 工具
    # ------------------------------------------------------------------
    @filter.llm_tool(name="read_gif")
    async def tool_read_gif(
        self,
        event: AstrMessageEvent,
        path: str,
        max_frames: int = 0,
    ):
        """读取一个 GIF 动图，抽帧拼成带时间戳的宫格图，让你能看清动画内容。

        什么时候用：用户给了 GIF 的本地路径或链接，或者你怀疑某个文件是动图，
        想确认它到底在动什么。普通静态图片不要用这个工具，直接看就行。

        Args:
            path(string): GIF 文件的本地绝对路径，或 http/https 链接。
            max_frames(number): 最多抽几帧，0 表示用插件配置的默认值（通常 12）。范围 2~48。
        """
        opts = self._opts()
        if not opts["enable_gif"]:
            return "GIF 阅读功能已在插件配置里关闭。"
        frames = max_frames if 2 <= int(max_frames or 0) <= _MAX_FRAMES else opts["gif_max_frames"]

        local = await self._localize(path)
        if not local:
            return "读不到这个文件：%s" % path
        res = await self._process_path(local, "gif", self._want_frames(opts, frames, "gif"))
        return self._as_tool_result(res, "read_gif")

    @filter.llm_tool(name="read_video")
    async def tool_read_video(
        self,
        event: AstrMessageEvent,
        path: str,
        max_frames: int = 0,
    ):
        """读取一个视频文件，抽帧拼成带时间戳的宫格图，让你能看清视频内容。

        什么时候用：用户给了视频的本地路径或链接，或者你想确认视频里到底拍了什么。
        工具会返回视频的时长、分辨率、编码，以及一张按时间顺序排列的分镜宫格图。

        Args:
            path(string): 视频文件的本地绝对路径；或 B 站/抖音链接（https://b23.tv/…、
                https://www.bilibili.com/video/…、https://v.douyin.com/…），这类链接会由
                插件内置的解析器下载成本地文件；也可以是其他 http/https 视频直链。
            max_frames(number): 最多抽几帧，0 表示用插件配置的默认值（通常 12）。范围 2~48。
        """
        opts = self._opts()
        if not opts["enable_video"]:
            return "视频阅读功能已在插件配置里关闭。"
        frames = max_frames if 2 <= int(max_frames or 0) <= _MAX_FRAMES else opts["video_max_frames"]

        if links_mod.is_media_link(path.strip()) and not self._session_link_enabled(event):
            return "本会话的链接解析已关闭（发 /开启解析 可以恢复）。"
        local = await self._localize(path)
        if not local:
            return "读不到这个文件：%s" % path
        res = await self._process_path(local, "video", self._want_frames(opts, frames, "video"))
        if opts["video_provider_id"] and res.get("ok"):
            analysis = await self._analyze_video(
                res, opts, getattr(event, "message_str", "") or ""
            )
            if analysis:
                return self._as_tool_result(res, "read_video", analysis=analysis)
        return self._as_tool_result(res, "read_video")

    @staticmethod
    def _want_frames(opts: dict, frames: int, kind: str) -> dict:
        """模型显式要了 N 帧时，用「多出几张图」而不是「一张图塞更多格」来装。

        单张宫格最多 _MAX_CELLS_PER_GRID 格，塞不下就按需要多出几张图
        （最多 8 张）。这样既满足模型的要求，又不会让单格缩到看不清。
        """
        cells_key = "%s_cells_per_grid" % kind
        frames_key = "%s_max_frames" % kind
        per = int(opts.get(cells_key) or 0) or frames
        per = min(per, _MAX_CELLS_PER_GRID)
        need = max(1, -(-frames // per))
        return {
            **opts,
            frames_key: frames,
            cells_key: per,
            "max_images": max(int(opts.get("max_images") or 1), min(8, need)),
        }

    def _as_tool_result(self, res: dict, tool_name: str, analysis: str | None = None):
        """把处理结果包成 CallToolResult：文字说明 + 图片（模型能直接看到）。

        配了视频理解模型且分析成功时，只返回说明 + 分析文字，不返回图片，
        这样主模型不支持视觉也能用。
        """
        note = res.get("note") or ""
        pngs = list(res.get("pngs") or [])
        if not pngs and res.get("png"):
            pngs = [res["png"]]
        contents: list = [mcp.types.TextContent(type="text", text=note)]
        if analysis:
            contents.append(
                mcp.types.TextContent(
                    type="text",
                    text="<video_analysis>\n%s\n</video_analysis>" % analysis,
                )
            )
            return mcp.types.CallToolResult(content=contents)
        for png in pngs:
            contents.append(
                mcp.types.ImageContent(
                    type="image",
                    data=base64.b64encode(png).decode("ascii"),
                    mimeType="image/png",
                )
            )
        if not pngs:
            contents.append(
                mcp.types.TextContent(
                    type="text",
                    text="（没有可附的图片，只能根据上面的元信息判断。）",
                )
            )
        return mcp.types.CallToolResult(content=contents)

    async def _localize(self, path: str) -> str | None:
        """把本地路径 / http 链接统一变成本地文件路径。"""
        if not path:
            return None
        p = path.strip()
        if p.startswith(("http://", "https://")):
            if links_mod.is_media_link(p):
                opts = self._opts()
                fetched = await links_mod.fetch_video(
                    p,
                    cache_dir=self._link_cache_dir(),
                    timeout=float(opts["link_timeout"]),
                    max_mb=int(opts["link_max_mb"]),
                    max_minutes=int(opts["link_max_minutes"]),
                    quality=opts["link_quality"],
                    bili_cookies=opts["bili_cookies"],
                    douyin_cookies=opts["douyin_cookies"],
                    ffmpeg=opts["ffmpeg_path"],
                )
                if not fetched.ok:
                    logger.warning("视频理解：链接下载失败 %s：%s", p, fetched.note)
                    return None
                return fetched.path
            try:
                from astrbot.core.utils.media_utils import MediaResolver

                media_type = "video" if is_video_path(p) else "image"
                return await MediaResolver(
                    p, media_type=media_type, default_suffix=".bin"
                ).to_path()
            except Exception as exc:  # noqa: BLE001
                logger.warning("下载媒体失败 %s：%s", p, exc)
                return None
        p = p.replace("file:///", "").replace("file://", "")
        if os.path.isfile(p):
            return p
        return None

    # ------------------------------------------------------------------
    # 自检指令
    # ------------------------------------------------------------------
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("开启解析", alias={"开启链接解析"})
    async def cmd_enable_links(self, event: AstrMessageEvent):
        """开启本会话的 B 站/抖音链接解析。"""
        if not _cfg_bool(self.config, "enable_link_parse", True):
            yield event.plain_result(
                "插件配置里的「B 站 / 抖音链接解析」总开关是关的，先在插件配置里打开。"
            )
            return
        self._set_session_links(event, True)
        yield event.plain_result(
            "已开启本会话的链接解析。发 B 站/抖音链接时我会先把视频下下来看画面。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("关闭解析", alias={"关闭链接解析"})
    async def cmd_disable_links(self, event: AstrMessageEvent):
        """关闭本会话的 B 站/抖音链接解析。"""
        self._set_session_links(event, False)
        yield event.plain_result(
            "已关闭本会话的链接解析。再发 B 站/抖音链接，我不会下载视频；"
            "发「/开启解析」可以恢复。"
        )

    @filter.command("vustatus", alias={"媒体状态"})
    async def cmd_status(self, event: AstrMessageEvent):
        """查看视频理解插件的运行状态（ffmpeg 路径、当前配置）。"""
        opts = self._opts()
        exe = await self._ensure_ffmpeg()
        edge_limit = self._edge_limit(opts)
        if opts["video_provider_id"]:
            provider = self._video_provider(opts)
            model_line = "视频理解模型：%s%s" % (
                opts["video_provider_id"],
                "" if provider else "（❌ 未找到）",
            )
        else:
            model_line = "视频理解模型：跟随当前对话模型（直接把宫格图交给主模型）"
        gif_cap = (opts["gif_cells_per_grid"] or opts["gif_max_frames"]) * opts["max_images"]
        vid_cap = (opts["video_cells_per_grid"] or opts["video_max_frames"]) * opts["max_images"]
        tier_word = {
            "low": "low（省资源）",
            "medium": "medium（平衡）",
            "high": "high（最清晰）",
        }.get(opts["quality_tier"], opts["quality_tier"])
        mode_word = {
            "auto": "自动变化分选",
            "uniform": "等距抽帧",
            "scene": "只保留硬切点",
        }.get(opts["select_mode"], opts["select_mode"])
        lines = [
            "视频理解插件 v1.0.0（基于媒体阅读 v1.2.0）",
            "ffmpeg：" + (exe if exe else "❌ 没找到（视频抽帧不可用，GIF 仍可用）"),
            model_line,
            "GIF 阅读：%s（最多 %d 帧，每张 %s 列，每张宫格 %d 格 → 总容量 %d 帧）"
            % (
                "开" if opts["enable_gif"] else "关",
                opts["gif_max_frames"],
                opts["gif_grid_columns"] or "自动",
                opts["gif_cells_per_grid"],
                gif_cap,
            ),
            "视频阅读：%s（精度 %s，选帧 %s；最多 %d 帧，每张 %s 列，每张宫格 %d 格 → 总容量 %d 帧）"
            % (
                "开" if opts["enable_video"] else "关",
                tier_word,
                mode_word,
                opts["video_max_frames"],
                opts["video_grid_columns"] or "自动",
                opts["video_cells_per_grid"],
                vid_cap,
            ),
            "变化分选：解码 %d fps，硬切阈值 %d，不应期 %.2f 秒，积分窗口 %d 秒"
            % (
                opts["decode_fps"],
                opts["cut_abs"],
                opts["cut_min_gap_ms"] / 1000.0,
                opts["integral_seconds"],
            )
            if opts["select_mode"] != "uniform"
            else "等距抽帧：每 %d 秒一帧" % opts["video_sec_per_frame"],
            "时长上限 %d 秒，单条超时 %d 秒；超时长退化为等距抽帧（最多 12 帧，注明仅抽帧）"
            % (opts["video_max_duration_sec"], opts["video_timeout_sec"]),
            "自动注入：" + ("开" if opts["auto_inject"] else "关"),
            "链接解析：" + (
                "关"
                if not opts["enable_link_parse"]
                else (
                    "开（内置 B 站/抖音，超时 %d 秒，清晰度 %s，单条上限 %d MB / %d 分钟）"
                    % (
                        opts["link_timeout"],
                        opts["link_quality"],
                        opts["link_max_mb"],
                        opts["link_max_minutes"],
                    )
                )
            ),
            "本会话链接解析："
            + ("开" if self._session_link_enabled(event) else "关（发 /开启解析 恢复）"),
            "解析后发视频："
            + ("开（解析成功会发一条视频到本会话）" if opts["send_link_video"] else "关（只给模型看）"),
            "最多发 %d 张宫格图，每张最长边 %s"
            % (
                opts["max_images"],
                ("%d px（自动）" % edge_limit)
                if not opts["image_max_edge"]
                else "%d px" % opts["image_max_edge"],
            ),
            "AstrBot 图片压缩上限：%d px%s"
            % (
                edge_limit,
                ("（插件已抬升）" if self._limit_raised_to else ""),
            ),
            "单格小于 %d px 时小字会看不清，想看清字幕请减少每张宫格格数。" % MIN_LEGIBLE_CELL_W,
        ]
        yield event.plain_result("\n".join(lines))


def _read_head(path: str, n: int = 6) -> bytes:
    """读文件头 n 字节，用来按魔数判断类型。"""
    try:
        with open(path, "rb") as fh:
            return fh.read(n)
    except OSError:
        return b""
