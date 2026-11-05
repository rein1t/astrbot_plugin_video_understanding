# -*- coding: utf-8 -*-
"""抖音解析器的离线单测：作品号、JSON 结构、播放地址与完整链路。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import douyin, http  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
VID = "7521023890996514083"


def _router() -> dict:
    return json.loads((FIXTURES / "douyin_router.json").read_text(encoding="utf-8"))


def _html(router: dict) -> str:
    return (
        "<html><script>window._ROUTER_DATA = "
        + json.dumps(router, ensure_ascii=False)
        + ";</script></html>"
    )


class ExtractIdTest(unittest.TestCase):
    def test_common_urls(self) -> None:
        self.assertEqual(VID, douyin._extract_id("https://www.douyin.com/video/" + VID))
        self.assertEqual(
            VID, douyin._extract_id("https://www.iesdouyin.com/share/video/%s/" % VID)
        )
        self.assertEqual(VID, douyin._extract_id("https://m.douyin.com/share/note/%s" % VID))
        self.assertEqual(
            VID, douyin._extract_id("https://www.douyin.com/jingxuan?modal_id=%s" % VID)
        )
        self.assertEqual(VID, douyin._extract_id("https://www.douyin.com/video/%s" % VID))


class HelpersTest(unittest.TestCase):
    def test_duration_ms_to_seconds(self) -> None:
        self.assertAlmostEqual(319.854, douyin._duration_seconds(319854))
        self.assertAlmostEqual(12.0, douyin._duration_seconds(12))

    def test_douyin_title_strips_tags_and_mentions(self) -> None:
        self.assertEqual(
            "山丘｜李宗盛",
            douyin._douyin_title("山丘｜李宗盛\n#山丘 #李宗盛", VID),
        )
        self.assertEqual(
            "正文",
            douyin._douyin_title("#话题 @某人\n正文 #尾巴", VID),
        )
        self.assertEqual(
            "正文",
            douyin._douyin_title("正文#话题#另一个 @某人", VID),
        )
        self.assertEqual(
            "正文",
            douyin._douyin_title("#话题，正文", VID),
        )
        self.assertEqual(
            "C#语言",
            douyin._douyin_title("C#语言", VID),
        )
        self.assertTrue(
            douyin._douyin_title(
                "#，2026抖音算法完整版解析｜做号必看 吃透直接起飞", VID
            ).startswith("2026抖音")
        )
        self.assertEqual(
            "抖音视频 " + VID,
            douyin._douyin_title("#话题 @某人", VID),
        )

    def test_play_url_prefers_token(self) -> None:
        item = {"video": {"play_addr": {"uri": "v0200fg", "url_list": ["https://x/playwm/"]}}}
        self.assertEqual(
            "https://aweme.snssdk.com/aweme/v1/play/?video_id=v0200fg&ratio=1080p",
            douyin._play_url(item),
        )

    def test_play_url_strips_watermark(self) -> None:
        item = {"video": {"play_addr": {"url_list": ["https://x/aweme/v1/playwm/?a=1"]}}}
        self.assertEqual("https://x/aweme/v1/play/?a=1", douyin._play_url(item))

    def test_play_url_missing(self) -> None:
        with self.assertRaises(http.LinkError):
            douyin._play_url({"video": {}})

    def test_parse_router_and_pick_item(self) -> None:
        data = douyin._parse_router(_html(_router()))
        item = douyin._pick_item(data)
        self.assertIn("李宗盛", item["desc"])
        self.assertEqual(319854, item["video"]["duration"])

    def test_empty_router_is_reported(self) -> None:
        with self.assertRaises(http.LinkError):
            douyin._pick_item({"loaderData": {"video_(id)/page": {"videoInfoRes": {}}}})
        with self.assertRaises(http.LinkError):
            douyin._parse_router("<html>验证码</html>")


class ResolveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name)
        self.calls: list[str] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _transport(self, *, images: bool = False, download: int = 4096, redirect: bool = False):
        router = _router()
        item = router["loaderData"]["video_(id)/page"]["videoInfoRes"]["item_list"][0]
        if images:
            item["images"] = [{"url_list": ["https://img.example/1.jpg"]}]
            item["video"] = None

        def handler(request: httpx.Request) -> httpx.Response:
            self.calls.append(str(request.url))
            host = request.url.host
            path = request.url.path
            if host == "ttwid.bytedance.com":
                return httpx.Response(
                    200,
                    json={"status_code": 0, "redirect_url": "https://www.iesdouyin.com/cb?t=1"},
                    request=request,
                )
            if host == "www.iesdouyin.com" and path == "/cb":
                return httpx.Response(200, text="ok", request=request)
            if host == "www.iesdouyin.com" and path.startswith("/share/video/"):
                return httpx.Response(200, text=_html(router), request=request)
            if host == "v.douyin.com" and redirect:
                return httpx.Response(
                    302,
                    headers={"Location": "https://www.douyin.com/video/" + VID},
                    request=request,
                )
            if host == "aweme.snssdk.com":
                if download < 0:
                    return httpx.Response(500, request=request)
                return httpx.Response(200, content=b"v" * download, request=request)
            return httpx.Response(404, request=request)

        return httpx.MockTransport(handler)

    def _patch_client(self, transport: httpx.MockTransport):
        def factory(**kwargs):
            return httpx.AsyncClient(
                transport=transport,
                headers=kwargs.get("headers") or {},
                cookies=kwargs.get("cookies") or {},
                follow_redirects=True,
            )

        return mock.patch.object(douyin.http, "client", new=factory)

    async def test_end_to_end_downloads(self) -> None:
        with self._patch_client(self._transport()):
            site = await douyin.resolve(
                "https://www.douyin.com/video/" + VID,
                cache_dir=self.cache,
                max_bytes=10 * 1024 * 1024,
                max_seconds=900,
            )
        self.assertEqual("抖音", site.platform)
        self.assertIn("李宗盛", site.title)
        self.assertIn("#李宗盛", site.desc)
        self.assertAlmostEqual(319.854, site.duration)
        self.assertTrue(site.path.endswith("douyin-%s.mp4" % VID))
        self.assertEqual(4096, Path(site.path).stat().st_size)

    async def test_short_link_redirect(self) -> None:
        with self._patch_client(self._transport(redirect=True)):
            site = await douyin.resolve(
                "https://v.douyin.com/_2ljF4AmKL8",
                cache_dir=self.cache,
                max_bytes=10 * 1024 * 1024,
                max_seconds=900,
            )
        self.assertTrue(Path(site.path).is_file())

    async def test_images_are_not_videos(self) -> None:
        with self._patch_client(self._transport(images=True)):
            with self.assertRaises(http.LinkError) as ctx:
                await douyin.resolve(
                    "https://www.douyin.com/video/" + VID,
                    cache_dir=self.cache,
                    max_bytes=1024,
                    max_seconds=900,
                )
        self.assertIn("图文", str(ctx.exception))

    async def test_duration_limit(self) -> None:
        with self._patch_client(self._transport()):
            with self.assertRaises(http.LinkError) as ctx:
                await douyin.resolve(
                    "https://www.douyin.com/video/" + VID,
                    cache_dir=self.cache,
                    max_bytes=1024,
                    max_seconds=10,
                )
        self.assertIn("超过上限", str(ctx.exception))

    async def test_download_failure_is_reported(self) -> None:
        with self._patch_client(self._transport(download=-1)):
            with self.assertRaises(http.LinkError):
                await douyin.resolve(
                    "https://www.douyin.com/video/" + VID,
                    cache_dir=self.cache,
                    max_bytes=1024,
                    max_seconds=900,
                )


if __name__ == "__main__":
    unittest.main()
