# -*- coding: utf-8 -*-
"""生成本机验收用的基准视频（卡 15 三段 + 卡 26 三段 60s 量级）。

用法（插件根目录）：
    python tests/make_bench.py --out %TEMP%\\video_understanding_bench

产出：
- hard_cut.mp4 / static.mp4 / one_shot.mp4   卡 15 的 15-20s 功能片
- hard_cut_60s.mp4                           60s 硬切幻灯片（20 段，19 个切点）
- static_60s.mp4                             60s 静止画面
- handheld_60s.mp4                           60s 手持一镜到底（整屏平移 + 抖动）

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
# 60s 幻灯片：5 段循环 4 轮 = 20 段、19 个切点
SLIDES_60 = 20
# 手持一镜到底的底层大图（比输出大，留出平移余量）
BIG_W, BIG_H = 1920, 1080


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


def _static_png(out: Path, name: str = "static.png") -> Path:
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
    p = out / name
    im.save(p)
    return p


def _big_scene_png(out: Path) -> Path:
    """1920x1080 的“屏幕录制”底图：平移时每帧都有大量细节，专门逼误切。"""
    im = Image.new("RGB", (BIG_W, BIG_H), (18, 22, 30))
    d = ImageDraw.Draw(im)
    for row in range(6):
        for col in range(8):
            x = 40 + col * 235
            y = 40 + row * 170
            fill = (34 + (row * 17) % 40, 40 + (col * 23) % 40, 52 + (row + col) % 40)
            d.rectangle([x, y, x + 215, y + 150], fill=fill, outline=(90, 100, 120), width=2)
            for k in range(4):
                d.rectangle([x + 14, y + 18 + k * 30, x + 40 + (k * 47 + col * 13) % 150, y + 32 + k * 30], fill=(120, 132, 150))
    d.rectangle([40, 40, BIG_W - 40, 110], fill=(48, 56, 72))
    d.text((70, 55), "HANDHELD SCREEN WALKTHROUGH", font=_font(44, True), fill=(240, 244, 250))
    for i in range(12):
        d.text((70 + i * 150, 1020), "FRAME %02d" % i, font=_font(28, True), fill=(190, 200, 216))
    p = out / "big_scene.png"
    im.save(p)
    return p


def _concat_hard_cut(ff: str, out: Path, pngs: list[Path], dst_name: str, repeats: int = 1) -> Path:
    list_file = out / (dst_name + "_list.txt")
    lines = []
    for _ in range(repeats):
        for p in pngs:
            lines.append("file '%s'" % p.as_posix())
            lines.append("duration %d" % SEG_SECONDS)
    lines.append("file '%s'" % pngs[-1].as_posix())
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    dst = out / dst_name
    _run([
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-t", str(len(pngs) * SEG_SECONDS * repeats),
        "-vf", "fps=%d,format=yuv420p" % FPS,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-movflags", "+faststart", str(dst),
    ])
    return dst


def _loop_still(ff: str, png: Path, seconds: int, dst: Path, crf: int = 20) -> Path:
    _run([
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-i", str(png), "-t", str(seconds), "-r", str(FPS),
        "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        "-movflags", "+faststart", str(dst),
    ])
    return dst


def _handheld(ff: str, png: Path, seconds: int, dst: Path) -> Path:
    """整屏平移 + 手持抖动：一镜到底，预期 0 个切点。"""
    # x/y 都在大图范围内：x ∈ [320+300*sin] => [20, 620]，加 1280 最宽 1900 < 1920
    x = "320+300*sin(t/6.3)+10*sin(t*2.7)"
    y = "180+140*sin(t/8.7+1)+7*sin(t*3.1)"
    vf = "crop=w=%d:h=%d:x=%s:y=%s,fps=%d,format=yuv420p" % (W, H, x, y, FPS)
    _run([
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-i", str(png), "-t", str(seconds),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-movflags", "+faststart", str(dst),
    ])
    return dst


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(tempfile.gettempdir()) / "video_understanding_bench"))
    ap.add_argument("--ffmpeg", default="")
    ap.add_argument("--skip-60s", action="store_true", help="只造卡 15 的短片")
    args = ap.parse_args()
    ff = _ffmpeg(args.ffmpeg)
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    pngs = _hard_cut_pngs(out)
    hard = _concat_hard_cut(ff, out, pngs, "hard_cut.mp4")

    static_png = _static_png(out)
    static = _loop_still(ff, static_png, 20, out / "static.mp4")

    one_shot = out / "one_shot.mp4"
    _run([
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=%dx%d:rate=%d:duration=20" % (W, H, FPS),
        "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-movflags", "+faststart", str(one_shot),
    ])

    made = [hard, static, one_shot]
    if not args.skip_60s:
        # 60s 硬切：5 段循环 4 轮（19 个切点），比 -stream_loop 更贴近真实幻灯片
        made.append(_concat_hard_cut(ff, out, pngs, "hard_cut_60s.mp4", repeats=SLIDES_60 // len(pngs)))
        made.append(_loop_still(ff, static_png, 60, out / "static_60s.mp4", crf=23))
        big = _big_scene_png(out)
        made.append(_handheld(ff, big, 60, out / "handheld_60s.mp4"))

    for p in made:
        print("%-18s %8.1f KB" % (p.name, p.stat().st_size / 1024))
    print("输出目录：%s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())