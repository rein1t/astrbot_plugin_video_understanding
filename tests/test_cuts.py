# -*- coding: utf-8 -*-
"""core/cuts.py 的纯逻辑单测：网格采样、HSV 转换、相邻帧打分。"""

from __future__ import annotations

import random
import unittest

from core import cuts


def _solid_grid(r: int, g: int, b: int) -> list[int]:
    return [r, g, b] * cuts.SCAN_CELLS


def _solid_hsv(h: int, s: int, v: int) -> bytes:
    return bytes([h, s, v]) * cuts.SCAN_CELLS


class GridTest(unittest.TestCase):
    def test_solid_color_grid_is_uniform(self):
        grid = cuts.grid_rgb_py(bytes([255, 0, 0]) * (16 * 9), 16, 9)
        self.assertEqual(len(grid), cuts.SCAN_BYTES)
        self.assertEqual(set(zip(grid[0::3], grid[1::3], grid[2::3])), {(255, 0, 0)})

    def test_tiny_frame_samples_are_clipped(self):
        grid = cuts.grid_rgb_py(bytes([12, 34, 56]), 1, 1)
        self.assertEqual(set(zip(grid[0::3], grid[1::3], grid[2::3])), {(12, 34, 56)})

    def test_short_buffer_raises(self):
        with self.assertRaises(ValueError):
            cuts.grid_rgb_py(b"\x00" * 10, 16, 9)

    def test_numpy_and_pure_python_grid_match(self):
        if cuts._np is None:
            self.skipTest("numpy 不可用")
        rng = random.Random(7)
        w, h = 160, 90
        rgb = bytes(rng.randrange(256) for _ in range(w * h * 3))
        self.assertEqual(cuts.grid_rgb_py(rgb, w, h), cuts.grid_rgb(rgb, w, h))


class HsvTest(unittest.TestCase):
    def test_primary_colors(self):
        self.assertEqual(cuts._rgb_to_hsv_py(_solid_grid(255, 0, 0))[0:3], bytes([0, 255, 255]))
        self.assertEqual(cuts._rgb_to_hsv_py(_solid_grid(0, 255, 0))[0:3], bytes([85, 255, 255]))
        self.assertEqual(cuts._rgb_to_hsv_py(_solid_grid(0, 0, 255))[0:3], bytes([170, 255, 255]))
        self.assertEqual(cuts._rgb_to_hsv_py(_solid_grid(255, 255, 255))[0:3], bytes([0, 0, 255]))
        self.assertEqual(cuts._rgb_to_hsv_py(_solid_grid(0, 0, 0))[0:3], bytes([0, 0, 0]))

    def test_half_up_rounding_matches_js_math_round(self):
        # H=12° 时 H 通道正好是 8.5；JS 的 Math.round 进位到 9，
        # Python 内置 round(8.5) 会取偶到 8，所以这里专门盯 half-up。
        hsv = cuts._rgb_to_hsv_py(_solid_grid(255, 51, 0))
        self.assertEqual(hsv[0], 9)

    def test_numpy_and_pure_python_hsv_match(self):
        if cuts._np is None:
            self.skipTest("numpy 不可用")
        rng = random.Random(11)
        rgb = [rng.randrange(256) for _ in range(cuts.SCAN_BYTES)]
        self.assertEqual(cuts._rgb_to_hsv_py(rgb), cuts._rgb_to_hsv_np(rgb))

    def test_frame_hsv_shape(self):
        hsv = cuts.frame_hsv(bytes([0, 255, 0]) * (64 * 36), 64, 36)
        self.assertEqual(len(hsv), cuts.HSV_GRID_BYTES)
        self.assertEqual(hsv[0:3], bytes([85, 255, 255]))


class ScoreTest(unittest.TestCase):
    def test_same_frame_is_zero(self):
        red = _solid_hsv(0, 255, 255)
        self.assertEqual(cuts.score_pair(red, red), 0.0)

    def test_red_to_green(self):
        red = _solid_hsv(0, 255, 255)
        green = _solid_hsv(85, 255, 255)
        self.assertAlmostEqual(cuts.score_pair(red, green), 85.0 / 3.0, places=4)
        self.assertAlmostEqual(cuts.score_pair_py(red, green), 85.0 / 3.0, places=4)

    def test_red_to_white(self):
        red = _solid_hsv(0, 255, 255)
        white = _solid_hsv(0, 0, 255)
        self.assertAlmostEqual(cuts.score_pair(red, white), 85.0, places=4)

    def test_hue_wraparound_uses_short_arc(self):
        a = _solid_hsv(250, 255, 255)
        b = _solid_hsv(5, 255, 255)
        self.assertAlmostEqual(cuts.score_pair(a, b), 10.0 / 3.0, places=4)

    def test_low_saturation_downweights_hue(self):
        a = _solid_hsv(0, 0, 255)
        b = _solid_hsv(85, 0, 255)
        self.assertEqual(cuts.score_pair(a, b), 0.0)

    def test_numpy_and_pure_python_score_match(self):
        if cuts._np is None:
            self.skipTest("numpy 不可用")
        rng = random.Random(13)
        a = bytes(rng.randrange(256) for _ in range(cuts.HSV_GRID_BYTES))
        b = bytes(rng.randrange(256) for _ in range(cuts.HSV_GRID_BYTES))
        self.assertAlmostEqual(cuts.score_pair(a, b), cuts.score_pair_py(a, b), places=4)

    def test_iter_pair_scores_first_is_none(self):
        red = _solid_hsv(0, 255, 255)
        green = _solid_hsv(85, 255, 255)
        scores = cuts.iter_pair_scores([red, green, green])
        self.assertIsNone(scores[0])
        self.assertAlmostEqual(scores[1], 85.0 / 3.0, places=4)
        self.assertEqual(scores[2], 0.0)


def _noise_grid(seed: int = 5) -> list[list[int]]:
    """三色随机网格：任意两色差都 >tau，避免邻域匹配靠碰巧。"""
    rng = random.Random(seed)
    return [[rng.choice((0, 85, 170)) for _ in range(cuts.SCAN_W)] for _ in range(cuts.SCAN_H)]


def _shift_hsv(cols: list[list[int]], shift: int) -> bytes:
    buf = bytearray()
    for y in range(cuts.SCAN_H):
        for x in range(cuts.SCAN_W):
            buf += bytes([cols[y][(x + shift) % cuts.SCAN_W], 255, 255])
    return bytes(buf)


class McStatsTest(unittest.TestCase):
    def test_same_frame_has_no_change(self):
        a = _solid_hsv(0, 255, 255)
        self.assertEqual(cuts.mc_stats(a, a)["changed"], 0)
        self.assertEqual(cuts.mc_stats(a, a)["score"], 0.0)

    def test_color_swap_changes_every_cell(self):
        red = _solid_hsv(0, 255, 255)
        green = _solid_hsv(85, 255, 255)
        result = cuts.mc_stats(red, green)
        self.assertEqual(result["changed"], cuts.SCAN_CELLS)
        self.assertAlmostEqual(result["score"], 255.0, places=4)
        self.assertAlmostEqual(result["span_y"], 1.0, places=4)

    def test_small_pan_is_absorbed_by_neighbourhood(self):
        cols = _noise_grid()
        prev = _shift_hsv(cols, 0)
        cur = _shift_hsv(cols, 2)
        # 同位置差很大（旧逻辑会当成尖峰）……
        self.assertGreater(cuts.score_pair(prev, cur), 10.0)
        # ……但邻域里都能找到对应，mc 很低，不该算换镜头
        self.assertLess(cuts.mc_stats(prev, cur, radius=cuts.GATE_RADIUS)["score"], 30.0)

    def test_large_pan_exceeds_radius(self):
        # 大位移不是靠「找不到对应」判别（随机纹理在邻域里仍能碰上同色），
        # 靠的是 compare 之后仍变化的面足够大；这里只验证整屏换色一定超阈值。
        red = _solid_hsv(0, 255, 255)
        green = _solid_hsv(85, 255, 255)
        self.assertGreaterEqual(cuts.mc_stats(red, green)["score"], 60.0)

    def test_numpy_and_pure_python_match(self):
        if cuts._np is None:
            self.skipTest("numpy 不可用")
        rng = random.Random(17)
        prev = bytes(rng.randrange(256) for _ in range(cuts.HSV_GRID_BYTES))
        cur = bytes(rng.randrange(256) for _ in range(cuts.HSV_GRID_BYTES))
        a = cuts.mc_stats_np(prev, cur, radius=2)
        b = cuts.mc_stats_py(prev, cur, radius=2)
        self.assertEqual(a["changed"], b["changed"])
        self.assertEqual(a["box"], b["box"])


class BgStatsTest(unittest.TestCase):
    def test_static_history_gives_full_background(self):
        red = _solid_hsv(0, 255, 255)
        result = cuts.bg_stats([red] * 8, red)
        self.assertEqual(result["stable"], cuts.SCAN_CELLS)
        self.assertEqual(result["changed"], 0)
        self.assertEqual(result["score"], 0.0)

    def test_whole_frame_change_hits_every_stable_cell(self):
        red = _solid_hsv(0, 255, 255)
        green = _solid_hsv(85, 255, 255)
        result = cuts.bg_stats([red] * 8, green)
        self.assertEqual(result["stable"], cuts.SCAN_CELLS)
        self.assertEqual(result["changed"], cuts.SCAN_CELLS)
        self.assertAlmostEqual(result["score"], 255.0, places=4)

    def test_moving_cells_are_excluded(self):
        red = _solid_hsv(0, 255, 255)
        result = cuts.bg_stats([red] * 8, _solid_hsv(85, 255, 255))
        self.assertIsNotNone(result["model"])

    def test_empty_history_has_no_model(self):
        result = cuts.bg_stats([], _solid_hsv(0, 255, 255))
        self.assertIsNone(result["model"])
        self.assertIsNone(result["score"])


class BgKeepTest(unittest.TestCase):
    def test_foreground_returns_to_model(self):
        red = _solid_hsv(0, 255, 255)
        green = _solid_hsv(85, 255, 255)
        result = cuts.bg_keep(red, green, red)
        self.assertEqual(result["changed"], cuts.SCAN_CELLS)
        self.assertEqual(result["kept"], 0)
        self.assertEqual(result["score"], 0.0)

    def test_new_scene_stays_different(self):
        red = _solid_hsv(0, 255, 255)
        green = _solid_hsv(85, 255, 255)
        result = cuts.bg_keep(red, green, green)
        self.assertEqual(result["kept"], cuts.SCAN_CELLS)
        self.assertAlmostEqual(result["score"], 255.0, places=4)

    def test_no_change_reports_none(self):
        red = _solid_hsv(0, 255, 255)
        self.assertIsNone(cuts.bg_keep(red, red, red)["score"])


class GuardHeightTest(unittest.TestCase):
    def test_letterbox_is_cropped(self):
        rows = []
        for y in range(cuts.SCAN_H):
            dark = y < 4 or y >= cuts.SCAN_H - 4
            rows.append(bytes([0, 0, 0] if dark else [0, 0, 255]) * cuts.SCAN_W)
        ratio = cuts.guard_height_ratio(b"".join(rows))
        self.assertAlmostEqual(ratio, (cuts.SCAN_H - 8) / cuts.SCAN_H, places=4)

    def test_full_frame_is_one(self):
        self.assertEqual(cuts.guard_height_ratio(_solid_hsv(0, 200, 200)), 1.0)


if __name__ == "__main__":
    unittest.main()
