# -*- coding: utf-8 -*-
"""文字增强：时间轴格式化、缓存、B 站选轨与字幕解析。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests._stub import install  # noqa: E402

install()

from core import transcript  # noqa: E402
from core.site_types import SiteVideo  # noqa: E402


def _cue(start, end, text):
    return transcript.Cue(float(start), float(end), text)


class FormatTest(unittest.TestCase):
    def test_fmt_ts(self) -> None:
        self.assertEqual("00:00", transcript.fmt_ts(0))
        self.assertEqual("01:05", transcript.fmt_ts(65.9))
        self.assertEqual("00:00", transcript.fmt_ts(-3))

    def test_clean_inline(self) -> None:
        self.assertEqual("a b", transcript.clean_inline("a\n\n b\t"))
        self.assertEqual("", transcript.clean_inline(None))

    def test_format_cues_breaks_on_gap_and_budget(self) -> None:
        cues = [
            _cue(0, 1, "第一句"),
            _cue(1.2, 2, "接上"),
            _cue(10, 11, "隔了很久"),
        ]
        out = transcript.format_cues(cues, 200)
        self.assertIn("[00:00] 第一句接上", out)
        self.assertIn("[00:10] 隔了很久", out)

    def test_format_cues_truncates(self) -> None:
        cues = [
            _cue(i, i + 1, "这是一句比较长的字幕内容" * 4)
            for i in range(0, 300, 5)
        ]
        out = transcript.format_cues(cues, 1000)
        self.assertIn("字幕已截断", out)
        self.assertLessEqual(len(out), 1100)

    def test_format_plain(self) -> None:
        self.assertEqual("a b c", transcript.format_plain(" a\nb c ", 200))
        out = transcript.format_plain("字" * 500, 200)
        self.assertTrue(out.endswith("…"))
        self.assertLessEqual(len(out), 200)

    def test_bili_info(self) -> None:
        site = SiteVideo(
            "a.mp4", "标题", "UP", 65, "哔哩哔哩", 2,
            bvid="BV1", cid=9, desc="简介" * 300, pages=3,
        )
        out = transcript.format_bili_info(site, 50)
        self.assertIn("【B站视频信息】", out)
        self.assertIn("标题：标题", out)
        self.assertIn("UP主：UP", out)
        self.assertIn("时长：01:05", out)
        self.assertIn("分P：第 2/3 P", out)
        self.assertIn("简介：", out)
        self.assertIn("…", out)

    def test_bili_info_without_title_is_empty(self) -> None:
        site = SiteVideo("a.mp4", "", "UP", 1, "哔哩哔哩")
        self.assertEqual("", transcript.format_bili_info(site))

    def test_douyin_info(self) -> None:
        site = SiteVideo(
            "a.mp4", "标题", "作者", 84.3, "抖音",
            desc="标题 #话题 @某人",
        )
        out = transcript.format_site_info(site, 400)
        self.assertIn("【抖音视频信息】", out)
        self.assertIn("标题：标题", out)
        self.assertIn("作者：作者", out)
        self.assertIn("时长：01:24", out)
        self.assertIn("文案：#话题 @某人", out)
        self.assertNotIn("文案：标题 #话题", out)
        self.assertNotIn("UP主", out)
        self.assertNotIn("分P", out)

    def test_normalize_cookie_text(self) -> None:
        raw = "a" * 222
        self.assertEqual("SESSDATA=" + raw, transcript.normalize_cookie_text(raw))
        full = "SESSDATA=x; bili_jct=y"
        self.assertEqual(full, transcript.normalize_cookie_text(full))
        self.assertEqual("", transcript.normalize_cookie_text(""))

    def test_cues_fit_duration(self) -> None:
        site = SiteVideo("a.mp4", "t", "u", 107, "哔哩哔哩")
        self.assertTrue(
            transcript.cues_fit_duration(site, [_cue(0, 105.7, "正常")])
        )
        # 串轨：107 秒的视频拿到了 1225 秒的字幕
        self.assertFalse(
            transcript.cues_fit_duration(site, [_cue(0, 1225.8, "串轨")])
        )
        no_duration = SiteVideo("a.mp4", "t", "u", 0, "哔哩哔哩")
        self.assertTrue(
            transcript.cues_fit_duration(no_duration, [_cue(0, 9999, "未知时长")])
        )


class AssignCuesTest(unittest.TestCase):
    """台词按时间窗贴到覆盖它的那一帧（卡 26 项 4）。"""

    def test_cue_goes_to_covering_frame(self) -> None:
        times = [0.0, 3.0, 6.0, 9.0]
        cues = [_cue(0.0, 2.0, "开场白"), _cue(4.5, 5.5, "第二段"), _cue(9.5, 10, "最后")]
        out = transcript.assign_cues_to_frames(cues, times)
        self.assertEqual(["开场白", "第二段", None, "最后"], out)

    def test_frame_before_first_cue_has_none(self) -> None:
        out = transcript.assign_cues_to_frames([_cue(5, 6, "晚到")], [0.0, 3.0, 6.0])
        self.assertEqual([None, "晚到", None], out)

    def test_same_frame_cues_are_joined(self) -> None:
        cues = [_cue(0.1, 0.5, "你"), _cue(0.6, 1.0, "好")]
        out = transcript.assign_cues_to_frames(cues, [0.0, 5.0])
        self.assertEqual("你好", out[0])

    def test_per_frame_caption_is_capped(self) -> None:
        cues = [_cue(0.0, 1.0, "字" * 60)]
        out = transcript.assign_cues_to_frames(cues, [0.0], per_frame_chars=40)
        self.assertEqual(40, len(out[0]))
        self.assertTrue(out[0].endswith("…"))

    def test_total_budget_drops_later_frames(self) -> None:
        cues = [_cue(0.0, 1.0, "甲" * 40), _cue(5.0, 6.0, "乙" * 40)]
        out = transcript.assign_cues_to_frames(
            cues, [0.0, 5.0], max_chars=50, per_frame_chars=40
        )
        self.assertEqual("甲" * 40, out[0])
        self.assertEqual(10, len(out[1]))  # 预算只剩 10 字：9 字 + …
        self.assertTrue(out[1].endswith("…"))

    def test_empty_inputs(self) -> None:
        self.assertEqual([], transcript.assign_cues_to_frames([_cue(0, 1, "x")], []))
        self.assertEqual([None], transcript.assign_cues_to_frames([], [0.0]))


class CacheTest(unittest.TestCase):
    def test_roundtrip_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript.save_cache(root, "k", {"text": "hello"})
            loaded = transcript.load_cache(root, "k")
            self.assertEqual("hello", loaded["text"])
            self.assertEqual(transcript.CACHE_VERSION, loaded["version"])

            old = time.time() - (transcript.CACHE_DAYS + 1) * 86400
            os.utime(root / "k.json", (old, old))
            self.assertIsNone(transcript.load_cache(root, "k"))

    def test_cleanup_removes_old_and_keeps_new(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript.save_cache(root, "new", {"text": "n"})
            transcript.save_cache(root, "old", {"text": "o"})
            old = time.time() - (transcript.CACHE_DAYS + 1) * 86400
            os.utime(root / "old.json", (old, old))
            self.assertEqual(1, transcript.cleanup_cache(root))
            self.assertIsNotNone(transcript.load_cache(root, "new"))
            self.assertFalse((root / "old.json").exists())

    def test_cache_base_key_bili_and_file(self) -> None:
        site = SiteVideo("a.mp4", "t", "u", 1, "哔哩哔哩", 2, bvid="BV1xx")
        self.assertEqual(
            "bili-BV1xx-p2", transcript.cache_base_key(site, "a.mp4")
        )
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as fh:
            path = fh.name
        try:
            key1 = transcript.cache_base_key(None, path)
            self.assertTrue(key1.startswith("file-"))
            os.utime(path, (time.time() + 5, time.time() + 5))
            self.assertNotEqual(key1, transcript.cache_base_key(None, path))
        finally:
            os.unlink(path)


class TrackTest(unittest.TestCase):
    def test_track_rank_prefers_chinese(self) -> None:
        tracks = [
            {"lan": "ai-en"},
            {"lan": "ai-zh"},
            {"lan": "zh-CN"},
            {"lan": "zh-Hans"},
        ]
        best = min(tracks, key=transcript._track_rank)
        self.assertEqual("zh-Hans", best["lan"])

    def test_track_url(self) -> None:
        self.assertEqual(
            "https://aisubtitle.hdslb.com/a.json",
            transcript._track_url({"subtitle_url": "//aisubtitle.hdslb.com/a.json"}),
        )
        self.assertEqual(
            "https://x/a.json",
            transcript._track_url({"subtitle_url": "http://x/a.json"}),
        )


class _FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class SubtitleTest(unittest.TestCase):
    def test_no_sessdata_returns_none_without_network(self) -> None:
        site = SiteVideo("a.mp4", "t", "u", 1, "哔哩哔哩", 1, bvid="BV1", cid=2)
        with mock.patch.object(
            transcript.http, "client", side_effect=AssertionError("不该联网")
        ):
            self.assertIsNone(
                asyncio.run(transcript.fetch_bili_subtitle(site, ""))
            )

    def test_picks_chinese_track_and_parses_body(self) -> None:
        site = SiteVideo(
            "a.mp4", "t", "u", 1, "哔哩哔哩", 1,
            bvid="BV1", aid="123", cid=2,
        )
        player = {
            "code": 0,
            "data": {
                "subtitle": {
                    "subtitles": [
                        {
                            "lan": "ai-en",
                            "ai_type": 1,
                            "subtitle_url": "//aisubtitle/en.json",
                        },
                        {
                            "lan": "zh-CN",
                            "ai_type": 0,
                            "subtitle_url": "//aisubtitle/zh.json",
                        },
                    ]
                }
            },
        }
        body = {
            "body": [
                {"from": 0.0, "to": 1.0, "content": "你好"},
                {"from": 1.0, "to": 2.0, "content": "世界"},
            ]
        }
        calls = []

        async def fake_get_json(cli, url, **kwargs):
            calls.append((url, kwargs.get("params") or {}))
            if "player" in url:
                return player
            return body

        async def noop(_cli):
            return None

        with mock.patch.object(transcript.http, "client", return_value=_FakeClient()), \
                mock.patch.object(transcript.bili, "_ensure_buvid", new=noop), \
                mock.patch.object(transcript.http, "get_json", new=fake_get_json):
            result = asyncio.run(
                transcript.fetch_bili_subtitle(site, "SESSDATA=abc; bili_jct=x")
            )
        self.assertIsNotNone(result)
        self.assertEqual("zh-CN", result.lang)
        self.assertEqual("你好\n世界", result.text)
        self.assertEqual(2, len(result.cues))
        player_params = [p for u, p in calls if "player" in u][0]
        self.assertEqual("123", player_params.get("aid"))
        self.assertEqual("BV1", player_params.get("bvid"))
        self.assertIn("zh.json", calls[-1][0])

    def test_no_tracks_retries_then_returns_none(self) -> None:
        site = SiteVideo("a.mp4", "t", "u", 1, "哔哩哔哩", 1, bvid="BV1", cid=2)
        calls = []

        async def fake_get_json(cli, url, **kwargs):
            calls.append(url)
            return {"code": 0, "data": {"subtitle": {"subtitles": []}}}

        async def noop(_cli):
            return None

        async def no_sleep(_seconds):
            return None

        with mock.patch.object(transcript.http, "client", return_value=_FakeClient()), \
                mock.patch.object(transcript.bili, "_ensure_buvid", new=noop), \
                mock.patch.object(transcript.asyncio, "sleep", new=no_sleep), \
                mock.patch.object(transcript.http, "get_json", new=fake_get_json):
            self.assertIsNone(
                asyncio.run(
                    transcript.fetch_bili_subtitle(site, "SESSDATA=abc")
                )
            )
        self.assertEqual(3, len(calls))

    def test_retries_when_first_player_response_has_no_tracks(self) -> None:
        site = SiteVideo(
            "a.mp4", "t", "u", 1, "哔哩哔哩", 1,
            bvid="BV1", aid="123", cid=2,
        )
        player_empty = {"code": 0, "data": {"subtitle": {"subtitles": []}}}
        player_ok = {
            "code": 0,
            "data": {
                "subtitle": {
                    "subtitles": [
                        {
                            "lan": "ai-zh",
                            "ai_type": 0,
                            "subtitle_url": "//aisubtitle/zh.json",
                        }
                    ]
                }
            },
        }
        calls = []

        async def fake_get_json(cli, url, **kwargs):
            if "player" not in url:
                return {"body": [{"from": 0.0, "to": 1.0, "content": "重试成功"}]}
            calls.append(url)
            return player_empty if len(calls) == 1 else player_ok

        async def noop(_cli):
            return None

        async def no_sleep(_seconds):
            return None

        with mock.patch.object(transcript.http, "client", return_value=_FakeClient()), \
                mock.patch.object(transcript.bili, "_ensure_buvid", new=noop), \
                mock.patch.object(transcript.asyncio, "sleep", new=no_sleep), \
                mock.patch.object(transcript.http, "get_json", new=fake_get_json):
            result = asyncio.run(
                transcript.fetch_bili_subtitle(site, "SESSDATA=abc")
            )
        self.assertIsNotNone(result)
        self.assertEqual("重试成功", result.text)
        self.assertEqual(2, len(calls))

    def test_discards_subtitle_whose_timeline_exceeds_duration(self) -> None:
        site = SiteVideo("a.mp4", "t", "u", 107, "哔哩哔哩")
        wrong = transcript.SubtitleResult(
            text="手机评测", lang="ai-zh", cues=[_cue(0, 1225.8, "手机评测")], ai=True
        )
        good = transcript.SubtitleResult(
            text="正确字幕", lang="ai-zh", cues=[_cue(0, 105.7, "正确字幕")], ai=True
        )
        once = mock.AsyncMock(side_effect=[wrong, good])
        sleep = mock.AsyncMock()
        with mock.patch.object(transcript, "_fetch_bili_subtitle_once", new=once), \
                mock.patch.object(transcript.asyncio, "sleep", new=sleep):
            result = asyncio.run(
                transcript.fetch_bili_subtitle(site, "SESSDATA=abc")
            )
        self.assertIs(result, good)
        self.assertEqual(2, once.await_count)
        self.assertEqual(1, sleep.await_count)


if __name__ == "__main__":
    unittest.main()
