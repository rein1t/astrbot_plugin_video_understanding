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
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._stub import install  # noqa: E402

install()

from PIL import Image, ImageChops, ImageStat  # noqa: E402

from core.media import describe_video  # noqa: E402
from core.selector import TIERS, resolve_options, select_video_frames  # noqa: E402
from core.transcript import assign_cues_to_frames  # noqa: E402
from core.video_reader import extract_frames_at  # noqa: E402

SEG_COLORS = [
    (214, 48, 48),
    (46, 160, 90),
    (50, 90, 210),
    (232, 190, 50),
    (190, 60, 170),
]
SEG_SECONDS = 3
SLIDES_60 = 20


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


def _img_metrics(pngs) -> list[dict]:
    """每张图的字节数与单图 token 估算（42px 一格，rows*(cols+1)+2）。"""
    rows_out = []
    for blob in pngs or []:
        im = Image.open(BytesIO(blob))
        w, h = im.size
        cols = (w + 41) // 42
        rows = (h + 41) // 42
        rows_out.append({
            "format": (im.format or "?").lower(),
            "w": w,
            "h": h,
            "bytes": len(blob),
            "tokens": rows * (cols + 1) + 2,
        })
    return rows_out


def _bench_cues(name: str) -> list:
    """给 60s 素材造一份「像 ASR 出来」的台词，用来量贴帧的成本。"""
    from core.transcript import Cue

    cues = []
    if name == "hard_cut_60s":
        for k in range(SLIDES_60):
            start = k * SEG_SECONDS + 0.4
            cues.append(Cue(start, start + 2.2, "第%d段：幻灯片切到第%d页，标题是成本优化。" % (k + 1, k + 1)))
    elif name == "static_60s":
        for k in range(6):
            start = k * 10.0 + 1.0
            cues.append(Cue(start, start + 4.0, "控制台一直停在原地，温度稳定在 %d 度，没有新的告警。" % (20 + k)))
    else:  # handheld_60s：一镜到底，每 6 秒一句
        for k in range(10):
            start = k * 6.0 + 0.5
            cues.append(Cue(start, start + 3.5, "镜头继续向右平移，第%d次经过同一张实验台。" % (k + 1)))
    return cues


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
    ap.add_argument("--strict", action="store_true", help="把 60s 度量（误切/帧数）计入失败")
    ap.add_argument("--label", default="", help="给 bench_metrics.json 加标签，便于前后对比")
    ap.add_argument("--metric-tiers", default="", help="只在这些档跑 60s 度量，默认跟 --tiers")
    ap.add_argument("--max-bytes-kb", type=int, default=0, help="强制单张图字节预算（KB），0=用配置默认 700")
    args = ap.parse_args()
    base = Path(args.dir).resolve()
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    metric_tiers = [t.strip() for t in (args.metric_tiers or args.tiers).split(",") if t.strip()]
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

    # 60s 量级度量：三段素材 × 各档（卡 26 前后对比口径）
    # 误切 = 切点不在真实边界 ±0.35s 内；静止/手持的真实边界为空
    p60 = base / "hard_cut_60s.mp4"
    slide_edges = [float(t) for t in range(SEG_SECONDS, SLIDES_60 * SEG_SECONDS, SEG_SECONDS)]
    materials = [
        ("static_60s", []),
        ("hard_cut_60s", slide_edges),
        ("handheld_60s", []),
    ]
    metrics = []
    for name, true_edges in materials:
        path = base / (name + ".mp4")
        if not path.exists():
            continue
        for tier in metric_tiers:
            t0 = time.perf_counter()
            conf60 = {"quality_tier": tier, "select_mode": "auto"}
            if args.max_bytes_kb:
                conf60["image_max_bytes"] = args.max_bytes_kb
            r = describe_video(str(path), conf=conf60)
            dt = time.perf_counter() - t0
            meta = r.get("meta") or {}
            picks = list(meta.get("picks") or [])
            times = list(meta.get("times") or [])
            imgs = _img_metrics(r.get("pngs") or [])
            cut_ts = [float(p["t"]) for p in picks if p.get("via") == "cut"]
            hit = [t for t in cut_ts if any(abs(t - e) <= 0.35 for e in true_edges)]
            false_cuts = [t for t in cut_ts if t not in hit]
            row = {
                "video": name,
                "tier": tier,
                "ok": bool(r.get("ok")),
                "elapsed_sec": round(dt, 3),
                "frames": len(times),
                "cuts": len(cut_ts),
                "hit_cuts": len(hit),
                "false_cuts": len(false_cuts),
                "false_cut_times": [round(t, 2) for t in false_cuts],
                "images": len(imgs),
                "bytes_each": [i["bytes"] for i in imgs],
                "bytes_max": max([i["bytes"] for i in imgs] or [0]),
                "bytes_total": sum(i["bytes"] for i in imgs),
                "tokens_each": [i["tokens"] for i in imgs],
                "tokens_total": sum(i["tokens"] for i in imgs),
                "canvas": ["%dx%d" % (i["w"], i["h"]) for i in imgs],
                "formats": sorted({i["format"] for i in imgs}),
            }
            if name == "static_60s" and len(times) != 2:
                row["frame_err"] = "帧数 %d != 期望 2" % len(times)
            if name == "hard_cut_60s" and true_edges and not hit:
                row["frame_err"] = "一个真实切点都没命中"
            metrics.append(row)
            if args.strict and (not row["ok"] or row["false_cuts"] or row.get("frame_err")):
                failed += 1
            if args.strict and name == "hard_cut_60s" and tier == "low" and dt > 5.0:
                failed += 1
                row["error"] = "low 档 60s 超过 5s"

    # 台词贴帧（项 4）：同一素材、同一档，比较「不贴台词」与「贴台词」的成本
    caption_rows = []
    by_key = {(m["video"], m["tier"]): m for m in metrics}
    for name, _edges in materials:
        path = base / (name + ".mp4")
        if not path.exists():
            continue
        cues = _bench_cues(name)
        for tier in metric_tiers:
            base_row = by_key.get((name, tier))
            if not base_row:
                continue
            conf60 = {"quality_tier": tier, "select_mode": "auto"}
            if args.max_bytes_kb:
                conf60["image_max_bytes"] = args.max_bytes_kb
            t0 = time.perf_counter()
            r = describe_video(str(path), conf=conf60, cues=cues)
            dt = time.perf_counter() - t0
            meta = r.get("meta") or {}
            times = list(meta.get("times") or [])
            caps = assign_cues_to_frames(cues, times)
            captioned = [c for c in caps if c]
            imgs = _img_metrics(r.get("pngs") or [])
            cap_bytes = sum(i["bytes"] for i in imgs)
            cap_tokens = sum(i["tokens"] for i in imgs)
            caption_rows.append({
                "video": name,
                "tier": tier,
                "ok": bool(r.get("ok")),
                "elapsed_sec": round(dt, 3),
                "frames": len(times),
                "captioned_frames": len(captioned),
                "caption_chars": sum(len(c) for c in captioned),
                "bytes_base": base_row["bytes_total"],
                "bytes_with_captions": cap_bytes,
                "bytes_delta": cap_bytes - base_row["bytes_total"],
                "tokens_base": base_row["tokens_total"],
                "tokens_with_captions": cap_tokens,
                "tokens_delta": cap_tokens - base_row["tokens_total"],
                "canvas": ["%dx%d" % (i["w"], i["h"]) for i in imgs],
            })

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

    text = json.dumps(
        {
            "label": args.label,
            "report": report,
            "metrics_60s": metrics,
            "captions": caption_rows,
            "mode_checks": mode_checks,
        },
        ensure_ascii=False,
        indent=2,
    )
    (base / "bench_report.json").write_text(text, encoding="utf-8")
    label = ("_" + args.label) if args.label else ""
    (base / ("bench_metrics%s.json" % label)).write_text(
        json.dumps(
            {"label": args.label, "metrics": metrics, "captions": caption_rows},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    for row in report:
        status = "PASS" if row["ok"] else "FAIL"
        print("%-8s %-6s %s %5.2fs  frames=%-2d mode=%-7s %s" % (
            row["video"], row["tier"], status, row["elapsed_sec"], row["frames"], row["mode"],
            "" if row["ok"] else " | ".join(row["errors"])))
    print("\n—— 60s 素材度量（卡 26 前后对比口径）——")
    print("%-13s %-6s %3s %5s %5s %4s %10s %10s %8s %8s %7s" % (
        "素材", "档", "帧", "切点", "误切", "图数", "最大字节", "总字节", "单图tok", "总tok", "耗时s"))
    for row in metrics:
        print("%-13s %-6s %3d %5d %5d %4d %10s %10s %8s %8s %7.2f %s" % (
            row["video"], row["tier"], row["frames"], row["cuts"], row["false_cuts"], row["images"],
            "%.1fKB" % (row["bytes_max"] / 1024.0), "%.1fKB" % (row["bytes_total"] / 1024.0),
            "/".join(str(t) for t in row["tokens_each"]) or "-", row["tokens_total"],
            row["elapsed_sec"], row.get("frame_err", "")))
    print("\n—— 台词贴帧（项 4）：同一素材、同一档，贴 / 不贴台词 ——")
    print("%-13s %-6s %3s %5s %6s %10s %10s %8s %8s" % (
        "素材", "档", "帧", "有词帧", "字数", "字节(无)", "字节(有)", "总tok(无)", "总tok(有)"))
    for row in caption_rows:
        print("%-13s %-6s %3d %5d %6d %10s %10s %8d %8d %s" % (
            row["video"], row["tier"], row["frames"], row["captioned_frames"],
            row["caption_chars"], "%.1fKB" % (row["bytes_base"] / 1024.0),
            "%.1fKB" % (row["bytes_with_captions"] / 1024.0),
            row["tokens_base"], row["tokens_with_captions"],
            "" if row["ok"] else "(失败)"))
    for row in mode_checks:
        print("%-34s %s  %s" % (row["check"], "PASS" if row["ok"] else "FAIL", row["detail"]))
    print("报告：%s" % (base / "bench_report.json"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
