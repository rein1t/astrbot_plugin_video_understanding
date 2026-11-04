# -*- coding: utf-8 -*-
"""内置链接解析用的最小 HTTP 工具（httpx）。

只做三件事：造带浏览器 UA 的客户端、把响应读成 JSON、把流式下载写到文件。
B 站/抖音的接口细节在 bili.py / douyin.py，这里不掺业务。
"""

from __future__ import annotations

import os
from pathlib import Path

import httpx

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

# 单次请求的读超时；整体预算由调用方（links.py）用 asyncio.wait 控制。
DEFAULT_TIMEOUT = 20.0


class LinkError(Exception):
    """链接解析失败，消息是给用户看的一句人话。"""


class TooLarge(LinkError):
    """文件超过配置的大小上限。"""


def parse_cookies(text: str) -> dict[str, str]:
    """把 `SESSDATA=xx; bili_jct=yy` 这种文本解析成 cookie 字典。"""
    out: dict[str, str] = {}
    for part in (text or "").replace("\n", ";").split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            key, value = key.strip(), value.strip()
            if key and value:
                out[key] = value
    return out


def client(*, headers: dict[str, str] | None = None, cookies: dict[str, str] | None = None,
           timeout: float = DEFAULT_TIMEOUT) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers=headers or {},
        cookies=cookies or {},
        timeout=httpx.Timeout(timeout, connect=min(timeout, 10.0)),
        follow_redirects=True,
    )

async def get_json(
    cli: httpx.AsyncClient, url: str, *, params: dict | None = None,
    headers: dict[str, str] | None = None,
) -> dict:
    resp = await cli.get(url, params=params, headers=headers)
    try:
        data = resp.json()
    except ValueError as exc:
        raise LinkError("接口返回的不是 JSON（HTTP %d）" % resp.status_code) from exc
    return data


async def download(
    cli: httpx.AsyncClient,
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    headers: dict[str, str] | None = None,
) -> int:
    """流式下载到 dest；超过 max_bytes 立刻中止并清理半截文件。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    total = 0
    try:
        async with cli.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            declared = int(resp.headers.get("content-length") or 0)
            if declared and declared > max_bytes:
                raise TooLarge("文件有 %.1f MB，超过上限 %.0f MB"
                               % (declared / 1048576.0, max_bytes / 1048576.0))
            with open(tmp, "wb") as fh:
                async for chunk in resp.aiter_bytes(65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise TooLarge("文件超过上限 %.0f MB"
                                       % (max_bytes / 1048576.0))
                    fh.write(chunk)
        if total <= 0:
            raise LinkError("下载到的文件是空的")
        os.replace(tmp, dest)
        return total
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
