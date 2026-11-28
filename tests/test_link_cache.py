# -*- coding: utf-8 -*-
"""链接解析缓存的回归测试：失败结果不能写进 _link_cache。

背景（线上踩过的坑）：_parse_links 原来无条件把结果写进 _link_cache，
一条链接只要解析失败一次（网络抖一下、风控拦一下），同一条消息在缓存期内
就再也不会重试，看起来像「插件瞎了」。现在只缓存有效结果。

这里用极薄的 astrbot 桩把 main.py 拉起来，不启动 AstrBot 服务。
"""

from __future__ import annotations

import logging
import os
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _module(name: str) -> types.ModuleType:
    """取（或按需造）一个模块，并挂到父模块上；已存在的桩只补缺的属性。"""
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
        parent, _, leaf = name.rpartition(".")
        if parent:
            setattr(_module(parent), leaf, mod)
    return mod


def _ensure(name: str, **attrs) -> types.ModuleType:
    mod = _module(name)
    for key, value in attrs.items():
        if not hasattr(mod, key):
            setattr(mod, key, value)
    return mod


def _install_astrbot_stub() -> None:
    """够 main.py 的 import 与装饰器求值就行，没有任何真实行为。"""
    api = _ensure("astrbot.api", logger=logging.getLogger("astrbot.test"))

    class Star:
        def __init__(self, context=None, config=None) -> None:
            self.context = context
            self.config = config

    class Context:  # noqa: D401 - 桩，不实现任何能力
        pass

    _ensure("astrbot.api.star", Star=Star, Context=Context)

    def _decorator(*args, **kwargs):
        def wrap(func):
            return func

        return wrap

    filter_mod = _ensure(
        "astrbot.api.event.filter",
        command=_decorator,
        command_group=_decorator,
        on_llm_request=_decorator,
        llm_tool=_decorator,
        event_message_type=_decorator,
        permission_type=_decorator,
        EventMessageType=SimpleNamespace(ALL="all"),
        PermissionType=SimpleNamespace(ADMIN="admin"),
    )

    class AstrMessageEvent:  # noqa: D401 - 桩
        pass

    class MessageChain(list):
        def __init__(self, chain=None) -> None:
            super().__init__(chain or [])

    _ensure(
        "astrbot.api.event",
        AstrMessageEvent=AstrMessageEvent,
        MessageChain=MessageChain,
        filter=filter_mod,
    )

    class Reply:
        def __init__(self, *args, **kwargs) -> None:
            self.message_str = kwargs.get("message_str", "")
            self.chain = kwargs.get("chain", [])

    class Video:
        def __init__(self, path: str = "") -> None:
            self.path = path

        @classmethod
        def fromFileSystem(cls, path):
            return cls(path)

    _ensure("astrbot.api.message_components", Reply=Reply, Video=Video)

    class ProviderRequest:
        pass

    _ensure("astrbot.api.provider", ProviderRequest=ProviderRequest)

    class ImageURLPart(dict):
        pass

    class TextPart(dict):
        pass

    _ensure(
        "astrbot.core.agent.message",
        ImageURLPart=ImageURLPart,
        TextPart=TextPart,
    )

    class AstrBotConfig(dict):
        pass

    _ensure("astrbot.core.config.astrbot_config", AstrBotConfig=AstrBotConfig)
    _ensure("astrbot.core", )
    _ensure("astrbot.core.utils")


_install_astrbot_stub()

sys.path.insert(0, str(PLUGIN_ROOT.parent))

from astrbot_plugin_video_understanding import main as plugin_main  # noqa: E402
from astrbot_plugin_video_understanding.core import links as links_mod  # noqa: E402

TEXT = "看这个 https://www.bilibili.com/video/BV1xx411c7mD"
OPTS = {
    "link_timeout": 90,
    "link_max_mb": 80,
    "link_max_minutes": 10,
    "link_quality": "480p",
    "bili_cookies": "",
    "douyin_cookies": "",
    "send_link_video": True,
    "asr_mode": "off",
    "ffmpeg_path": "",
}


class LinkCacheTest(unittest.IsolatedAsyncioTestCase):
    """失败不缓存、成功/部分成功缓存、无链接缓存空结果。"""

    def setUp(self) -> None:
        # 失败用例会走 logger.warning，测试输出里不需要这些噪音。
        for level in ("warning", "info"):
            patcher = mock.patch.object(plugin_main.logger, level)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = Path(os.environ.get("TEMP", ".")) / "vu_link_cache_test"
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.plugin = object.__new__(plugin_main.VideoUnderstandingPlugin)
        self.plugin._link_cache = {}
        self.plugin._link_tasks = {}
        self.plugin._link_sites = {}
        self.plugin._link_cache_dir = lambda: self.tmp
        self.sent: list = []

        async def _send(event, path):
            self.sent.append(path)

        self.plugin._send_parsed_video = _send
        self.plugin._message_texts = lambda event: [TEXT]
        self.event = SimpleNamespace(
            unified_msg_origin="aiocqhttp:GroupMessage:1",
            message_obj=SimpleNamespace(message_id="m1"),
        )
        self.key = "aiocqhttp:GroupMessage:1:m1"

    def _urls(self, urls):
        return mock.patch.object(links_mod, "extract_links", return_value=list(urls))

    def _fetch(self, results):
        """fetch_video 按顺序返回给定的 LinkVideo。"""
        return mock.patch.object(
            links_mod, "fetch_video", new=mock.AsyncMock(side_effect=list(results))
        )

    async def test_failure_is_not_cached_and_retries(self) -> None:
        urls = ["https://www.bilibili.com/video/BV1xx411c7mD"]
        fail = links_mod.LinkVideo(None, "下载失败：连接超时", False)
        # 两次解析各消费一条：失败不缓存，所以第二次会真的再调 fetch_video
        with self._urls(urls), self._fetch([fail, fail]) as fetch:
            paths, notes, descs = await self.plugin._parse_links(
                self.event, OPTS
            )
            self.assertEqual([], paths)
            self.assertEqual(1, len(notes))
            self.assertIn("连接超时", notes[0])
            self.assertEqual({}, descs)
            # 关键断言：全失败不写缓存
            self.assertNotIn(self.key, self.plugin._link_cache)
            self.assertEqual({}, self.plugin._link_cache)

            # 同一条消息再来一次必须真的重试（下载函数再被调用一次）
            again = await self.plugin._parse_links(self.event, OPTS)
            self.assertEqual([], again[0])
            self.assertEqual(2, fetch.await_count)
        self.assertEqual([], self.sent)

    async def test_success_is_cached_and_not_downloaded_twice(self) -> None:
        urls = ["https://www.bilibili.com/video/BV1xx411c7mD"]
        ok = links_mod.LinkVideo(str(self.tmp / "a.mp4"), "链接视频｜哔哩哔哩", True)
        with self._urls(urls), self._fetch([ok]) as fetch:
            paths, _, _ = await self.plugin._parse_links(self.event, OPTS)
            self.assertEqual([str(self.tmp / "a.mp4")], paths)
            self.assertIn(self.key, self.plugin._link_cache)
            self.assertEqual(1, len(self.sent))

            # 命中缓存：结果一致、不再下载、不再转发（不刷屏）
            cached = await self.plugin._collect_link_videos(self.event, OPTS)
            self.assertEqual(paths, cached[0])
            self.assertEqual(1, fetch.await_count)
            self.assertEqual(1, len(self.sent))

    async def test_partial_success_is_cached(self) -> None:
        urls = [
            "https://www.bilibili.com/video/BV1xx411c7mD",
            "https://v.douyin.com/abcdefg/",
        ]
        ok = links_mod.LinkVideo(str(self.tmp / "b.mp4"), "链接视频｜哔哩哔哩", True)
        bad = links_mod.LinkVideo(None, "抖音：解析失败", False)
        with self._urls(urls), self._fetch([ok, bad]):
            paths, notes, _ = await self.plugin._parse_links(self.event, OPTS)
            self.assertEqual([str(self.tmp / "b.mp4")], paths)
            self.assertEqual(1, len(notes))
            # 部分成功仍缓存：已经发到群里的视频不能被二次转发
            self.assertIn(self.key, self.plugin._link_cache)
        self.assertEqual(1, len(self.sent))

    async def test_no_links_caches_empty_result(self) -> None:
        with self._urls([]), self._fetch([]) as fetch:
            result = await self.plugin._parse_links(self.event, OPTS)
            self.assertEqual(([], [], {}), result)
            self.assertEqual(result, self.plugin._link_cache.get(self.key))
            self.assertEqual(0, fetch.await_count)

    async def test_cache_is_bounded(self) -> None:
        urls = ["https://www.bilibili.com/video/BV1xx411c7mD"]
        ok = links_mod.LinkVideo(str(self.tmp / "c.mp4"), "链接视频", True)
        self.plugin._link_cache = {"old%d" % i: ([], [], {}) for i in range(64)}
        self.plugin._link_sites = {"x.mp4": object()}
        with self._urls(urls), self._fetch([ok]):
            await self.plugin._parse_links(self.event, OPTS)
        # 满 64 条先清空再写，防止无限增长
        self.assertEqual([self.key], list(self.plugin._link_cache))
        self.assertEqual({}, self.plugin._link_sites)


if __name__ == "__main__":
    unittest.main()
