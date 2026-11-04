# -*- coding: utf-8 -*-
"""B 站 / 抖音链接识别的单测（不启动 AstrBot）。"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import links  # noqa: E402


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


class _FakePlatform:
    display_name = "哔哩哔哩"


class _FakeAuthor:
    name = "测试UP"


class _FakeContent:
    def __init__(self, path=None, delay: float = 0.0) -> None:
        self.path = path
        self.delay = delay
        self.duration = 201.0

    async def get_path(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.path


class _FakeResult:
    def __init__(self, contents) -> None:
        self.platform = _FakePlatform()
        self.title = "一个用来测试的视频"
        self.author = _FakeAuthor()
        self.video_contents = contents


class _FakeParser:
    def __init__(self, result=None, delay: float = 0.0, exc: Exception | None = None) -> None:
        self.result = result
        self.delay = delay
        self.exc = exc
        self.calls: list[str] = []

    async def parse_url(self, url: str):
        self.calls.append(url)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.result


class FetchVideoTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        self._tmp.write(b"fake mp4")
        self._tmp.close()
        self.path = self._tmp.name

    def tearDown(self) -> None:
        Path(self.path).unlink(missing_ok=True)

    async def test_success_returns_path_and_note(self) -> None:
        parser = _FakeParser(_FakeResult([_FakeContent(self.path)]))
        res = await links.fetch_video_via_parser(parser, "https://b23.tv/x", timeout=5)
        self.assertTrue(res.ok)
        self.assertEqual(self.path, res.path)
        self.assertIn("哔哩哔哩", res.note)
        self.assertIn("一个用来测试的视频", res.note)
        self.assertIn("测试UP", res.note)
        self.assertIn("3:21", res.note)
        self.assertEqual(["https://b23.tv/x"], parser.calls)

    async def test_no_video_content(self) -> None:
        parser = _FakeParser(_FakeResult([]))
        res = await links.fetch_video_via_parser(parser, "https://b23.tv/x", timeout=5)
        self.assertFalse(res.ok)
        self.assertIsNone(res.path)
        self.assertIn("没解析出视频", res.note)

    async def test_parse_exception_is_reported(self) -> None:
        parser = _FakeParser(exc=RuntimeError("接口挂了"))
        res = await links.fetch_video_via_parser(parser, "https://b23.tv/x", timeout=5)
        self.assertFalse(res.ok)
        self.assertIn("链接解析失败", res.note)
        self.assertIn("接口挂了", res.note)

    async def test_parse_timeout_is_reported(self) -> None:
        parser = _FakeParser(_FakeResult([_FakeContent(self.path)]), delay=0.3)
        res = await links.fetch_video_via_parser(parser, "https://b23.tv/x", timeout=0.05)
        self.assertFalse(res.ok)
        self.assertIn("超时", res.note)

    async def test_download_timeout_is_reported(self) -> None:
        parser = _FakeParser(_FakeResult([_FakeContent(self.path, delay=0.3)]))
        res = await links.fetch_video_via_parser(parser, "https://b23.tv/x", timeout=0.1)
        self.assertFalse(res.ok)
        self.assertIn("下载超时", res.note)

    async def test_missing_downloaded_file(self) -> None:
        parser = _FakeParser(_FakeResult([_FakeContent("/no/such/file.mp4")]))
        res = await links.fetch_video_via_parser(parser, "https://b23.tv/x", timeout=5)
        self.assertFalse(res.ok)
        self.assertIn("不存在", res.note)

    async def test_transcoded_lc_fallback(self) -> None:
        """解析器发过聊天后可能把原文件转成 _lc.mp4 并删掉原文件。"""
        base = Path(self.path).with_suffix(".webm")
        lc = base.with_name(base.stem + "_lc.mp4")
        lc.write_bytes(b"fake lc")
        try:
            parser = _FakeParser(_FakeResult([_FakeContent(str(base))]))
            res = await links.fetch_video_via_parser(parser, "https://b23.tv/x", timeout=5)
            self.assertTrue(res.ok)
            self.assertEqual(str(lc), res.path)
        finally:
            lc.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
