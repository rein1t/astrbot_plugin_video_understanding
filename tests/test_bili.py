# -*- coding: utf-8 -*-
"""B 站解析器的离线单测：URL 解析、选流、以及用固定样本走完整链路。"""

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

from tests._stub import install  # noqa: E402

install()

from core import bili, http  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class ExtractTargetTest(unittest.TestCase):
    def test_bv_url(self) -> None:
        self.assertEqual(
            ("BV1Rp4c68EBj", None),
            bili._extract_target("https://www.bilibili.com/video/BV1Rp4c68EBj?p=2"),
        )

    def test_bv_is_case_sensitive(self) -> None:
        self.assertEqual(
            ("BV1Rp4c68EBj", None),
            bili._extract_target("https://b23.tv/BV1Rp4c68EBj"),
        )

    def test_av_url(self) -> None:
        self.assertEqual(
            (None, "170001"),
            bili._extract_target("https://www.bilibili.com/video/av170001"),
        )

    def test_page_no(self) -> None:
        self.assertEqual(2, bili._page_no("https://www.bilibili.com/video/BV1x?p=2"))
        self.assertEqual(1, bili._page_no("https://www.bilibili.com/video/BV1x"))
        self.assertEqual(3, bili._page_no("https://b23.tv/x?spm=1&p=3"))

    def test_cookies(self) -> None:
        self.assertEqual(
            {"SESSDATA": "abc", "bili_jct": "def"},
            bili._cookies_dict("SESSDATA=abc; bili_jct=def"),
        )
        self.assertEqual({}, bili._cookies_dict(""))


class CookieParseTest(unittest.TestCase):
    """主人只贴裸 SESSDATA 值（没有 SESSDATA= 前缀）也必须能用。"""

    BARE = "0a1b2c3d%2C1700000000%2Cabcdef0123456789%2C*01"

    def test_bare_sessdata_gets_key(self) -> None:
        self.assertEqual({"SESSDATA": self.BARE}, bili._cookies_dict(self.BARE))

    def test_bare_sessdata_with_surrounding_space(self) -> None:
        self.assertEqual(
            {"SESSDATA": self.BARE}, bili._cookies_dict("  %s\n" % self.BARE)
        )

    def test_full_cookie_string_unchanged(self) -> None:
        self.assertEqual(
            {"SESSDATA": self.BARE, "bili_jct": "xyz", "buvid3": "b3"},
            bili._cookies_dict("SESSDATA=%s; bili_jct=xyz; buvid3=b3" % self.BARE),
        )

    def test_newline_separated_cookie_string(self) -> None:
        self.assertEqual(
            {"SESSDATA": self.BARE, "bili_jct": "xyz"},
            bili._cookies_dict("SESSDATA=%s\nbili_jct=xyz" % self.BARE),
        )

    def test_short_plain_text_is_not_a_cookie(self) -> None:
        # 太短且没有等号：不猜成 SESSDATA，保持空字典（不误配登录态）。
        self.assertEqual({}, bili._cookies_dict("随便一句话"))

    def test_http_helpers_are_shared(self) -> None:
        # 规范化规则下沉在 core/http.py，B 站解析器与字幕链路共用同一份。
        self.assertEqual("SESSDATA=" + self.BARE, http.normalize_cookie_text(self.BARE))
        full = "SESSDATA=%s; bili_jct=xyz" % self.BARE
        self.assertEqual(full, http.normalize_cookie_text(full))
        self.assertEqual("", http.normalize_cookie_text(""))
        self.assertEqual({}, http.parse_cookie_text(""))
        self.assertEqual({"SESSDATA": self.BARE}, http.parse_cookie_text(self.BARE))


class PickStreamTest(unittest.TestCase):
    STREAMS = [
        {"height": 480, "codecid": 7, "bandwidth": 800},
        {"height": 480, "codecid": 12, "bandwidth": 900},
        {"height": 360, "codecid": 12, "bandwidth": 300},
        {"height": 360, "codecid": 7, "bandwidth": 400},
    ]

    def test_prefers_avc_at_target_height(self) -> None:
        picked = bili._pick_stream(self.STREAMS, 480)
        self.assertEqual((480, 7), (picked["height"], picked["codecid"]))

    def test_falls_back_to_lowest_when_no_fit(self) -> None:
        picked = bili._pick_stream(self.STREAMS, 360)
        self.assertEqual((360, 7), (picked["height"], picked["codecid"]))

    def test_uses_all_codecs_when_no_avc(self) -> None:
        picked = bili._pick_stream(
            [{"height": 720, "codecid": 12}, {"height": 1080, "codecid": 13}], 480
        )
        self.assertEqual(720, picked["height"])


class ResolveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name)
        self.calls: list[str] = []
        self.cookies: list[str] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _transport(self, fail_download: bool = False) -> httpx.MockTransport:
        view = _fixture("bili_view.json")
        play = _fixture("bili_playurl.json")
        spi = _fixture("bili_spi.json")

        def handler(request: httpx.Request) -> httpx.Response:
            self.calls.append(str(request.url))
            self.cookies.append(request.headers.get("cookie", ""))
            path = request.url.path
            if request.url.host == "b23.tv":
                return httpx.Response(
                    302,
                    headers={
                        "Location": "https://www.bilibili.com/video/BV1Rp4c68EBj?p=1"
                    },
                    request=request,
                )
            if path == "/x/frontend/finger/spi":
                return httpx.Response(200, json=spi, request=request)
            if path == "/x/web-interface/view":
                return httpx.Response(200, json=view, request=request)
            if path == "/x/player/playurl":
                return httpx.Response(200, json=play, request=request)
            if request.url.host == "cdn.example.com":
                if fail_download:
                    return httpx.Response(500, request=request)
                return httpx.Response(200, content=b"x" * 2048, request=request)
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

        return mock.patch.object(bili.http, "client", new=factory)

    async def test_end_to_end_downloads_avc_480(self) -> None:
        with self._patch_client(self._transport()):
            site = await bili.resolve(
                "https://www.bilibili.com/video/BV1Rp4c68EBj",
                cache_dir=self.cache,
                max_bytes=10 * 1024 * 1024,
                max_seconds=600,
            )
        self.assertEqual("哔哩哔哩", site.platform)
        self.assertEqual("全世界都在养鱼，只有我在思考鱼怎么炒才好", site.title)
        self.assertEqual(12.0, site.duration)
        self.assertEqual(1, site.page)
        # 链接只有 BV 号时，aid/bvid/cid 也要从 view 接口补齐，字幕接口要用。
        self.assertEqual("BV1Rp4c68EBj", site.bvid)
        self.assertEqual("117544664962741", site.aid)
        self.assertEqual(43253829559, site.cid)
        self.assertEqual(1, site.pages)
        self.assertTrue(site.path.endswith("bili-BV1Rp4c68EBj-p1-480p.mp4"))
        self.assertEqual(2048, Path(site.path).stat().st_size)
        self.assertTrue(any("v480_7.m4s" in c for c in self.calls))
        # 领过游客 cookie 后请求 view/playurl，cookie 里应有 buvid3
        self.assertTrue(any("buvid3=" in c for c in self.cookies))

    async def test_second_call_reuses_cache(self) -> None:
        transport = self._transport()
        with self._patch_client(transport):
            first = await bili.resolve(
                "https://b23.tv/oDMjP6H",
                cache_dir=self.cache,
                max_bytes=10 * 1024 * 1024,
                max_seconds=600,
            )
            before = len(self.calls)
            second = await bili.resolve(
                "https://www.bilibili.com/video/BV1Rp4c68EBj",
                cache_dir=self.cache,
                max_bytes=10 * 1024 * 1024,
                max_seconds=600,
            )
        self.assertEqual(first.path, second.path)
        self.assertFalse(
            any("cdn.example.com" in c for c in self.calls[before:]),
            "第二次不应再下载视频流",
        )

    async def test_bare_sessdata_cookie_reaches_request(self) -> None:
        # 主人只贴 SESSDATA 的值（没有 SESSDATA= 前缀）时，以前会解析成空字典，
        # 登录态直接丢掉；现在要补上键名并真正带进请求。
        raw = "0a1b2c3d%2C1700000000%2Cabcdef0123456789%2C*01"
        with self._patch_client(self._transport()):
            await bili.resolve(
                "https://www.bilibili.com/video/BV1Rp4c68EBj",
                cache_dir=self.cache,
                max_bytes=10 * 1024 * 1024,
                max_seconds=600,
                cookies_text=raw,
            )
        self.assertTrue(
            any("SESSDATA=" + raw in c for c in self.cookies),
            "裸 SESSDATA 值应补上键名后带进请求 cookie：%r" % self.cookies,
        )

    async def test_with_audio_downloads_audio_and_merges(self) -> None:
        async def fake_merge(ffmpeg, video, audio, dest, timeout):
            self.assertEqual("ffmpeg", ffmpeg)
            self.assertTrue(Path(video).is_file())
            self.assertTrue(Path(audio).is_file())
            Path(dest).write_bytes(b"merged")
            return True

        with self._patch_client(self._transport()), mock.patch.object(
            bili, "resolve_ffmpeg", return_value="ffmpeg"
        ), mock.patch.object(bili, "_merge_av", new=fake_merge):
            site = await bili.resolve(
                "https://www.bilibili.com/video/BV1Rp4c68EBj",
                cache_dir=self.cache,
                max_bytes=10 * 1024 * 1024,
                max_seconds=600,
                with_audio=True,
            )
        self.assertTrue(site.path.endswith("-av.mp4"))
        self.assertEqual(b"merged", Path(site.path).read_bytes())
        self.assertTrue(any("v480_7.m4s" in c for c in self.calls))
        self.assertTrue(any("a30280.m4s" in c for c in self.calls))
        # 临时 .m4s 不能留在缓存目录里
        self.assertEqual([], list(self.cache.glob("*.m4s")))

    async def test_audio_merge_failure_falls_back_to_silent(self) -> None:
        async def fake_merge(*args, **kwargs):
            return False

        with self._patch_client(self._transport()), mock.patch.object(
            bili, "resolve_ffmpeg", return_value="ffmpeg"
        ), mock.patch.object(bili, "_merge_av", new=fake_merge):
            site = await bili.resolve(
                "https://www.bilibili.com/video/BV1Rp4c68EBj",
                cache_dir=self.cache,
                max_bytes=10 * 1024 * 1024,
                max_seconds=600,
                with_audio=True,
            )
        self.assertTrue(site.path.endswith("-av.mp4"))
        self.assertEqual(2048, Path(site.path).stat().st_size)
        self.assertEqual([], list(self.cache.glob("*.m4s")))

    async def test_bad_link_reports_link_error(self) -> None:
        with self._patch_client(self._transport()):
            with self.assertRaises(http.LinkError):
                await bili.resolve(
                    "https://www.bilibili.com/",
                    cache_dir=self.cache,
                    max_bytes=1024,
                    max_seconds=600,
                )

    async def test_too_long_video_is_rejected(self) -> None:
        with self._patch_client(self._transport()):
            with self.assertRaises(http.LinkError) as ctx:
                await bili.resolve(
                    "https://www.bilibili.com/video/BV1Rp4c68EBj",
                    cache_dir=self.cache,
                    max_bytes=10 * 1024 * 1024,
                    max_seconds=5,
                )
        self.assertIn("超过上限", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
