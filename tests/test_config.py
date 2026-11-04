"""配置表校验：有限取值必须全部是下拉菜单（string + options）。"""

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


class ConfSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))

    def test_expected_keys(self) -> None:
        expected = {
            "enable_gif",
            "enable_video",
            "enable_link_parse",
            "send_link_video",
            "link_timeout",
            "link_quality",
            "link_max_mb",
            "link_max_minutes",
            "bili_cookies",
            "douyin_cookies",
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
            "gif_max_frames",
            "gif_cells_per_grid",
            "gif_grid_columns",
            "raise_image_compress_limit",
            "show_labels",
            "ffmpeg_path",
        }
        self.assertEqual(expected, set(self.schema))

    def test_finite_values_are_dropdowns_or_sliders(self) -> None:
        free_text = {"ffmpeg_path", "bili_cookies", "douyin_cookies"}
        special = {"video_provider_id"}
        for key, spec in self.schema.items():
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
            "gif_max_frames": (2, 48, 1, 12),
            "gif_cells_per_grid": (0, 24, 1, 9),
        }
        for key, (lo, hi, step, default) in expected.items():
            with self.subTest(key=key):
                spec = self.schema[key]
                self.assertEqual("int", spec["type"])
                self.assertEqual(
                    {"min": lo, "max": hi, "step": step}, spec["slider"]
                )
                self.assertEqual(default, spec["default"])

    def test_send_link_video_default_on(self) -> None:
        spec = self.schema["send_link_video"]
        self.assertEqual("bool", spec["type"])
        self.assertIs(True, spec["default"])

    def test_tier_and_mode(self) -> None:
        self.assertEqual(["low", "medium", "high"], self.schema["quality_tier"]["options"])
        self.assertEqual("low", self.schema["quality_tier"]["default"])
        self.assertEqual(["auto", "uniform", "scene"], self.schema["select_mode"]["options"])
        self.assertEqual("auto", self.schema["select_mode"]["default"])

    def test_video_provider_is_dynamic_selector(self) -> None:
        spec = self.schema["video_provider_id"]
        self.assertEqual("视频理解模型", spec["description"])
        self.assertEqual("string", spec["type"])
        self.assertEqual("select_provider", spec["_special"])
        self.assertEqual("", spec["default"])
        self.assertNotIn("options", spec)

    def test_defaults_resolve_to_low_tier(self) -> None:
        conf = {k: v.get("default") for k, v in self.schema.items()}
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
