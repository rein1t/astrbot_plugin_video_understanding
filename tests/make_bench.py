# -*- coding: utf-8 -*-
"""生成卡 15 的三段基准视频（硬切 / 一镜到底 / 静止）。

用法（插件根目录）：
    python tests/make_bench.py --out %TEMP%\\video_understanding_bench

只写 --out 指定的目录，不碰插件目录以外的别的东西。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1280, 720
FPS = 30
SEG_SECONDS = 3
SEG_COLORS = [
    (214, 48, 48),
    (46, 160, 90),
    (50, 90, 210),
    (232, 190, 50),
    (190, 60, 170),
]


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "arialbd.ttf" if bold else "arial.ttf"
    for base in (os.environ.get("WINDIR", r"C:\Windows"), "/usr/share/fonts"):
        p = Path(base) / "Fonts" / name
        if p.exists():
            return ImageFont.truetype(str(p), size)
    return ImageFont.load_default()


def _ffmpeg(explicit: str = "") -> str:
    if explicit:
        return explicit
    found = shutil.which("ffmpeg")
    if found:
        return found
    for p in (r"C:\Program Files\ffmpeg\bin\ffmpeg.exe", "/usr/bin/ffmpeg"):
        if Path(p).exists():
            return p
    raise SystemExit("找不到 ffmpeg，用 --ffmpeg 指定")


def _run(args: list[str]) -> None:
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise SystemExit("ffmpeg 失败：%s\n%s" % (" ".join(args), proc.stderr.decode("utf-8", "replace")[-2000:]))


def _hard_cut_pngs(out: Path) -> list[Path]:
    big = _font(96, True)
    mid = _font(56, True)
    paths = []
    for i, color in enumerate(SEG_COLORS):
        im = Image.new("RGB", (W, H), color)
        d = ImageDraw.Draw(im)
        d.rectangle([0, 0, W, 120], fill=(18, 18, 22))
        d.text((40, 18), "SEG %d / %d" % (i + 1, len(SEG_COLORS)), font=big, fill=(255, 255, 255))
        d.text((40, 610), "%d-%ds" % (i * SEG_SECONDS, (i + 1) * SEG_SECONDS), font=mid, fill=(255, 255, 255))
        # 右侧一个高对比几何块，让每段不只靠底色区分
        d.ellipse([900, 300, 1150, 550], fill=(255, 255, 255) if i % 2 == 0 else (0, 0, 0))
        p = out / ("seg%d.png" % (i + 1))
        im.save(p)
        paths.append(p)
    return paths


def _static_png(out: Path) -> Path:
    im = Image.new("RGB", (W, H), (26, 30, 38))
    d = ImageDraw.Draw(im)
    d.rectangle([80, 60, 1200, 660], fill=(38, 44, 56), outline=(96, 108, 128), width=3)
    d.rectangle([80, 60, 1200, 124], fill=(52, 60, 76))
    d.text((108, 74), "STATIC SCREEN RECORDING", font=_font(40, True), fill=(235, 238, 245))
    for i in range(6):
        y = 180 + i * 62
        d.rectangle([120, y, 1120, y + 22], fill=(70, 80, 96))
        d.rectangle([120, y + 30, 120 + (i * 97) % 700, y + 36], fill=(110, 122, 142))
    d.text((930, 610), "00:20", font=_font(48, True), fill=(210, 216, 228))
    p = out / "static.png"
    im.save(p)
    return p


def _concat_hard_cut(ff: str, out: Path, pngs: list[Path]) -> Path:
    list_file = out / "hard_cut_list.txt"
    lines = []
    for p in pngs:
        lines.append("file '%s'" % p.as_posix())
        lines.append("duration %d" % SEG_SECONDS)
    lines.append("file '%s'" % pngs[-1].as_posix())
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    dst = out / "hard_cut.mp4"
    _run([
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-t", str(len(pngs) * SEG_SECONDS),
        "-vf", "fps=%d,format=yuv420p" % FPS,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-movflags", "+faststart", str(dst),
    ])
    return dst


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(tempfile.gettempdir()) / "video_understanding_bench"))
    ap.add_argument("--ffmpeg", default="")
    args = ap.parse_args()
    ff = _ffmpeg(args.ffmpeg)
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    pngs = _hard_cut_pngs(out)
    hard = _concat_hard_cut(ff, out, pngs)

    static_png = _static_png(out)
    static = out / "static.mp4"
    _run([
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-i", str(static_png), "-t", "20", "-r", str(FPS),
        "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-movflags", "+faststart", str(static),
    ])

    one_shot = out / "one_shot.mp4"
    _run([
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=%dx%d:rate=%d:duration=20" % (W, H, FPS),
        "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-movflags", "+faststart", str(one_shot),
    ])

    hard60 = out / "hard_cut_60s.mp4"
    _run([
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-stream_loop", "3", "-i", str(hard), "-t", "60",
        "-vf", "fps=%d,format=yuv420p" % FPS,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-movflags", "+faststart", str(hard60),
    ])

    for p in (hard, static, one_shot, hard60):
        print("%-18s %8.1f KB" % (p.name, p.stat().st_size / 1024))
    print("输出目录：%s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
