# -*- coding: utf-8 -*-
"""core/grid.py 的布局与画布对齐单测（卡 26：画布宽必须是 42 的整数倍）。"""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests._stub import install  # noqa: E402

install()

from PIL import Image  # noqa: E402

from core import grid  # noqa: E402


def _frame(w: int, h: int, color=(40, 80, 160)) -> Image.Image:
    return Image.new("RGB", (w, h), color)


class GridLayoutTest(unittest.TestCase):
    def test_columns_zero_picks_full_rows(self):
        self.assertEqual(grid.grid_layout(6, 3), (3, 2))
        self.assertEqual(grid.grid_layout(12, 4), (4, 3))

    def test_columns_limited_by_count(self):
        self.assertEqual(grid.grid_layout(2, 4), (2, 1))


class ResolveEdgeTest(unittest.TestCase):
    def test_edge_plus_gap_is_patch_multiple(self):
        for cols in (1, 2, 3, 4, 6):
            for cell_w in (144, 256, 320, 480, 720, 1280):
                for limit in (0, 640, 1280, 1600, 1920, 4096):
                    edge = grid.resolve_edge(cols, cell_w, edge_limit=limit)
                    self.assertEqual(
                        (edge + grid.GAP) % grid.PATCH,
                        0,
                        "cols=%d cell_w=%d limit=%d edge=%d" % (cols, cell_w, limit, edge),
                    )

    def test_max_edge_is_hard_ceiling(self):
        edge = grid.resolve_edge(3, 480, max_edge=1000)
        self.assertLessEqual(edge + grid.GAP, 1000)

    def test_floor_is_respected(self):
        self.assertGreaterEqual(grid.resolve_edge(1, 10, edge_limit=1) + grid.GAP, grid.PATCH)


class PlanGridTest(unittest.TestCase):
    def test_canvas_width_aligned_for_layout_matrix(self):
        for n, cols, fw, fh in (
            (4, 3, 480, 270),
            (5, 3, 256, 144),
            (6, 3, 480, 270),
            (9, 3, 320, 180),
            (12, 4, 480, 270),
            (12, 4, 256, 144),
            (24, 4, 480, 270),
            (2, 0, 1280, 720),
            (1, 0, 144, 256),
        ):
            for max_edge, edge_limit in ((0, 0), (0, 1280), (1920, 0), (0, 1920)):
                plan = grid.plan_grid(
                    n, fw, fh, columns=cols, max_edge=max_edge, edge_limit=edge_limit
                )
                self.assertEqual(
                    plan["canvas_w"] % grid.PATCH,
                    0,
                    "n=%d cols=%d %dx%d max_edge=%d limit=%d -> %r"
                    % (n, cols, fw, fh, max_edge, edge_limit, plan),
                )
                content = plan["cols"] * plan["cell_w"] + grid.GAP * (plan["cols"] + 1)
                self.assertGreaterEqual(plan["canvas_w"], content)
                self.assertLess(plan["canvas_w"] - content, grid.PATCH)

    def test_canvas_height_matches_rows(self):
        plan = grid.plan_grid(6, 480, 270, columns=3)
        self.assertEqual(plan["canvas_h"], plan["rows"] * plan["cell_h"] + grid.GAP * (plan["rows"] + 1))

    def test_legible_flag(self):
        big = grid.plan_grid(4, 480, 270, columns=2)
        self.assertTrue(big["legible"])
        small = grid.plan_grid(12, 120, 68, columns=4)
        self.assertFalse(small["legible"])


class ComposeGridTest(unittest.TestCase):
    def test_png_width_matches_plan_and_is_aligned(self):
        frames = [_frame(480, 270, (i * 40, 60, 120)) for i in range(6)]
        times = [float(i) for i in range(6)]
        info: dict = {}
        blob = grid.compose_grid(frames, times, columns=3, info=info)
        self.assertIsNotNone(blob)
        im = Image.open(io.BytesIO(blob))
        self.assertEqual(im.format, "PNG")
        self.assertEqual(im.size, (info["canvas_w"], info["canvas_h"]))
        self.assertEqual(im.width % grid.PATCH, 0)

        plan = grid.plan_grid(6, 480, 270, columns=3)
        self.assertEqual(info["canvas_w"], plan["canvas_w"])
        self.assertEqual(info["canvas_h"], plan["canvas_h"])
        self.assertEqual(info["cell_w"], plan["cell_w"])

    def test_single_column_still_aligned(self):
        blob = grid.compose_grid([_frame(144, 256)], [0.0], columns=1)
        self.assertIsNotNone(blob)
        im = Image.open(io.BytesIO(blob))
        self.assertEqual(im.width % grid.PATCH, 0)

    def test_empty_frames_returns_none(self):
        self.assertIsNone(grid.compose_grid([], []))

    def test_single_png_respects_edge(self):
        blob = grid.single_png(_frame(1280, 720), edge_limit=640)
        self.assertIsNotNone(blob)
        im = Image.open(io.BytesIO(blob))
        self.assertLessEqual(max(im.size), grid.resolve_edge(1, 1280, edge_limit=640))

    def test_captions_change_pixels_only_where_present(self):
        frames = [_frame(480, 270, (20, 20, 20)) for _ in range(4)]
        times = [0.0, 3.0, 6.0, 9.0]
        plain = grid.compose_grid(frames, times, columns=2)
        with_cap = grid.compose_grid(
            frames, times, columns=2, captions=["你好世界", None, None, None]
        )
        self.assertNotEqual(plain, with_cap)
        # 没台词的图与不带 captions 时应完全一致（不占位、不改尺寸）
        none_caps = grid.compose_grid(
            frames, times, columns=2, captions=[None, None, None, None]
        )
        self.assertEqual(plain, none_caps)

    def test_wrap_caption_limits_lines(self):
        from PIL import ImageDraw
        self.assertTrue(hasattr(grid, "_wrap_caption"))
        canvas = Image.new("RGB", (10, 10))
        draw = ImageDraw.Draw(canvas)
        font = grid._load_font(12)
        lines = grid._wrap_caption(draw, "字" * 40, font, 60, 3)
        self.assertLessEqual(len(lines), 3)
        self.assertTrue(lines[-1].endswith("…"))


if __name__ == "__main__":
    unittest.main()