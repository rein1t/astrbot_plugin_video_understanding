# -*- coding: utf-8 -*-
"""B 站 / 抖音链接 -> 本地视频文件（插件内置解析，不依赖别的插件）。

这里只做三件事：从聊天文本里挑出 B 站/抖音链接、把链接交给内置的
站点解析器（core/bili.py、core/douyin.py）下载、把异常翻译成模型看得懂
的一句话。不 import astrbot，单测可以完全离线跑。
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import http, sites
from .site_types import SiteVideo

# 只认 ASCII 的 URL 字符：中文句子里「看看这个https://b23.tv/xxx好看」也能正确截断。
_URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)

# 支持的站点；子域名（www. / m. / v.）都算。
_MEDIA_HOSTS = ("bilibili.com", "b23.tv", "bili2233.cn", "douyin.com", "iesdouyin.com")

# URL 末尾常被中文标点或英文句号粘住，裁掉。
_TRAILING = ".,;:!?)]}>'\"，。；：！？）】」』》"


def is_media_link(url: str) -> bool:
    """这个 URL 是不是 B 站 / 抖音的页面（而不是直链视频文件）。"""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    return any(host == h or host.endswith("." + h) for h in _MEDIA_HOSTS)


def extract_links(*texts: str) -> list[str]:
    """按出现顺序挑出文本里的 B 站/抖音链接，去重、去尾部标点。"""
    found: list[str] = []
    for text in texts:
        if not text:
            continue
        for match in _URL_RE.finditer(text):
            url = match.group(0).rstrip(_TRAILING)
            if url and is_media_link(url) and url not in found:
                found.append(url)
    return found


@dataclass(frozen=True)
class LinkVideo:
    """一次链接解析的结果：成功时 path 是本地 mp4，note 是来源说明。"""

    path: str | None
    note: str
    ok: bool
    # 成功时带上站点的结构化信息（B 站有 bvid/cid/desc），供字幕/ASR 使用。
    site: SiteVideo | None = None


def _fmt_duration(seconds: float) -> str:
    total = max(0, int(round(seconds or 0)))
    return "%d:%02d" % (total // 60, total % 60)


def describe(site: SiteVideo) -> str:
    """给模型看的一段来源说明。"""
    title = (site.title or "").strip()
    if len(title) > 60:
        title = title[:60] + "…"
    parts = ["链接视频", site.platform]
    if title:
        parts.append("《%s》" % title)
    if site.author:
        parts.append("作者 %s" % site.author)
    if site.duration:
        parts.append("时长 %s" % _fmt_duration(site.duration))
    if site.page and site.page > 1:
        parts.append("第 %d P" % site.page)
    parts.append("已下载到 %s" % Path(site.path).name)
    return "｜".join(parts)


# 解析一条链接的默认总预算（秒）。配置里的 `link_timeout` 就是这个值。
DEFAULT_TIMEOUT = 90.0

# 再小的预算也没有意义，反而会让 wait_for 立刻超时。
_MIN_TIMEOUT = 0.2


def link_budget(timeout: float | None) -> float:
    """把配置里的超时归一成秒预算：非正数 / 脏值退回默认，最小 0.2 秒。

    只做「归一 + 兜底」，**不封顶**：主人把 `link_timeout` 配成 90 秒，
    整条链路（含大文件下载与 ffmpeg 合并）就该有 90 秒，不能被压回 30 秒。
    """
    try:
        value = float(timeout)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    if not 0 < value < float("inf"):  # None 走默认、0 / 负数 / NaN / inf 也走默认
        return DEFAULT_TIMEOUT
    return max(_MIN_TIMEOUT, value)


async def fetch_video(
    url: str,
    *,
    cache_dir: Path,
    timeout: float = DEFAULT_TIMEOUT,
    max_mb: int = 80,
    max_minutes: int = 10,
    quality: str = "480p",
    bili_cookies: str = "",
    douyin_cookies: str = "",
    with_audio: bool = False,
    ffmpeg: str = "",
) -> LinkVideo:
    """解析一个链接并下载成 mp4；失败返回 ok=False + 一句人话。"""
    budget = link_budget(timeout)
    try:
        site = await asyncio.wait_for(
            sites.resolve(
                url,
                cache_dir=Path(cache_dir),
                max_bytes=max(1, int(max_mb)) * 1024 * 1024,
                max_seconds=max(1, int(max_minutes)) * 60.0,
                quality=quality,
                bili_cookies=bili_cookies,
                douyin_cookies=douyin_cookies,
                with_audio=with_audio,
                ffmpeg=ffmpeg,
                # 单次 HTTP 读超时与总预算对齐：配置 90 秒就真给 90 秒，
                # 不再人为封顶 30 秒（否则大视频下载必被半路掐断）。
                timeout=budget,
            ),
            timeout=budget,
        )
    except asyncio.TimeoutError:
        return LinkVideo(None, "链接解析超时（%d 秒），这次先不看画面。" % budget, False)
    except http.LinkError as exc:
        return LinkVideo(None, str(exc), False)
    except Exception as exc:  # noqa: BLE001
        return LinkVideo(None, "链接解析失败：%s" % exc, False)
    return LinkVideo(site.path, describe(site), True, site)
