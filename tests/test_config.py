"""配置表校验：分组结构 + 有限取值必须是下拉菜单 / 滑条。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests._stub import install  # noqa: E402

install()

from core import selector  # noqa: E402

GROUPS = {"basic", "links", "text", "video", "layout", "advanced"}


def flatten(schema: dict) -> dict:
    """把分组 schema 摊平成 {键: 配置项}。"""
    out: dict = {}
    for key, spec in schema.items():
        if spec.get("type") == "object":
            out.update(flatten(spec.get("items") or {}))
        else:
            out[key] = spec
    return out


class ConfSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        cls.items = flatten(cls.schema)

    def test_groups(self) -> None:
        self.assertEqual(GROUPS, set(self.schema))
        for gid, spec in self.schema.items():
            with self.subTest(group=gid):
                self.assertEqual("object", spec.get("type"))
                self.assertTrue(spec.get("description"), "%s 缺分组标题" % gid)
                self.assertTrue(spec.get("hint"), "%s 缺分组说明" % gid)
                self.assertIsInstance(spec.get("items"), dict)
                self.assertTrue(spec["items"])

    def test_expected_keys(self) -> None:
        expected = {
            "enable_video",
            "enable_link_parse",
            "send_link_video",
            "link_timeout",
            "link_quality",
            "link_max_mb",
            "link_max_minutes",
            "bili_cookies",
            "douyin_cookies",
            "bili_text_mode",
            "asr_mode",
            "asr_provider",
            "asr_local_url",
            "asr_local_model",
            "asr_local_key",
            "asr_max_minutes",
            "transcript_max_chars",
            "desc_max_chars",
            "auto_inject",
            "quality_tier",
            "select_mode",
            "video_provider_id",
            "decode_fps",
            "cut_abs",
            "cut_min_gap_ms",
            "integral_seconds",
            "video_max_frames",
            "max_images",
            "video_cells_per_grid",
            "video_grid_columns",
            "image_max_edge",
            "video_max_duration_sec",
            "video_timeout_sec",
            "video_sec_per_frame",
            "raise_image_compress_limit",
            "show_labels",
            "ffmpeg_path",
        }
        self.assertEqual(expected, set(self.items))

    def test_finite_values_are_dropdowns_or_sliders(self) -> None:
        free_text = {
            "ffmpeg_path",
            "bili_cookies",
            "douyin_cookies",
            "asr_local_url",
            "asr_local_model",
            "asr_local_key",
        }
        special = {"video_provider_id"}
        for key, spec in self.items.items():
            with self.subTest(key=key):
                if spec.get("type") == "int":
                    # 数值项必须是带 min/max/step 的滑条，且默认值落在区间内。
                    slider = spec.get("slider")
                    self.assertIsInstance(slider, dict, "%s 的 int 配置必须有 slider" % key)
                    lo, hi, step = (
                        slider.get("min"),
                        slider.get("max"),
                        slider.get("step"),
                    )
                    self.assertIsInstance(lo, int)
                    self.assertIsInstance(hi, int)
                    self.assertIsInstance(step, int)
                    self.assertLess(lo, hi)
                    self.assertGreater(step, 0)
                    self.assertLessEqual(step, hi - lo)
                    default = spec.get("default")
                    self.assertIsInstance(default, int, "%s 的默认值必须是整数" % key)
                    self.assertGreaterEqual(default, lo)
                    self.assertLessEqual(default, hi)
                    continue
                self.assertNotIn(
                    spec.get("type"), ("float", "list", "dict"), "%s 类型不对" % key
                )
                if key in special:
                    self.assertEqual("string", spec.get("type"))
                    self.assertEqual("select_provider", spec.get("_special"))
                    self.assertEqual("", spec.get("default"))
                    self.assertNotIn("options", spec)
                    continue
                if key in free_text:
                    self.assertIn(spec.get("type"), ("string", "text"))
                    self.assertNotIn("options", spec)
                    continue
                if spec.get("type") == "bool":
                    self.assertIsInstance(spec.get("default"), bool)
                    continue
                self.assertEqual("string", spec.get("type"), "%s 应为 string 下拉" % key)
                opts = spec.get("options")
                self.assertIsInstance(opts, list)
                self.assertTrue(opts, "%s options 不能为空" % key)
                for opt in opts:
                    self.assertIsInstance(opt, str, "%s 的 options 必须全是字符串" % key)
                self.assertIn(spec.get("default"), opts, "%s 默认值必须在 options 内" % key)

    def test_numeric_sliders(self) -> None:
        expected = {
            "link_timeout": (10, 600, 10, 90),
            "link_max_mb": (10, 500, 10, 80),
            "video_sec_per_frame": (1, 30, 1, 4),
        }
        for key, (lo, hi, step, default) in expected.items():
            with self.subTest(key=key):
                spec = self.items[key]
                self.assertEqual("int", spec["type"])
                self.assertEqual(
                    {"min": lo, "max": hi, "step": step}, spec["slider"]
                )
                self.assertEqual(default, spec["default"])

    def test_send_link_video_default_on(self) -> None:
        spec = self.items["send_link_video"]
        self.assertEqual("bool", spec["type"])
        self.assertIs(True, spec["default"])

    def test_tier_and_mode(self) -> None:
        self.assertEqual(["low", "medium", "high"], self.items["quality_tier"]["options"])
        self.assertEqual("low", self.items["quality_tier"]["default"])
        self.assertEqual(["auto", "uniform", "scene"], self.items["select_mode"]["options"])
        self.assertEqual("auto", self.items["select_mode"]["default"])

    def test_text_group_defaults(self) -> None:
        expected = {
            "bili_text_mode": (
                ["off", "meta", "meta_subtitle"],
                "meta_subtitle",
            ),
            "asr_mode": (["off", "missing_only", "always"], "missing_only"),
            "asr_provider": (
                ["fastest", "cheapest", "astrbot", "local", "bcut"],
                "fastest",
            ),
            "asr_max_minutes": (["3", "5", "10", "20", "30"], "10"),
            "transcript_max_chars": (
                ["1000", "2000", "4000", "8000"],
                "2000",
            ),
            "desc_max_chars": (["200", "400", "800"], "400"),
        }
        for key, (options, default) in expected.items():
            with self.subTest(key=key):
                spec = self.items[key]
                self.assertEqual("string", spec["type"])
                self.assertEqual(options, spec["options"])
                self.assertEqual(default, spec["default"])
                self.assertEqual(len(options), len(spec.get("labels") or []))

    def test_video_provider_is_dynamic_selector(self) -> None:
        spec = self.items["video_provider_id"]
        self.assertEqual("视频理解模型", spec["description"])
        self.assertEqual("string", spec["type"])
        self.assertEqual("select_provider", spec["_special"])
        self.assertEqual("", spec["default"])
        self.assertNotIn("options", spec)

    def test_no_parser_mention(self) -> None:
        """主人要求：配置里不要再提别的解析插件。"""
        text = (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        banned = "万能" + "解析器"
        self.assertNotIn(banned, text)
        self.assertNotIn("astrbot_plugin_parser", text)

    def test_defaults_resolve_to_low_tier(self) -> None:
        conf = {k: v.get("default") for k, v in self.items.items()}
        eff = selector.resolve_options(conf)
        self.assertEqual("low", eff["tier"])
        self.assertEqual("auto", eff["select_mode"])
        self.assertEqual(6, eff["decode_fps"])
        self.assertEqual(6, eff["max_frames"])
        self.assertEqual(3, eff["grid_columns"])
        self.assertEqual(6, eff["cells_per_grid"])
        self.assertEqual(1, eff["max_images"])
        self.assertEqual(1280, eff["max_edge"])
        self.assertEqual(300, eff["max_duration_sec"])
        self.assertEqual(90, eff["timeout_sec"])
        self.assertEqual(16.0, eff["cut_abs"])
        self.assertEqual(0.5, eff["cut_min_gap"])
        self.assertEqual(3.0, eff["integral_seconds"])


if __name__ == "__main__":
    unittest.main()
