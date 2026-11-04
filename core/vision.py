# -*- coding: utf-8 -*-
"""用「视频理解模型」单独看一遍宫格图。

AstrBot 的 provider 是在 OnLLMRequestEvent 钩子之前就选好的，插件没法把
本次主请求切到另一个模型。所以这里的做法是：插件自己拿配置里选中的
provider 发一次视觉请求，把宫格图变成一段分析文字，再把文字交给主模型。
主模型因此不需要支持图片，也能回答视频内容。

本模块只依赖 core.media.save_png_temp，不 import AstrBot，方便单测。
"""

from __future__ import annotations

import asyncio
import os

from .media import save_png_temp

DEFAULT_SYSTEM_PROMPT = (
    "你是一个严谨的视频理解模型。你会收到按时间顺序排列的分镜宫格图，"
    "每格左上角有时间点。只根据画面里能确认的内容作答，明确区分"
    "「看到的」和「推测的」，不要编造图里没有的信息。"
)


def build_prompt(note: str = "", question: str = "") -> str:
    """拼给视频理解模型的提示词。"""
    parts = ["下面是一个视频按时间顺序抽取的分镜宫格图，每格左上角标注了时间点。"]
    note = (note or "").strip()
    if note:
        parts.append("视频信息：\n" + note)
    question = (question or "").strip()
    if question:
        parts.append("用户的问题：\n" + question)
    parts.append(
        "请按时间顺序说明画面内容、关键变化和能确认的信息；"
        "如果用户要求评价，请给出评价。只写你从图里能确认的内容。"
    )
    return "\n\n".join(parts)


async def analyze_video(
    provider,
    pngs: list[bytes],
    *,
    note: str = "",
    question: str = "",
    timeout: float = 120.0,
) -> str | None:
    """让 provider 看一组宫格图，返回分析文字；没有图或空回复返回 None。

    临时 PNG 在调用结束后删除。provider 的异常（超时、鉴权、模型不支持
    图片等）原样抛给调用方，由调用方决定是否回退到「直接塞图」。
    """
    paths: list[str] = []
    try:
        for png in pngs or []:
            if not png:
                continue
            path = await asyncio.to_thread(save_png_temp, png)
            if path:
                paths.append(path)
        if not paths:
            return None

        resp = await asyncio.wait_for(
            provider.text_chat(
                prompt=build_prompt(note, question),
                image_urls=paths,
                contexts=[],
                system_prompt=DEFAULT_SYSTEM_PROMPT,
            ),
            timeout=timeout,
        )
        text = (getattr(resp, "completion_text", "") or "").strip()
        return text or None
    finally:
        for path in paths:
            try:
                os.unlink(path)
            except OSError:
                pass
