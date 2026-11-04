# -*- coding: utf-8 -*-
"""B 站视频链接 -> 本地 mp4（内置实现，不依赖别的插件）。

链路（2026-11 实测，匿名可用）：

1. 短链 b23.tv 先跟随跳转，从最终 URL 里取 BV 号；
2. 先领一个 buvid3/buvid4 游客 cookie（不带它调 API 会 412）；
3. `x/web-interface/view` 取标题 / UP / 时长 / 分 P 的 cid；
4. `x/player/playurl`（fnval=16，DASH）取视频流；匿名一般最高 480P；
5. 流式下载视频流（音频不需要，帧提取只读画面）到插件缓存目录。

接口字段参考自 MIT 许可的 astrbot_plugin_parser（Zhalslar），代码为独立实现。
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import http
from .site_types import SiteVideo

_HOME = "https://www.bilibili.com/"
_FINGER = "https://api.bilibili.com/x/frontend/finger/spi"
_VIEW = "https://api.bilibili.com/x/web-interface/view"
_PLAYURL = "https://api.bilibili.com/x/player/playurl"

_BV_RE = re.compile(r"BV[0-9A-Za-z]{10}", re.I)
_AV_RE = re.compile(r"(?:/video/av|^av)(\d+)", re.I)
_P_RE = re.compile(r"[?&]p=(\d+)")

# B 站清晰度编号（qn）。未登录一般只能拿到 480P 及以下。
_QN = {"360p": 16, "480p": 32, "720p": 64, "1080p": 80}


def _cookies_dict(text: str) -> dict[str, str]:
    """把 `SESSDATA=xx; bili_jct=yy` 这种文本解析成 cookie 字典。"""
    return http.parse_cookies(text)


def _extract_target(url: str) -> tuple[str | None, str | None]:
    """从 URL 里取 (bvid, aid)。BV 号大小写敏感，原样保留。"""
    match = _BV_RE.search(url)
    if match:
        return match.group(0), None
    match = _AV_RE.search(urlsplit(url).path)
    if match:
        return None, match.group(1)
    return None, None


def _page_no(url: str) -> int:
    match = _P_RE.search(url) or re.search(r"[?&]p=(\d+)", urlsplit(url).query)
    return max(1, int(match.group(1))) if match else 1


async def _ensure_buvid(cli) -> None:
    """没有 buvid3 时先领游客 cookie，否则 API 会 412。"""
    if cli.cookies.get("buvid3"):
        return
    try:
        data = await http.get_json(cli, _FINGER)
        payload = data.get("data") or {}
        if payload.get("b_3"):
            cli.cookies.set("buvid3", payload["b_3"], domain=".bilibili.com")
        if payload.get("b_4"):
            cli.cookies.set("buvid4", payload["b_4"], domain=".bilibili.com")
    except Exception:  # noqa: BLE001
        # 领不到也继续试：有些视频匿名直连也能过。
        return


def _pick_stream(streams: list[dict], target_height: int) -> dict:
    """优先 AVC（兼容性最好），其次尽量接近目标清晰度。"""
    avc = [s for s in streams if s.get("codecid") == 7]
    pool = avc or streams
    fit = [s for s in pool if int(s.get("height") or 0) <= target_height]
    if fit:
        return max(fit, key=lambda s: (int(s.get("height") or 0),
                                       int(s.get("bandwidth") or 0)))
    return min(pool, key=lambda s: int(s.get("height") or 0))


def _api_error(data: dict, what: str) -> http.LinkError:
    code = data.get("code")
    message = (data.get("message") or "").strip()
    if code == -412:
        return http.LinkError("B 站接口风控了（412），稍后再试")
    return http.LinkError("B 站%s接口报错：%s" % (what, message or ("code=%s" % code)))


async def _expand(cli, url: str) -> str:
    """b23.tv 短链跟随跳转，返回最终 URL（页面 412 也没关系，看 URL 就够）。"""
    host = (urlsplit(url).hostname or "").lower()
    if host not in ("b23.tv", "bili2233.cn"):
        return url
    try:
        resp = await cli.get(url)
        return str(resp.url)
    except Exception as exc:  # noqa: BLE001
        raise http.LinkError("展开 B 站短链失败：%s" % exc) from exc


async def resolve(
    url: str,
    *,
    cache_dir: Path,
    max_bytes: int,
    max_seconds: float,
    quality: str = "480p",
    cookies_text: str = "",
    timeout: float = 20.0,
) -> SiteVideo:
    cookies = _cookies_dict(cookies_text)
    async with http.client(headers={"User-Agent": http.DESKTOP_UA,
                                   "Referer": _HOME}, cookies=cookies,
                           timeout=timeout) as cli:
        final = await _expand(cli, url)
        bvid, aid = _extract_target(final)
        if not bvid and not aid:
            raise http.LinkError("没从链接里认出 B 站视频号（BV/av）")
        await _ensure_buvid(cli)

        params = {"bvid": bvid} if bvid else {"aid": aid}
        info = await http.get_json(cli, _VIEW, params=params,
                                   headers={"Referer": _HOME})
        if info.get("code") != 0:
            raise _api_error(info, "视频信息")
        data = info.get("data") or {}
        pages = data.get("pages") or []
        if not pages:
            raise http.LinkError("这个视频没有可读的分 P 信息")

        page_no = _page_no(final)
        page = next((p for p in pages if int(p.get("page") or 0) == page_no), None)
        if page is None:
            raise http.LinkError("这个视频没有第 %d P" % page_no)

        duration = float(page.get("duration") or data.get("duration") or 0)
        if max_seconds and duration > max_seconds:
            raise http.LinkError("视频时长 %.0f 秒，超过上限 %.0f 秒"
                                 % (duration, max_seconds))

        title = (data.get("title") or "").strip() or (
            "BV%s" % bvid if bvid else "av%s" % aid
        )
        author = ((data.get("owner") or {}).get("name") or "").strip()
        cid = page.get("cid")
        if not cid:
            raise http.LinkError("没拿到这个分 P 的 cid")

        target_height = int(quality.rstrip("p") or 480)
        ref = "https://www.bilibili.com/video/%s" % (bvid or ("av%s" % aid))
        play = await http.get_json(
            cli,
            _PLAYURL,
            params={
                "bvid": bvid or "",
                "aid": aid or "",
                "cid": cid,
                "qn": _QN.get(quality, 32),
                "fnval": 16,
                "fourk": 1,
                "platform": "pc",
            },
            headers={"Referer": ref},
        )
        if play.get("code") != 0:
            raise _api_error(play, "播放地址")
        dash = (play.get("data") or {}).get("dash") or {}
        streams = dash.get("video") or []
        if not streams:
            raise http.LinkError("没拿到可下载的视频流（可能是付费/大会员内容）")

        stream = _pick_stream(streams, target_height)
        height = int(stream.get("height") or 0)
        dest = cache_dir / ("bili-%s-p%d-%dp.mp4"
                            % (bvid or ("av%s" % aid), page_no, height))
        if dest.is_file() and dest.stat().st_size > 0:
            return SiteVideo(str(dest), title, author, duration, "哔哩哔哩", page_no)

        urls = [stream.get("baseUrl") or stream.get("base_url") or ""]
        urls += list(stream.get("backupUrl") or stream.get("backup_url") or [])
        last_error: Exception | None = None
        for media_url in [u for u in urls if u]:
            try:
                await http.download(cli, media_url, dest,
                                    max_bytes=max_bytes, headers={"Referer": ref})
                last_error = None
                break
            except http.TooLarge:
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
        if last_error is not None:
            raise http.LinkError("下载 B 站视频流失败：%s" % last_error)
        return SiteVideo(str(dest), title, author, duration, "哔哩哔哩", page_no)
