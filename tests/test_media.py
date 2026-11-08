"""宫格拆图：先塞满再拆、张数上限与布局文案。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests._stub import install  # noqa: E402

install()

from core import media  # noqa: E402


def _frames(n: int, size=(64, 36)) -> list:
    out = []
    for i in range(n):
        out.append(Image.new("RGB", size, ((i * 37) % 256, 80, 160)))
    return out


class ComposeGridsTest(unittest.TestCase):
    def _plans(self, total, **kw):
        plans: list[dict] = []
        pngs = media.compose_grids(
            _frames(total),
            [float(i) for i in range(total)],
            plans=plans,
            **kw,
        )
        self.assertEqual(len(pngs), len(plans))
        return plans

    def test_fill_first_then_remainder(self):
        # 10 帧 / 每张 6 格 → 6+4，而不是均衡的 5+5
        plans = self._plans(10, columns=3, cells_per_grid=6, max_images=2)
        self.assertEqual([p["cells"] for p in plans], [6, 4])

    def test_single_grid_when_under_capacity(self):
        plans = self._plans(4, columns=2, cells_per_grid=6, max_images=2)
        self.assertEqual([p["cells"] for p in plans], [4])

    def test_max_images_forces_balance(self):
        # 13 帧 / 6 格本来要 3 张，只给 2 张 → 7+6，不丢帧
        plans = self._plans(13, columns=3, cells_per_grid=6, max_images=2)
        self.assertEqual([p["cells"] for p in plans], [7, 6])

    def test_max_images_one_keeps_single(self):
        plans = self._plans(10, columns=3, cells_per_grid=6, max_images=1)
        self.assertEqual([p["cells"] for p in plans], [10])

    def test_empty_input(self):
        self.assertEqual(media.compose_grids([], []), [])

    def test_layout_sentence_mentions_grid(self):
        plans = self._plans(6, columns=3, cells_per_grid=6, max_images=1)
        text = media._layout_sentence(plans)
        self.assertIn("3 列", text)
        self.assertIn("2 行", text)


class ByteBudgetTest(unittest.TestCase):
    """图片字节预算：预算内不动，超了先 JPEG 再缩边，绝不超预算。"""

    @staticmethod
    def _noisy_png(size=(720, 480), seed=7) -> bytes:
        import io
        import random

        rnd = random.Random(seed)
        im = Image.new("RGB", size)
        im.putdata(
            [(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(size[0] * size[1])]
        )
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()

    def test_budget_inner_keeps_png_bytes(self):
        png = self._noisy_png((160, 120))
        out, ext = media.fit_image_bytes(png, 10 * 1024 * 1024)
        self.assertEqual((out, ext), (png, "png"))

    def test_over_budget_falls_back_to_jpeg_within_limit(self):
        png = self._noisy_png()
        self.assertGreater(len(png), 300 * 1024)
        budget = 120 * 1024
        out, ext = media.fit_image_bytes(png, budget)
        self.assertEqual(ext, "jpg")
        self.assertLessEqual(len(out), budget)
        self.assertEqual(out[:3], b"\xff\xd8\xff")
        import io

        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.format, "JPEG")

    def test_tiny_budget_shrinks_until_under(self):
        png = self._noisy_png()
        budget = 25 * 1024
        out, ext = media.fit_image_bytes(png, budget)
        self.assertEqual(ext, "jpg")
        self.assertLessEqual(len(out), budget)

    def test_zero_budget_disables(self):
        png = self._noisy_png((160, 120))
        out, ext = media.fit_image_bytes(png, 0)
        self.assertEqual((out, ext), (png, "png"))

    def test_apply_budget_maps_formats_one_to_one(self):
        small = media.fit_image_bytes(self._noisy_png((64, 48)), 10 * 1024 * 1024)[0]
        big = self._noisy_png()
        outs, formats = media._apply_byte_budget([small, big], 100 * 1024)
        self.assertEqual(len(outs), 2)
        self.assertEqual(formats, ["png", "jpg"])
        self.assertTrue(all(len(o) <= 100 * 1024 for o in outs))

    def test_save_png_temp_picks_suffix_by_magic(self):
        import io

        im = Image.new("RGB", (32, 32), (10, 20, 30))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        path = media.save_png_temp(buf.getvalue(), prefix="vu_test_")
        self.assertIsNotNone(path)
        try:
            self.assertTrue(path.endswith(".jpg"), path)
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(3), b"\xff\xd8\xff")
        finally:
            Path(path).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()