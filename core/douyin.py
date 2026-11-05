# -*- coding: utf-8 -*-
"""抖音视频链接 -> 本地 mp4（内置实现，不依赖别的插件）。

链路（2026-11 实测，游客可用）：

1. v.douyin.com 短链单跳/多跳取 Location，从最终 URL 里取作品号；
2. 领一个匿名 ttwid cookie（不带它 share 页会返回空数据）；
3. 用 iPhone UA 拉 `www.iesdouyin.com/share/video/{id}/`，正则抠
   `window._ROUTER_DATA`，取 `loaderData["video_(id)/page"]
   .videoInfoRes.item_list[0]`；
4. 用 `aweme.snssdk.com/aweme/v1/play/?video_id={uri}&ratio=1080p`
   拿无水印直链（`play_wm` 域名做兜底替换），带 Referer 下载。

接口字段参考自 MIT 许可的 astrbot_plugin_parser（Zhalslar），代码为独立实现。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import http
from .site_types import SiteVideo

_TTWID_REGISTER = "https://ttwid.bytedance.com/ttwid/union/register/"
_PLAY = "https://aweme.snssdk.com/aweme/v1/play/"

_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1 Edg/132.0.0.0"
)

_ROUTER_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*(.*?)</script>", re.S)
_HASHTAG_RE = re.compile(
    r"(?<![A-Za-z0-9])[#＃](?![\s#＃@])[^\s#＃@，。！？、,.!?;；:：]+"
)
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9])@[\w.+\-]+")
_SHORT_HOSTS = ("v.douyin.com", "jx.douyin.com")
_ID_PATTERNS = (
    re.compile(r"iesdouyin\.com/share/(?:slides|video|note)/(\d+)"),
    re.compile(r"m\.douyin\.com/share/(?:slides|video|note)/(\d+)"),
    re.compile(r"jingxuan\.douyin\.com/m/(?:slides|video|note)/(\d+)"),
    re.compile(r"douyin\.com/(?:video|note)/(\d+)"),
    re.compile(r"[?&](?:modal_id|aweme_id|vid)=(\d+)"),
)


def _extract_id(url: str) -> str | None:
    for pattern in _ID_PATTERNS:
        match = pattern.search(url)
        if match:
            return match.group(1)
    # 兜底：路径里孤立的 18–20 位数字（抖音作品号）
    match = re.search(r"(?<!\d)(\d{18,20})(?!\d)", urlsplit(url).path)
    return match.group(1) if match else None


def _is_short(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _SHORT_HOSTS)


def _has_cookie(cli, name: str) -> bool:
    try:
        return any(cookie.name == name for cookie in cli.cookies.jar)
    except Exception:  # noqa: BLE001
        return False


async def _expand(cli, url: str) -> str:
    """短链最多跟 3 跳，返回最终 URL。"""
    current = url
    for _ in range(3):
        if not _is_short(current):
            return current
        try:
            resp = await cli.get(current)
        except Exception as exc:  # noqa: BLE001
            raise http.LinkError("展开抖音短链失败：%s" % exc) from exc
        final = str(resp.url)
        if final == current:
            raise http.LinkError("抖音短链没有跳转，可能已失效")
        current = final
    return current


async def _ensure_ttwid(cli) -> None:
    """没有 ttwid 时走一次匿名注册（失败也不硬报错，页面可能自己发）。"""
    if _has_cookie(cli, "ttwid"):
        return
    payload = {
        "region": "cn",
        "aid": 1768,
        "needFid": False,
        "service": "www.iesdouyin.com",
        "union": True,
        "fid": "",
    }
    headers = {"Referer": "https://www.iesdouyin.com/"}
    try:
        resp = await cli.post(_TTWID_REGISTER, json=payload, headers=headers)
        body = resp.json()
    except Exception:  # noqa: BLE001
        return
    redirect = body.get("redirect_url") if isinstance(body, dict) else None
    if redirect:
        try:
            await cli.get(redirect, headers=headers)
        except Exception:  # noqa: BLE001
            pass


def _parse_router(html: str) -> dict:
    match = _ROUTER_RE.search(html)
    if not match:
        raise http.LinkError("抖音分享页里没找到视频数据（可能被验证页拦了）")
    payload = match.group(1).strip().rstrip(";").strip()
    try:
        return json.loads(payload)
    except ValueError:
        # 页面上偶尔还会跟一段别的 JS，退一步只取第一个完整 JSON 对象。
        try:
            obj, _end = json.JSONDecoder().raw_decode(payload)
        except ValueError as exc:
            raise http.LinkError("抖音分享页的数据解析失败：%s" % exc) from exc
        if isinstance(obj, dict):
            return obj
        raise http.LinkError("抖音分享页的数据格式不对")


def _pick_item(data: dict) -> dict:
    loader = data.get("loaderData") or {}
    pages = [loader.get("video_(id)/page"), loader.get("note_(id)/page")]
    for page in pages:
        items = (((page or {}).get("videoInfoRes") or {}).get("item_list")) or []
        if items:
            return items[0]
    raise http.LinkError("抖音分享页没有返回作品（可能已删除或仅自己可见）")


def _douyin_title(desc: str, vid: str) -> str:
    """从作品文案里取一个像标题的短句。

    抖音没有独立的标题字段，``desc`` 就是全部文案；不少作品只写话题和
    @，或者把话题直接粘在正文后面。逐行剥掉话题/提及，取第一条还有
    正文的行；全都没有就回退到作品号。
    """
    for line in (desc or "").splitlines():
        text = _HASHTAG_RE.sub(" ", line)
        text = _MENTION_RE.sub(" ", text)
        text = re.sub(r"\s+", " ", text).strip()
        # 以 # 开头但后面紧跟标点的，多半是正文不是话题（如「#，2026…」）。
        text = text.lstrip("#＃").lstrip("，。！？、,.!?;；:：").strip()
        if text:
            return text[:80]
    return "抖音视频 %s" % vid


def _duration_seconds(value) -> float:
    try:
        seconds = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return seconds / 1000.0 if seconds > 1000 else seconds


def _play_url(item: dict) -> str:
    video = item.get("video") or {}
    play = video.get("play_addr") or {}
    token = play.get("uri")
    if token:
        return "%s?video_id=%s&ratio=1080p" % (_PLAY, token)
    for candidate in play.get("url_list") or []:
        if candidate:
            return candidate.replace("playwm", "play")
    raise http.LinkError("没拿到抖音视频的播放地址")


async def resolve(
    url: str,
    *,
    cache_dir: Path,
    max_bytes: int,
    max_seconds: float,
    cookies_text: str = "",
    timeout: float = 20.0,
) -> SiteVideo:
    async with http.client(
        headers={"User-Agent": _UA, "Referer": "https://www.iesdouyin.com/"},
        cookies=http.parse_cookies(cookies_text),
        timeout=timeout,
    ) as cli:
        final = await _expand(cli, url)
        vid = _extract_id(final) or _extract_id(url)
        if not vid:
            raise http.LinkError("没从链接里认出抖音作品号")

        await _ensure_ttwid(cli)
        share = "https://www.iesdouyin.com/share/video/%s/" % vid
        try:
            resp = await cli.get(share, headers={"Referer": "https://www.iesdouyin.com/"})
        except Exception as exc:  # noqa: BLE001
            raise http.LinkError("请求抖音分享页失败：%s" % exc) from exc
        if resp.status_code != 200:
            raise http.LinkError("抖音分享页返回 HTTP %d" % resp.status_code)

        item = _pick_item(_parse_router(resp.text))
        if item.get("images"):
            raise http.LinkError("这是抖音图文作品，里面没有视频")
        video = item.get("video") or {}
        if not video:
            raise http.LinkError("这个抖音作品没有视频")

        duration = _duration_seconds(video.get("duration"))
        if max_seconds and duration > max_seconds:
            raise http.LinkError("视频时长 %.0f 秒，超过上限 %.0f 秒"
                                 % (duration, max_seconds))

        desc = (item.get("desc") or "").strip()
        title = _douyin_title(desc, vid)
        author = ((item.get("author") or {}).get("nickname") or "").strip()

        dest = cache_dir / ("douyin-%s.mp4" % vid)
        if dest.is_file() and dest.stat().st_size > 0:
            return SiteVideo(str(dest), title, author, duration, "抖音", desc=desc)

        media = _play_url(item)
        try:
            await http.download(cli, media, dest, max_bytes=max_bytes,
                                headers={"Referer": share})
        except http.TooLarge:
            raise
        except Exception as exc:  # noqa: BLE001
            raise http.LinkError("下载抖音视频失败：%s" % exc) from exc
        return SiteVideo(str(dest), title, author, duration, "抖音", desc=desc)
