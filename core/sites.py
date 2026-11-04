# -*- coding: utf-8 -*-
"""按站点分派链接解析：B 站走 bili.py，抖音走 douyin.py。"""

from __future__ import annotations

from pathlib import Path

from . import bili, douyin, http
from .site_types import SiteVideo

_BILI_HOSTS = ("bilibili.com", "b23.tv", "bili2233.cn")
_DOUYIN_HOSTS = ("douyin.com", "iesdouyin.com")


def site_of(url: str) -> str:
    """"bili" / "douyin" / ""。"""
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    for known in _BILI_HOSTS:
        if host == known or host.endswith("." + known):
            return "bili"
    for known in _DOUYIN_HOSTS:
        if host == known or host.endswith("." + known):
            return "douyin"
    return ""


async def resolve(
    url: str,
    *,
    cache_dir: Path,
    max_bytes: int,
    max_seconds: float,
    quality: str = "480p",
    bili_cookies: str = "",
    douyin_cookies: str = "",
    timeout: float = 20.0,
    with_audio: bool = False,
    ffmpeg: str = "",
) -> SiteVideo:
    kind = site_of(url)
    if kind == "bili":
        return await bili.resolve(
            url,
            cache_dir=cache_dir,
            max_bytes=max_bytes,
            max_seconds=max_seconds,
            quality=quality,
            cookies_text=bili_cookies,
            timeout=timeout,
            with_audio=with_audio,
            ffmpeg=ffmpeg,
        )
    if kind == "douyin":
        return await douyin.resolve(
            url,
            cache_dir=cache_dir,
            max_bytes=max_bytes,
            max_seconds=max_seconds,
            cookies_text=douyin_cookies,
            timeout=timeout,
        )
    raise http.LinkError("不支持的链接（只认 B 站和抖音）")
