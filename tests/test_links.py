# -*- coding: utf-8 -*-
"""B 站 / 抖音链接识别的单测（不启动 AstrBot，不联网）。"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import http, links  # noqa: E402
from core.site_types import SiteVideo  # noqa: E402


class IsMediaLinkTest(unittest.TestCase):
    def test_supported_hosts(self) -> None:
        for url in (
            "https://b23.tv/abc123",
            "https://www.bilibili.com/video/BV1xx411c7mD",
            "http://m.bilibili.com/video/av123",
            "https://v.douyin.com/iRNBho6/",
            "https://www.douyin.com/video/7300000000000000000",
            "https://www.iesdouyin.com/share/video/7300000000000000000/",
        ):
            with self.subTest(url=url):
                self.assertTrue(links.is_media_link(url))

    def test_rejects_other_links(self) -> None:
        for url in (
            "https://www.youtube.com/watch?v=abc",
            "https://github.com/a/b",
            "https://bilibili.com.evil.example/video/1",
            "https://example.com/?next=https://b23.tv/abc",
            "ftp://b23.tv/abc",
            "not a url",
        ):
            with self.subTest(url=url):
                self.assertFalse(links.is_media_link(url))


class ExtractLinksTest(unittest.TestCase):
    def test_extracts_from_chinese_text(self) -> None:
        text = "鱼 看看这个https://b23.tv/AbCd12，讲得不错。"
        self.assertEqual(["https://b23.tv/AbCd12"], links.extract_links(text))

    def test_dedupes_and_keeps_order(self) -> None:
        text = (
            "https://www.bilibili.com/video/BV1aa411c7mA "
            "https://www.bilibili.com/video/BV1aa411c7mA "
            "https://v.douyin.com/xyz/"
        )
        self.assertEqual(
            [
                "https://www.bilibili.com/video/BV1aa411c7mA",
                "https://v.douyin.com/xyz/",
            ],
            links.extract_links(text),
        )

    def test_strips_trailing_punctuation(self) -> None:
        for tail in ("。", "，", "）", ")", "!", "?", "'"):
            with self.subTest(tail=tail):
                got = links.extract_links("https://b23.tv/abc" + tail)
                self.assertEqual(["https://b23.tv/abc"], got)

    def test_ignores_non_media_and_multiple_texts(self) -> None:
        got = links.extract_links(
            "https://github.com/x", "看 https://v.douyin.com/ok/ 和 https://example.com"
        )
        self.assertEqual(["https://v.douyin.com/ok/"], got)

    def test_uppercase_scheme_and_host(self) -> None:
        got = links.extract_links("HTTPS://B23.TV/AbC")
        self.assertEqual(["HTTPS://B23.TV/AbC"], got)


class DescribeTest(unittest.TestCase):
    def test_full(self) -> None:
        site = SiteVideo(
            "/tmp/bili-BV1xx411c7mD-p2-480p.mp4",
            "标题" * 40,
            "测试UP",
            201.0,
            "哔哩哔哩",
            2,
        )
        note = links.describe(site)
        self.assertIn("链接视频｜哔哩哔哩", note)
        self.assertIn("《", note)
        self.assertIn("…》", note)  # 标题超过 60 字被截断
        self.assertIn("作者 测试UP", note)
        self.assertIn("时长 3:21", note)
        self.assertIn("第 2 P", note)
        self.assertIn("bili-BV1xx411c7mD-p2-480p.mp4", note)

    def test_minimal(self) -> None:
        note = links.describe(SiteVideo("x.mp4", "", "", 0, "抖音"))
        self.assertEqual("链接视频｜抖音｜已下载到 x.mp4", note)


class FetchVideoTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        self._tmp.write(b"fake mp4")
        self._tmp.close()
        self.path = self._tmp.name

    def tearDown(self) -> None:
        Path(self.path).unlink(missing_ok=True)

    async def test_success_passes_limits_and_builds_note(self) -> None:
        seen: dict = {}

        async def fake(url, **kwargs):
            seen.update(kwargs)
            return SiteVideo(self.path, "一个用来测试的视频", "测试UP", 201.0, "哔哩哔哩")

        with mock.patch.object(links.sites, "resolve", new=fake):
            res = await links.fetch_video(
                "https://b23.tv/x",
                cache_dir=Path(tempfile.gettempdir()),
                timeout=5,
                max_mb=40,
                max_minutes=3,
                quality="720p",
                bili_cookies="SESSDATA=abc",
                with_audio=True,
                ffmpeg="C:/ffmpeg.exe",
            )
        self.assertTrue(res.ok)
        self.assertEqual(self.path, res.path)
        self.assertIn("哔哩哔哩", res.note)
        self.assertIn("一个用来测试的视频", res.note)
        self.assertEqual(40 * 1024 * 1024, seen["max_bytes"])
        self.assertEqual(180.0, seen["max_seconds"])
        self.assertEqual("720p", seen["quality"])
        self.assertEqual("SESSDATA=abc", seen["bili_cookies"])
        self.assertIs(True, seen["with_audio"])
        self.assertEqual("C:/ffmpeg.exe", seen["ffmpeg"])

    async def test_link_error_is_reported(self) -> None:
        async def fake(url, **kwargs):
            raise http.LinkError("这个链接里没解析出视频")

        with mock.patch.object(links.sites, "resolve", new=fake):
            res = await links.fetch_video("https://b23.tv/x", cache_dir=Path("."))
        self.assertFalse(res.ok)
        self.assertIsNone(res.path)
        self.assertIn("没解析出视频", res.note)

    async def test_unexpected_error_is_reported(self) -> None:
        async def fake(url, **kwargs):
            raise RuntimeError("接口挂了")

        with mock.patch.object(links.sites, "resolve", new=fake):
            res = await links.fetch_video("https://b23.tv/x", cache_dir=Path("."))
        self.assertFalse(res.ok)
        self.assertIn("链接解析失败", res.note)
        self.assertIn("接口挂了", res.note)

    async def test_timeout_is_reported(self) -> None:
        async def fake(url, **kwargs):
            await asyncio.sleep(0.3)
            return SiteVideo(self.path, "t", "a", 1.0, "抖音")

        with mock.patch.object(links.sites, "resolve", new=fake):
            res = await links.fetch_video(
                "https://b23.tv/x", cache_dir=Path("."), timeout=0.1
            )
        self.assertFalse(res.ok)
        self.assertIn("超时", res.note)


class TimeoutBudgetTest(unittest.IsolatedAsyncioTestCase):
    """`link_timeout` 必须原样生效：不能再被强行压回 30 秒。"""

    async def _seen_timeout(self, **kwargs) -> float:
        seen: dict = {}

        async def fake(url, **kw):
            seen.update(kw)
            return SiteVideo("x.mp4", "标题", "UP", 1.0, "哔哩哔哩")

        with mock.patch.object(links.sites, "resolve", new=fake):
            res = await links.fetch_video(
                "https://b23.tv/x",
                cache_dir=Path(tempfile.gettempdir()),
                **kwargs,
            )
        self.assertTrue(res.ok)
        return seen["timeout"]

    async def test_long_budget_is_not_capped(self) -> None:
        # 线上配置默认 90 秒；旧实现 min(30, budget) 会把它压成 30 秒。
        self.assertEqual(90.0, await self._seen_timeout(timeout=90))
        self.assertEqual(120.0, await self._seen_timeout(timeout=120))

    async def test_custom_budget_passes_through(self) -> None:
        self.assertEqual(45.5, await self._seen_timeout(timeout=45.5))

    async def test_default_budget_is_90(self) -> None:
        self.assertEqual(90.0, links.DEFAULT_TIMEOUT)
        self.assertEqual(90.0, await self._seen_timeout())

    async def test_non_positive_budget_falls_back_to_default(self) -> None:
        for value in (0, 0.0, -5, -0.1, None, "abc"):
            with self.subTest(value=value):
                self.assertEqual(
                    links.DEFAULT_TIMEOUT, await self._seen_timeout(timeout=value)
                )

    async def test_tiny_positive_budget_is_floored(self) -> None:
        # 0.05 秒没有意义（wait_for 会立刻超时），下限 0.2 秒。
        self.assertEqual(0.2, await self._seen_timeout(timeout=0.05))

    def test_link_budget_normalizes(self) -> None:
        self.assertEqual(90.0, links.link_budget(None))
        self.assertEqual(90.0, links.link_budget(0))
        self.assertEqual(90.0, links.link_budget(-1))
        self.assertEqual(90.0, links.link_budget(float("nan")))
        self.assertEqual(90.0, links.link_budget(float("inf")))
        self.assertEqual(0.2, links.link_budget(0.01))
        self.assertEqual(90.0, links.link_budget(90))

    async def test_budget_is_the_outer_deadline(self) -> None:
        """整条链路的外层预算同样是 budget：90 秒不会被等成 30 秒。"""

        async def fake(url, **kw):
            await asyncio.sleep(0.4)
            return SiteVideo("x.mp4", "t", "a", 1.0, "哔哩哔哩")

        with mock.patch.object(links.sites, "resolve", new=fake):
            res = await links.fetch_video(
                "https://b23.tv/x", cache_dir=Path("."), timeout=0.2
            )
        self.assertFalse(res.ok)
        self.assertIn("超时", res.note)


if __name__ == "__main__":
    unittest.main()
