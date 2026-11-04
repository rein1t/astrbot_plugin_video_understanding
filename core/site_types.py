# -*- coding: utf-8 -*-
"""链接下载结果的公共类型（避免 sites / bili / douyin 互相 import）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SiteVideo:
    """一个已经落地的链接视频。"""

    path: str
    title: str
    author: str
    duration: float
    platform: str
    page: int = 1
