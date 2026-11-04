# -*- coding: utf-8 -*-
"""B 站 / 抖音链接 -> 本地视频文件。

复用已安装的「万能解析器」插件（astrbot_plugin_parser）的公开 API：

    parser.parse_url(url)                 -> ParseResult
    ParseResult.video_contents[0].get_path() -> pathlib.Path

这里只做三件事：从聊天文本里挑出 B 站/抖音链接、调用解析器、把异常
翻译成模型看得懂的一句话。刻意不 import 解析器的内部模块，也不 import
astrbot —— 两个插件各自升级时不会互相拖死，单测也不需要起 AstrBot。
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

# 只认 ASCII 的 URL 字符：中文句子里「看看这个https://b23.tv/xxx好看」也能正确截断。
_URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)

# 支持的站点；子域名（www. / m. / v.）都算。
_MEDIA_HOSTS = ("bilibili.com", "b23.tv", "douyin.com", "iesdouyin.com")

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


def _format_duration(seconds: float) -> str:
    total = int(seconds or 0)
    return "%d:%02d" % (total // 60, total % 60)


def _describe(result, path: str) -> str:
    """拼一句「这是哪个平台的什么视频」，给模型做上下文。"""
    platform = getattr(getattr(result, "platform", None), "display_name", "") or "视频"
    title = (getattr(result, "title", "") or "").strip()
    if len(title) > 60:
        title = title[:60] + "…"
    author = getattr(getattr(result, "author", None), "name", "") or ""
    duration = 0.0
    for content in getattr(result, "video_contents", None) or []:
        duration = float(getattr(content, "duration", 0) or 0)
        break
    bits = ["链接视频：%s" % platform]
    if title:
        bits.append("《%s》" % title)
    if author:
        bits.append("作者 %s" % author)
    if duration > 0:
        bits.append("时长 %s" % _format_duration(duration))
    bits.append("已下载到 %s" % os.path.basename(path))
    return "｜".join(bits)


def _swallow(task) -> None:
    """超时后不再等这个任务，但要把异常取走，免得 asyncio 报 never retrieved。"""
    try:
        if not task.cancelled():
            task.exception()
    except BaseException:  # noqa: BLE001
        pass


def _existing_path(path) -> str | None:
    """把解析器给的路径变成真实存在的文件。

    解析器自己的发送流程可能把「音频不是 AAC-LC」的视频转成
    `<名字>_lc.mp4` 并删掉原文件（core/utils.py 的 transcode_video_audio_to_lc），
    所以原路径不存在时要回退找 `_lc.mp4`；大小为 0 的半截文件也不算数。
    """
    if not path:
        return None
    p = Path(str(path))
    for cand in (p, p.with_name(p.stem + "_lc.mp4")):
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return str(cand)
        except OSError:
            continue
    return None


async def fetch_video_via_parser(
    parser,
    url: str,
    timeout: float = 90.0,
) -> LinkVideo:
    """调解析器把一条 B 站/抖音链接落成本地 mp4。

    parser 只要求有 async `parse_url(url)`；返回值只要求有
    `video_contents`（里面是 async `get_path()`）。这样单测拿个假对象就能跑。

    超时用「总预算」而不是每步各给一份：解析元信息和下载视频共享同一个
    timeout，避免最坏情况下等两倍时间。等待用 `asyncio.wait` 而不是
    `wait_for`：解析器的下载任务常被它自己复用，取消会留下半截 mp4，
    而且它的下载器「文件存在就直接返回」，半截文件会被当成成品。
    """
    budget = max(0.05, float(timeout))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget

    parse_task = asyncio.ensure_future(parser.parse_url(url))
    done, _ = await asyncio.wait(
        {parse_task}, timeout=max(0.05, deadline - loop.time())
    )
    if not done:
        parse_task.add_done_callback(_swallow)
        return LinkVideo(
            None, "链接解析超时（%d 秒），这次先不看画面。" % int(timeout), False
        )
    try:
        result = parse_task.result()
    except Exception as exc:  # noqa: BLE001
        return LinkVideo(None, "链接解析失败：%s" % exc, False)

    videos = list(getattr(result, "video_contents", None) or [])
    if not videos:
        return LinkVideo(None, "这个链接里没解析出视频（可能是图文、音频或直播）。", False)

    dl_task = asyncio.ensure_future(videos[0].get_path())
    done, _ = await asyncio.wait({dl_task}, timeout=max(0.05, deadline - loop.time()))
    if not done:
        dl_task.add_done_callback(_swallow)
        return LinkVideo(
            None, "视频下载超时（%d 秒），这次先不看画面。" % int(timeout), False
        )
    try:
        path = dl_task.result()
    except Exception as exc:  # noqa: BLE001
        return LinkVideo(None, "视频下载失败：%s" % exc, False)

    local = _existing_path(path)
    if local is None:
        return LinkVideo(None, "视频下载后文件不存在：%s" % path, False)
    return LinkVideo(local, _describe(result, local), True)