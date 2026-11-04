# -*- coding: utf-8 -*-
"""链接下载结果的公共类型（避免 sites / bili / douyin 互相 import）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SiteVideo:
    """一个已经落地的链接视频。

    后四个字段是给「文字增强」用的 B 站元信息：标题/UP/时长之外的简介、
    分 P 的 cid、BV/av 号与总 P 数。抖音等站点不填，保持空值即可。
    """

    path: str
    title: str
    author: str
    duration: float
    platform: str
    page: int = 1
    bvid: str = ""
    aid: str = ""
    cid: int = 0
    desc: str = ""
    pages: int = 1
