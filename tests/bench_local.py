# -*- coding: utf-8 -*-
"""卡 15 本机验收：三段基准视频 × 三档精度。

用法（插件根目录）：
    python tests/bench_local.py --dir %TEMP%\\video_understanding_bench

判据：
- 硬切：5 段全覆盖，切点落在 3/6/9/12s 附近，时间戳与画面颜色一致
- 一镜到底：至少 3 帧，时间递增，帧间不重复，帧数不超档位上限
- 静止：只给首尾 2 帧，不重复出中间帧，无硬切/积分补帧
- 60s 硬切 low 档处理 <= 5s
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._stub import install  # noqa: E402

install()

from PIL import Image, ImageChops, ImageStat  # noqa: E402

from core.media import describe_video  # noqa: E402
from core.selector import TIERS, resolve_options, select_video_frames  # noqa: E402
from core.video_reader import extract_frames_at  # noqa: E402

SEG_COLORS = [
    (214, 48, 48),
    (46, 160, 90),
    (50, 90, 210),
    (232, 190, 50),
    (190, 60, 170),
]


def _center_rgb(im: Image.Image) -> tuple[int, int, int]:
    im = im.convert("RGB")
    x, y = im.width // 2, im.height // 2
    box = im.crop((max(0, x - 4), max(0, y - 4), min(im.width, x + 5), min(im.height, y + 5)))
    stat = ImageStat.Stat(box)
    return tuple(int(v) for v in stat.mean[:3])


def _dist(a, b) -> float:
    return sum((int(x) - int(y)) ** 2 for x, y in zip(a, b)) ** 0.5


def _mean_diff(a: Image.Image, b: Image.Image) -> float:
    la = a.convert("L").resize((64, 36))
    lb = b.convert("L").resize((64, 36))
    return float(ImageStat.Stat(ImageChops.difference(la, lb)).mean[0])


def _check_hard(times, picks, frames) -> list[str]:
    errs = []
    if len(times) < 5:
        errs.append("帧数 %d < 5，未覆盖 5 段" % len(times))
    cut_ts = [p["t"] for p in picks if p.get("via") == "cut"]
    for want in (3.0, 6.0, 9.0, 12.0):
        if not any(abs(t - want) <= 0.35 for t in cut_ts):
            errs.append("缺切点 %.1fs（实际 %s）" % (want, [round(t, 2) for t in cut_ts]))
    for i in range(5):
        lo, hi = i * 3.0, (i + 1) * 3.0
        if not any(lo - 0.05 <= t < hi for t in times):
            errs.append("第 %d 段无帧" % (i + 1))
    for t, im in frames:
        idx = min(4, max(0, int(t // 3.0)))
        d = _dist(_center_rgb(im), SEG_COLORS[idx])
        if d > 70:
            errs.append("t=%.2f 画面色 %s 与第 %d 段 %s 不符（d=%.1f）" % (t, _center_rgb(im), idx + 1, SEG_COLORS[idx], d))
    return errs


def _check_static(times, picks, frames) -> list[str]:
    errs = []
    if len(times) != 2:
        errs.append("静止片出帧 %d 张（应为 2 张首尾）: %s" % (len(times), [round(t, 2) for t in times]))
    if not times or times[0] > 0.5:
        errs.append("首帧不在开头: %s" % (times[:1],))
    if not times or times[-1] < 18.5:
        errs.append("尾帧不在结尾: %s" % (times[-1:],))
    for t in times[1:-1]:
        errs.append("中间重复出帧 t=%.2f" % t)
    if any(p.get("via") == "cut" for p in picks):
        errs.append("静止片误判硬切")
    if any(p.get("via") == "mark" for p in picks):
        errs.append("静止片误判积分补帧")
    for i in range(len(frames) - 1):
        if _mean_diff(frames[i][1], frames[i + 1][1]) > 0.5:
            errs.append("静止片帧间不一致（t=%.2f/%.2f）" % (frames[i][0], frames[i + 1][0]))
    return errs


def _check_one_shot(times, picks, frames, tier: str) -> list[str]:
    errs = []
    if len(times) < 3:
        errs.append("一镜到底出帧 %d 张 < 3" % len(times))
    if len(times) > TIERS[tier]["max_frames"]:
        errs.append("出帧 %d 超档位上限 %d" % (len(times), TIERS[tier]["max_frames"]))
    for a, b in zip(times, times[1:]):
        if b <= a:
            errs.append("时间未递增: %.2f -> %.2f" % (a, b))
        elif b - a < 0.4:
            errs.append("相邻帧间隔 %.2fs < 0.4s" % (b - a))
    diffs = [_mean_diff(frames[i][1], frames[i + 1][1]) for i in range(len(frames) - 1)]
    if not diffs or max(diffs) < 3.0:
        errs.append("帧间几乎无变化（max diff %.2f），可能重复出帧" % (max(diffs) if diffs else 0.0))
    if diffs and min(diffs) < 0.3:
        errs.append("存在重复帧（min diff %.2f）" % min(diffs))
    return errs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(Path.home() / "AppData/Local/Temp/video_understanding_bench"))
    ap.add_argument("--tiers", default="low,medium,high")
    ap.add_argument("--save", action="store_true", help="把宫格 PNG 存到 bench_out/")
    args = ap.parse_args()
    base = Path(args.dir).resolve()
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    out_dir = base / "bench_out"
    if args.save:
        out_dir.mkdir(parents=True, exist_ok=True)

    videos = {
        "hard_cut": base / "hard_cut.mp4",
        "one_shot": base / "one_shot.mp4",
        "static": base / "static.mp4",
    }
    missing = [str(p) for p in videos.values() if not p.exists()]
    if missing:
        print("缺视频：%s\n先跑 python tests/make_bench.py --out %s" % (", ".join(missing), base))
        return 2

    report = []
    failed = 0
    for name, path in videos.items():
        for tier in tiers:
            conf = {"quality_tier": tier, "select_mode": "auto"}
            t0 = time.perf_counter()
            res = describe_video(str(path), conf=conf)
            elapsed = time.perf_counter() - t0
            meta = res.get("meta") or {}
            times = list(meta.get("times") or [])
            picks = list(meta.get("picks") or [])
            ok = bool(res.get("ok"))
            errs = [] if ok else ["describe_video 失败: %s" % res.get("note")]
            frames = []
            if ok:
                fr = extract_frames_at(str(path), times, max_edge=160, timeout=60.0)
                if not fr.get("ok"):
                    errs.append("按时间点回抽失败: %s" % fr.get("reason"))
                else:
                    frames = fr["frames"]
            if ok and not errs:
                if name == "hard_cut":
                    errs += _check_hard(times, picks, frames)
                elif name == "static":
                    errs += _check_static(times, picks, frames)
                else:
                    errs += _check_one_shot(times, picks, frames, tier)

            line = {
                "video": name,
                "tier": tier,
                "ok": ok and not errs,
                "elapsed_sec": round(elapsed, 3),
                "frames": len(times),
                "mode": meta.get("mode"),
                "times": [round(t, 2) for t in times],
                "picks": [(round(p["t"], 2), p.get("via")) for p in picks],
                "stats": meta.get("stats"),
                "errors": errs,
                "note": res.get("note", ""),
            }
            report.append(line)
            if not line["ok"]:
                failed += 1
            if args.save and res.get("pngs"):
                for i, png in enumerate(res["pngs"]):
                    (out_dir / ("%s_%s_%d.png" % (name, tier, i))).write_bytes(png)

    # 60s 性能
    perf = {}
    p60 = base / "hard_cut_60s.mp4"
    if p60.exists():
        for tier in tiers:
            t0 = time.perf_counter()
            r = describe_video(str(p60), conf={"quality_tier": tier, "select_mode": "auto"})
            dt = time.perf_counter() - t0
            perf[tier] = {"ok": bool(r.get("ok")), "elapsed_sec": round(dt, 3), "frames": len((r.get("meta") or {}).get("times") or [])}
        if perf.get("low", {}).get("elapsed_sec", 99) > 5.0:
            failed += 1
            perf["low"]["error"] = "low 档 60s 超过 5s"

    # 模式 / 降级 / 默认配置检查
    mode_checks = []

    def _check(name: str, ok: bool, detail: str) -> None:
        nonlocal failed
        mode_checks.append({"check": name, "ok": bool(ok), "detail": detail})
        if not ok:
            failed += 1

    hard = videos["hard_cut"]
    one_shot = videos["one_shot"]

    r = describe_video(str(hard), conf={"quality_tier": "low", "select_mode": "uniform"})
    m = r.get("meta") or {}
    _check(
        "uniform 模式",
        bool(r.get("ok")) and m.get("mode") == "uniform" and bool(m.get("times")) and "等距" in r.get("note", ""),
        "mode=%s times=%s" % (m.get("mode"), [round(t, 2) for t in m.get("times") or []]),
    )

    r = describe_video(str(one_shot), conf={"quality_tier": "low", "select_mode": "scene"})
    m = r.get("meta") or {}
    _check(
        "scene 模式（一镜到底只留首帧）",
        bool(r.get("ok")) and m.get("mode") == "scene" and list(m.get("times") or []) == [0.0],
        "mode=%s times=%s" % (m.get("mode"), m.get("times")),
    )

    if p60.exists():
        r = describe_video(
            str(p60),
            conf={"quality_tier": "low", "select_mode": "auto", "video_max_duration_sec": "10"},
        )
        m = r.get("meta") or {}
        _check(
            "超时长退化 uniform + 注明",
            bool(r.get("ok"))
            and m.get("mode") == "uniform"
            and len(m.get("times") or []) <= 12
            and "仅抽帧、未做变化分选帧" in r.get("note", ""),
            "mode=%s frames=%d note=%s" % (m.get("mode"), len(m.get("times") or []), r.get("note", "")[-80:]),
        )

    import core.media as media_mod

    orig_resolve = media_mod.resolve_ffmpeg
    media_mod.resolve_ffmpeg = lambda *a, **k: None
    try:
        r = describe_video(str(hard), conf={"quality_tier": "low"})
    finally:
        media_mod.resolve_ffmpeg = orig_resolve
    _check(
        "无 ffmpeg 降级",
        not r.get("ok") and "没有可用的 ffmpeg" in r.get("note", ""),
        "ok=%s note=%s" % (r.get("ok"), r.get("note", "")[:80]),
    )

    orig_extract = media_mod.extract_frames_at
    media_mod.extract_frames_at = lambda *a, **k: {"ok": False, "frames": [], "reason": "模拟回抽失败"}
    try:
        r = describe_video(str(hard), conf={"quality_tier": "low"})
    finally:
        media_mod.extract_frames_at = orig_extract
    m = r.get("meta") or {}
    _check(
        "选中帧回抽失败降级",
        bool(r.get("ok")) and m.get("mode") == "uniform" and "降级为等距抽帧" in r.get("note", ""),
        "mode=%s frames=%d" % (m.get("mode"), len(m.get("times") or [])),
    )

    schema = json.loads((Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(encoding="utf-8"))
    defaults = {k: v.get("default") for k, v in schema.items()}
    r = describe_video(str(hard), conf=defaults)
    m = r.get("meta") or {}
    _check(
        "schema 默认值直接可用",
        bool(r.get("ok")) and m.get("mode") == "auto" and len(m.get("times") or []) >= 5,
        "mode=%s frames=%d" % (m.get("mode"), len(m.get("times") or [])),
    )

    text = json.dumps({"report": report, "perf_60s": perf, "mode_checks": mode_checks}, ensure_ascii=False, indent=2)
    (base / "bench_report.json").write_text(text, encoding="utf-8")
    for row in report:
        status = "PASS" if row["ok"] else "FAIL"
        print("%-8s %-6s %s %5.2fs  frames=%-2d mode=%-7s %s" % (
            row["video"], row["tier"], status, row["elapsed_sec"], row["frames"], row["mode"],
            "" if row["ok"] else " | ".join(row["errors"])))
    for tier, info in perf.items():
        print("60s     %-6s %5.2fs  frames=%d %s" % (tier, info["elapsed_sec"], info["frames"], info.get("error", "")))
    for row in mode_checks:
        print("%-34s %s  %s" % (row["check"], "PASS" if row["ok"] else "FAIL", row["detail"]))
    print("报告：%s" % (base / "bench_report.json"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
