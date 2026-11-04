# -*- coding: utf-8 -*-
"""分组配置的扁平化视图。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config_view import flatten_config  # noqa: E402


class FlattenConfigTest(unittest.TestCase):
    def test_flat_passthrough(self) -> None:
        conf = {"enable_video": True, "link_timeout": 90}
        self.assertEqual(conf, flatten_config(conf))

    def test_nested_groups(self) -> None:
        conf = {
            "basic": {"enable_video": True, "send_link_video": False},
            "links": {"link_timeout": 120, "link_quality": "720p"},
        }
        self.assertEqual(
            {
                "enable_video": True,
                "send_link_video": False,
                "link_timeout": 120,
                "link_quality": "720p",
            },
            flatten_config(conf),
        )

    def test_nested_overrides_flat(self) -> None:
        conf = {"link_timeout": 30, "links": {"link_timeout": 120}}
        self.assertEqual(120, flatten_config(conf)["link_timeout"])

    def test_deep_nesting(self) -> None:
        conf = {"a": {"b": {"c": 3}}, "d": 4}
        self.assertEqual({"c": 3, "d": 4}, flatten_config(conf))

    def test_not_a_dict(self) -> None:
        self.assertEqual({}, flatten_config(None))
        self.assertEqual({}, flatten_config([1, 2]))
        self.assertEqual({}, flatten_config("x"))


if __name__ == "__main__":
    unittest.main()
