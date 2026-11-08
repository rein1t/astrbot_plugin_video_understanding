# -*- coding: utf-8 -*-
"""core/selector.py 的纯逻辑单测：档位解析、切点/积分/静止/去重、预算裁剪。"""

from __future__ import annotations

import unittest

from core import selector


def _hsv(h: int, s: int, v: int) -> bytes:
    return bytes([h, s, v]) * (selector.HSV_GRID_BYTES // 3)


RED = _hsv(0, 255, 255)
GREEN = _hsv(85, 255, 255)
BLUE = _hsv(170, 255, 255)
WHITE = _hsv(0, 0, 255)
YELLOW = _hsv(42, 255, 255)
MAGENTA = _hsv(212, 255, 255)
CYAN = _hsv(128, 255, 255)


def _picker(**kw):
    args = dict(fps=4, cut_abs=16, cut_min_gap=0.5, max_frames=10)
    args.update(kw)
    return selector.ScenePicker(**args)


class ResolveOptionsTest(unittest.TestCase):
    def test_low_defaults(self):
        o = selector.resolve_options({})
        self.assertEqual(o["tier"], "low")
        self.assertEqual(o["select_mode"], "auto")
        self.assertEqual(o["decode_fps"], 6)
        self.assertEqual(o["max_frames"], 6)
        self.assertEqual(o["grid_columns"], 3)
        self.assertEqual(o["cells_per_grid"], 6)
        self.assertEqual(o["max_edge"], 1280)
        self.assertEqual(o["max_images"], 1)
        self.assertEqual(o["max_duration_sec"], 300)
        self.assertEqual(o["timeout_sec"], 90)
        self.assertEqual(o["cut_abs"], 16.0)
        self.assertEqual(o["cut_min_gap"], 0.5)
        self.assertEqual(o["integral_seconds"], 3.0)

    def test_medium_and_high_defaults(self):
        m = selector.resolve_options({"quality_tier": "medium"})
        self.assertEqual((m["decode_fps"], m["max_frames"], m["max_edge"]), (8, 12, 1600))
        h = selector.resolve_options({"quality_tier": "high"})
        self.assertEqual((h["decode_fps"], h["max_frames"], h["max_edge"], h["max_images"]), (12, 24, 1920, 2))
        self.assertEqual(h["cut_abs"], 12.0)
        self.assertEqual(h["cut_min_gap"], 0.4)

    def test_overrides(self):
        o = selector.resolve_options(
            {
                "quality_tier": "high",
                "select_mode": "scene",
                "decode_fps": 6,
                "cut_abs": 20,
                "cut_min_gap_ms": 300,
                "integral_seconds": 5,
                "video_max_frames": 10,
                "max_images": 3,
                "video_cells_per_grid": 9,
                "video_grid_columns": 2,
                "image_max_edge": 1600,
                "video_max_duration_sec": 60,
                "video_timeout_sec": 30,
                "video_sec_per_frame": 2,
            }
        )
        self.assertEqual(o["tier"], "high")
        self.assertEqual(o["select_mode"], "scene")
        self.assertEqual(o["decode_fps"], 6)
        self.assertEqual(o["cut_abs"], 20.0)
        self.assertEqual(o["cut_min_gap"], 0.3)
        self.assertEqual(o["integral_seconds"], 5.0)
        self.assertEqual(o["max_frames"], 10)
        self.assertEqual(o["max_images"], 3)
        self.assertEqual(o["cells_per_grid"], 9)
        self.assertEqual(o["grid_columns"], 2)
        self.assertEqual(o["max_edge"], 1600)
        self.assertEqual(o["max_duration_sec"], 60)
        self.assertEqual(o["timeout_sec"], 30)
        self.assertEqual(o["sec_per_frame"], 2.0)

    def test_frame_budget_is_capped_by_grid_capacity(self):
        o = selector.resolve_options(
            {"quality_tier": "high", "video_max_frames": 48, "max_images": 2}
        )
        self.assertEqual(o["max_frames"], 24)  # 12 格 × 2 张
        o2 = selector.resolve_options(
            {"quality_tier": "low", "video_cells_per_grid": 0, "video_max_frames": 48}
        )
        self.assertEqual(o2["max_frames"], 48)  # 不拆图时不按格数压

    def test_zero_and_minus_one_sentinels(self):
        low = selector.resolve_options({})
        self.assertEqual(low["grid_columns"], 3)  # -1 默认跟随档位
        self.assertEqual(low["cells_per_grid"], 6)
        self.assertEqual(low["max_edge"], 1280)
        o = selector.resolve_options(
            {"quality_tier": "high", "video_grid_columns": 0, "video_cells_per_grid": 0, "image_max_edge": 0}
        )
        self.assertEqual(o["grid_columns"], 0)  # 0 = 自动
        self.assertEqual(o["cells_per_grid"], 0)  # 0 = 不拆图
        self.assertEqual(o["max_edge"], 0)  # 0 = 原图

    def test_invalid_values_fall_back(self):
        o = selector.resolve_options(
            {
                "quality_tier": "ultra",
                "select_mode": "bogus",
                "decode_fps": "abc",
                "cut_abs": 999,
                "cut_min_gap_ms": 9999,
                "video_sec_per_frame": 0,
                "max_images": 99,
            }
        )
        self.assertEqual(o["tier"], "low")
        self.assertEqual(o["select_mode"], "auto")
        self.assertEqual(o["decode_fps"], 6)
        self.assertEqual(o["cut_abs"], 40.0)
        self.assertEqual(o["cut_min_gap"], 3.0)
        self.assertEqual(o["sec_per_frame"], 4.0)
        self.assertEqual(o["max_images"], 4)


class ScenePickerTest(unittest.TestCase):
    def test_hard_cut_is_kept(self):
        p = _picker()
        for i in range(8):
            p.push(i / 4.0, RED)
        for i in range(8, 16):
            p.push(i / 4.0, GREEN)
        picks = p.finish()
        self.assertEqual([(x["t"], x["via"]) for x in picks], [(0.0, "start"), (2.0, "cut")])
        self.assertEqual(p.stats()["cuts"], 1)
        self.assertEqual(p.stats()["marks"], 0)

    def test_static_video_only_start_and_end(self):
        p = _picker()
        for i in range(80):  # 20s @ 4fps
            p.push(i / 4.0, RED)
        picks = p.finish()
        self.assertEqual(len(picks), 2)
        self.assertEqual(picks[0]["via"], "start")
        self.assertEqual(picks[-1]["via"], "end")
        self.assertGreaterEqual(picks[-1]["t"], 19.0)
        self.assertEqual(p.stats()["cuts"], 0)
        self.assertEqual(p.stats()["marks"], 0)

    def test_slow_motion_is_marked_by_integral(self):
        p = _picker(fps=6, cut_abs=16, cut_min_gap=0.5, max_frames=10)
        for i in range(80):  # 13.3s，V 每帧 +3 → 每帧 1 分，72 分补一帧
            p.push(i / 6.0, _hsv(0, 255, min(255, i * 3)))
        picks = p.finish()
        self.assertEqual(p.stats()["cuts"], 0)
        self.assertEqual(p.stats()["marks"], 1)
        self.assertEqual([x["via"] for x in picks], ["start", "mark"])

    def test_flash_does_not_become_cut(self):
        p = _picker()
        for i in range(8):
            p.push(i / 4.0, RED)
        p.push(2.0, WHITE)
        for i in range(9, 16):
            p.push(i / 4.0, RED)
        p.finish()
        self.assertEqual(p.stats()["cuts"], 0)

    def test_scene_mode_only_keeps_cuts(self):
        p = _picker(mode="scene")
        for i in range(8):
            p.push(i / 4.0, RED)
        for i in range(8, 16):
            p.push(i / 4.0, GREEN)
        picks = p.finish()
        self.assertEqual([x["via"] for x in picks], ["start", "cut"])
        self.assertEqual(p.stats()["marks"], 0)
        self.assertEqual(p.stats()["floors"], 0)

    def test_scene_mode_without_cuts_keeps_only_start(self):
        p = _picker(mode="scene")
        for i in range(80):
            p.push(i / 4.0, RED)
        picks = p.finish()
        self.assertEqual([x["via"] for x in picks], ["start"])

    def test_short_hsv_is_rejected(self):
        p = _picker()
        with self.assertRaises(ValueError):
            p.push(0.0, b"\x00\x00\x00")

    def test_trim_respects_max_frames(self):
        p = _picker(max_frames=3, cut_min_gap=0.4)
        colors = [RED, GREEN, BLUE, YELLOW, MAGENTA, CYAN]
        for i, color in enumerate(colors):
            for j in range(4):
                p.push(i * 1.0 + j / 4.0, color)
        picks = p.finish()
        self.assertLessEqual(len(picks), 3)
        self.assertEqual(picks[0]["via"], "start")
        self.assertEqual([x["t"] for x in picks], sorted(x["t"] for x in picks))

    def test_hard_cut_tail_is_not_duplicated(self):
        p = _picker()
        for i in range(5):
            for j in range(4):
                p.push(i * 1.0 + j / 4.0, [RED, GREEN, BLUE, YELLOW, MAGENTA][i])
        picks = p.finish()
        self.assertEqual(picks[-1]["via"], "cut")
        self.assertNotIn("end", [x["via"] for x in picks])


class FillGapTest(unittest.TestCase):
    def test_fill_gap_adds_midpoint_when_budget_unused(self):
        p = _picker(max_frames=4)
        p.picks = [
            {"t": 0.0, "via": "start"},
            {"t": 4.0, "via": "mark"},
            {"t": 10.0, "via": "mark"},
        ]
        p.decoded = 100
        p.dups = 0
        p.cuts = 1
        p._fill_gap()
        self.assertEqual([x["t"] for x in p.picks], [0.0, 4.0, 7.0, 10.0])
        self.assertEqual(p.picks[2]["via"], "fill")
        self.assertEqual(p.stats()["fills"], 1)

    def test_fill_gap_skips_static_video(self):
        p = _picker(max_frames=3)
        p.picks = [{"t": 0.0, "via": "start"}, {"t": 10.0, "via": "end"}]
        p.decoded = 100
        p.dups = 60
        p._fill_gap()
        self.assertEqual(len(p.picks), 2)
        self.assertEqual(p.stats()["fills"], 0)

    def test_fill_gap_skips_dense_cuts(self):
        p = _picker(max_frames=3)
        p.picks = [{"t": 0.0, "via": "start"}, {"t": 10.0, "via": "cut"}]
        p.decoded = 100
        p.dups = 0
        p.cuts = 2
        p._fill_gap()
        self.assertEqual(len(p.picks), 2)
        self.assertEqual(p.stats()["fills"], 0)

    def test_fill_gap_skips_full_budget(self):
        p = _picker(max_frames=2)
        p.picks = [{"t": 0.0, "via": "start"}, {"t": 10.0, "via": "end"}]
        p.decoded = 100
        p.dups = 0
        p.cuts = 0
        p._fill_gap()
        self.assertEqual(len(p.picks), 2)
        self.assertEqual(p.stats()["fills"], 0)


class UniformTimesTest(unittest.TestCase):
    def test_60s_caps_at_12(self):
        times = selector._uniform_times(60.0, 12, 4.0)
        self.assertEqual(len(times), 12)
        self.assertEqual(times[0], 0.0)
        self.assertAlmostEqual(times[-1], 55.0, places=3)

    def test_short_video_respects_sec_per_frame(self):
        times = selector._uniform_times(20.0, 6, 4.0)
        self.assertEqual(len(times), 6)
        self.assertAlmostEqual(times[-1], 16.667, places=2)

    def test_tiny_video_has_at_least_two(self):
        times = selector._uniform_times(5.0, 12, 4.0)
        self.assertEqual(len(times), 2)
        self.assertEqual(times, [0.0, 2.5])

    def test_zero_duration(self):
        self.assertEqual(selector._uniform_times(0.0, 6, 4.0), [])


class GuardTest(unittest.TestCase):
    """运动补偿 / 前景守卫 / 未来帧确认。

    素材是合成的 64×36 HSV 网格：旧逻辑（只看分数 + 尖峰）在这些场景里都会
    误切；新逻辑靠 mc、稳定背景和后续帧把切点挡掉。
    """

    FPS = 4.0

    def _pan_cols(self, seed: int = 5):
        import random

        rng = random.Random(seed)
        return [
            [rng.choice((0, 85, 170)) for _ in range(64)] for _ in range(36)
        ]

    def _pan(self, cols, shift: int) -> bytes:
        buf = bytearray()
        for y in range(36):
            for x in range(64):
                buf += bytes([cols[y][(x + shift) % 64], 255, 255])
        return bytes(buf)

    def _bg(self) -> bytes:
        return _hsv(170, 255, 80)

    def _hand(self, rows, cols) -> bytes:
        buf = bytearray(self._bg())
        for y in rows:
            for x in cols:
                i = (y * 64 + x) * 3
                buf[i:i + 3] = bytes([20, 200, 220])
        return bytes(buf)

    def _picker(self):
        return selector.ScenePicker(
            fps=self.FPS, cut_abs=16, cut_min_gap=0.5, max_frames=10
        )

    def test_whole_screen_pan_is_not_a_cut(self):
        cols = self._pan_cols()
        before, after = self._pan(cols, 0), self._pan(cols, 2)
        # 同位置分数够高、尖峰也成立——旧逻辑会在这里切
        self.assertGreaterEqual(selector.score_pair(before, after), 16.0)
        p = self._picker()
        for i in range(8):
            p.push(i / self.FPS, before)
        for i in range(8):
            p.push(2.0 + i / self.FPS, after)
        p.finish()
        self.assertEqual(p.stats()["cuts"], 0)

    def test_hand_covering_part_of_frame_is_not_a_cut(self):
        bg = self._bg()
        hand = self._hand(range(6, 24), range(16, 48))
        p = self._picker()
        for i in range(8):
            p.push(i / self.FPS, bg)
        p.push(2.0, hand)
        p.push(2.25, hand)
        for i in range(4):
            p.push(2.5 + i / self.FPS, bg)
        p.finish()
        self.assertEqual(p.stats()["cuts"], 0)

    def test_full_frame_occlusion_confirmed_by_future(self):
        bg = self._bg()
        big = self._hand(range(1, 34), range(0, 64))
        # 整屏被挡住：面积太大，前景守卫不接；要靠 0.5s 后画面回来才拦得住
        self.assertGreaterEqual(selector.score_pair(bg, big), selector.CUT_FUTURE_MIN_SCORE)
        p = self._picker()
        for i in range(8):
            p.push(i / self.FPS, bg)
        p.push(2.0, big)
        p.push(2.25, big)
        for i in range(4):
            p.push(2.5 + i / self.FPS, bg)
        p.finish()
        self.assertEqual(p.stats()["cuts"], 0)

    def test_real_cut_still_wins_with_background_model(self):
        p = self._picker()
        for i in range(8):
            p.push(i / self.FPS, RED)
        for i in range(8):
            p.push(2.0 + i / self.FPS, GREEN)
        p.finish()
        self.assertEqual(p.stats()["cuts"], 1)
        self.assertEqual([x["t"] for x in p.picks if x["via"] == "cut"], [2.0])

    def test_single_flash_frame_not_a_cut(self):
        p = self._picker()
        for i in range(8):
            p.push(i / self.FPS, RED)
        p.push(2.0, WHITE)
        for i in range(7):
            p.push(2.25 + i / self.FPS, RED)
        p.finish()
        self.assertEqual(p.stats()["cuts"], 0)


if __name__ == "__main__":
    unittest.main()
