"""视频理解模型调用层：提示词、临时图、清理与异常。"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests._stub import install  # noqa: E402

install()

from core import vision  # noqa: E402


def _png(color=(255, 0, 0)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, "PNG")
    return buf.getvalue()


class FakeProvider:
    def __init__(self, text: str = "画面里有一只猫。", error: Exception | None = None):
        self.text = text
        self.error = error
        self.calls = 0
        self.prompt = ""
        self.image_urls: list[str] = []
        self.paths_existed: list[bool] = []
        self.system_prompt = ""

    async def text_chat(self, *, prompt, image_urls=None, contexts=None, system_prompt=None):
        self.calls += 1
        self.prompt = prompt
        self.image_urls = list(image_urls or [])
        self.paths_existed = [os.path.isfile(p) for p in self.image_urls]
        self.system_prompt = system_prompt or ""
        if self.error:
            raise self.error
        return SimpleNamespace(completion_text=self.text)


class VisionTest(unittest.TestCase):
    def test_build_prompt_includes_note_and_question(self) -> None:
        prompt = vision.build_prompt("时长 6 秒，2 帧", "这个视频讲了什么？")
        self.assertIn("时长 6 秒，2 帧", prompt)
        self.assertIn("这个视频讲了什么？", prompt)
        self.assertIn("按时间顺序", prompt)

    def test_analyze_video_returns_text_and_cleans_temp(self) -> None:
        provider = FakeProvider()
        out = asyncio.run(
            vision.analyze_video(
                provider,
                [_png((255, 0, 0)), _png((0, 255, 0))],
                note="6 秒硬切",
                question="画面里有什么？",
            )
        )
        self.assertEqual("画面里有一只猫。", out)
        self.assertEqual(1, provider.calls)
        self.assertIn("6 秒硬切", provider.prompt)
        self.assertIn("画面里有什么？", provider.prompt)
        self.assertEqual(2, len(provider.image_urls))
        self.assertEqual([True, True], provider.paths_existed)
        self.assertIn("只根据画面里能确认的内容", provider.system_prompt)
        self.assertFalse(any(os.path.exists(p) for p in provider.image_urls))

    def test_empty_pngs_returns_none(self) -> None:
        provider = FakeProvider()
        out = asyncio.run(vision.analyze_video(provider, []))
        self.assertIsNone(out)
        self.assertEqual(0, provider.calls)

    def test_empty_completion_returns_none(self) -> None:
        provider = FakeProvider(text="   ")
        out = asyncio.run(vision.analyze_video(provider, [_png()]))
        self.assertIsNone(out)

    def test_provider_error_cleans_temp(self) -> None:
        provider = FakeProvider(error=RuntimeError("模型不支持图片"))
        with self.assertRaises(RuntimeError):
            asyncio.run(vision.analyze_video(provider, [_png()]))
        self.assertEqual(1, len(provider.image_urls))
        self.assertFalse(os.path.exists(provider.image_urls[0]))


if __name__ == "__main__":
    unittest.main()
