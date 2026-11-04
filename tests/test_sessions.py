# -*- coding: utf-8 -*-
"""会话开关的落盘读写单测（纯标准库，不联网、不启动 AstrBot）。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import sessions  # noqa: E402


class SessionsFileTest(unittest.TestCase):
    def test_missing_file_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual({}, sessions.load(Path(tmp) / "nope.json"))

    def test_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sessions.json"
            links = {"aiocqhttp:GroupMessage:1": False}
            self.assertTrue(sessions.save(path, links))
            self.assertEqual(links, sessions.load(path))
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(links, data["link_parse"])

    def test_corrupt_file_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sessions.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual({}, sessions.load(path))

    def test_wrong_shape_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sessions.json"
            for payload in (
                "[]",
                '{"link_parse": []}',
                '{"other": {"a": false}}',
            ):
                with self.subTest(payload=payload):
                    path.write_text(payload, encoding="utf-8")
                    self.assertEqual({}, sessions.load(path))

    def test_coerces_values_and_drops_blank_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sessions.json"
            path.write_text(
                json.dumps(
                    {"link_parse": {"  group:1  ": 0, "": True, "group:2": 1}}
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                {"group:1": False, "group:2": True},
                sessions.load(path),
            )

    def test_save_failure_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            # 父目录是个文件 -> mkdir 失败，save 应返回 False 而不是抛异常。
            self.assertFalse(sessions.save(blocker / "sub" / "sessions.json", {}))


if __name__ == "__main__":
    unittest.main()
