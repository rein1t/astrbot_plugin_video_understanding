# -*- coding: utf-8 -*-
"""变化分选帧：把视频按「画面变了没有」挑帧，而不是等距抽。

两层：
  1. `ScenePicker` —— 纯逻辑，吃每帧的 64×36 HSV 网格，输出要保留的时间点。
     规则移植自 see-now 的 `pipeline.js`：硬切（score 阈值 + 邻帧尖峰 + 不应期）、
     积分补帧（每帧分数累加，够 4×fps×3 留一张）、长时间无变化兜底、去重。
  2. `select_video_frames` —— 跑一次 ffmpeg，把视频按 `decode_fps` 解成
     256×144/320×180/480×270 的 rgb24 流，逐帧打分；不落盘、不把整段视频
     读进内存。返回时间点列表，交给 `video_reader` 再按原分辨率抽一次。

为什么解码和抽图分两遍：
  - 打分只需要小图，第一遍用 `scale` 缩到打分尺寸，省 CPU/内存；
  - 选中帧要原分辨率，第二遍用 `select=eq(n,..)` 精确取那几帧。
  两遍都带 `-threads 1`，避免在 2C 小机器上把 AstrBot 拖死。
"""

from __future__ import annotations

import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass

from .cuts import (
    GATE_RADIUS,
    HSV_GRID_BYTES,
    bg_keep,
    bg_stats,
    guard_height_ratio,
    mc_stats,
    score_pair,
)

# ---------------------------------------------------------------- 档位预设

# 卡 15 的三档。low 是默认：省流、快，适合群聊里随手转的视频。
# `cut_abs` / `cut_min_gap` 是 low 档更保守的切点阈值（16 / 0.5s）。
TIERS: dict[str, dict] = {
    "low": {
        "decode_fps": 6,
        "scan_w": 256,
        "scan_h": 144,
        "max_frames": 6,
        "grid_columns": 3,
        "cells_per_grid": 6,
        "max_edge": 1280,
        "max_images": 1,
        "max_duration_sec": 300,
        "timeout_sec": 90,
        "integral_seconds": 3,
        "cut_abs": 16.0,
        "cut_min_gap": 0.5,
    },
    "medium": {
        "decode_fps": 8,
        "scan_w": 320,
        "scan_h": 180,
        "max_frames": 12,
        "grid_columns": 4,
        "cells_per_grid": 12,
        "max_edge": 1600,
        "max_images": 1,
        "max_duration_sec": 900,
        "timeout_sec": 180,
        "integral_seconds": 3,
        "cut_abs": 12.0,
        "cut_min_gap": 0.4,
    },
    "high": {
        "decode_fps": 12,
        "scan_w": 480,
        "scan_h": 270,
        "max_frames": 24,
        "grid_columns": 4,
        "cells_per_grid": 12,
        "max_edge": 1920,
        "max_images": 2,
        "max_duration_sec": 1800,
        "timeout_sec": 240,
        "integral_seconds": 3,
        "cut_abs": 12.0,
        "cut_min_gap": 0.4,
    },
}

# 固定参数（see-now 默认值；暂不做成配置，避免面板上堆一堆没人懂的旋钮）
CUT_SPIKE = 2.5
INTEGRAL_SECONDS = 3.0
INTEGRAL_PER_SEC = 4.0  # 每秒积 4 分（REF_SCORE）
MARK_MIN_GAP = 0.5
SILENT_FLOOR_SEC = 20.0
DUP_MIN = 8.0

# 运动补偿 / 背景守卫（数值与 see-now 默认值一致）
CUT_MC_ABS = 60.0  # 变化格占比 ≥60 才够「换镜头」
CUT_MC_MIN_SCORE = 6.0  # 分数太低不值得跑邻域匹配
CUT_SPIKE_MC_ABS = 20.0  # 尖峰旁路也要有一点运动补偿证据
CUT_BG_ABS = 100.0  # 背景变化 ≥100（满格）视为前景离开
CUT_BG_MAX_SCORE = 60.0  # 只有低中分才做前景守卫
CUT_BG_MIN_CELLS = 128  # 稳定格太少，没有可信背景
CUT_BG_MAX_CHANGED = 600  # 变化格太多 = 整屏变了，不像手挡
CUT_BG_MAX_SPAN_Y = 0.85  # 变化纵向跨度 / 有效画面高度
CUT_FUTURE_DELAY = 0.5  # 候选点等 0.5s 看后续帧
CUT_FUTURE_MIN_SCORE = 60.0  # 只有高分候选才值得等
CUT_FUTURE_KEEP = 100.0  # 改掉的背景格仍偏离 ≥100 → 前景没走
CUT_FUTURE_MIN_CHANGED = 64
CUT_FUTURE_REF_WINDOW = 8  # 背景模型最多用 8 帧历史

SELECT_MODES = ("auto", "uniform", "scene")
TIER_NAMES = ("low", "medium", "high")

_MAX_FRAMES_CAP = 48
_MAX_IMAGES_CAP = 4


def _int_conf(conf: dict, key: str, default: int = 0) -> int:
    try:
        return int(conf.get(key, default) or 0)
    except (TypeError, ValueError):
        return default


def resolve_options(conf: dict | None) -> dict:
    """把面板配置解析成一份「最终生效」的参数字典。

    约定：
      - `quality_tier` 选档位，档位给出一组默认值；
      - 单值配置填 0 表示「跟随档位」，正数表示覆盖；
      - 格数/列数/单边填 -1 表示跟随档位，0 表示「不拆图 / 自动 / 原图」。
    """
    conf = dict(conf or {})
    tier_name = str(conf.get("quality_tier") or "low").strip().lower()
    if tier_name not in TIERS:
        tier_name = "low"
    tier = dict(TIERS[tier_name])

    mode = str(conf.get("select_mode") or "auto").strip().lower()
    if mode not in SELECT_MODES:
        mode = "auto"

    def follow(conf_key: str, tier_key: str, lo: int, hi: int) -> int:
        v = _int_conf(conf, conf_key, 0)
        if v <= 0:
            return int(tier[tier_key])
        return max(lo, min(hi, v))

    def follow_or_zero(conf_key: str, tier_key: str, lo: int, hi: int) -> int:
        """0 是合法值（不拆图/自动/原图），-1 才是跟随档位。"""
        v = _int_conf(conf, conf_key, -1)
        if v < 0:
            return int(tier[tier_key])
        return max(lo, min(hi, v))

    decode_fps = follow("decode_fps", "decode_fps", 1, 15)
    max_frames = follow("video_max_frames", "max_frames", 1, _MAX_FRAMES_CAP)
    cut_abs = follow("cut_abs", "cut_abs", 1, 40)
    integral_seconds = follow("integral_seconds", "integral_seconds", 1, 10)
    max_images = follow("max_images", "max_images", 1, _MAX_IMAGES_CAP)
    max_duration = follow("video_max_duration_sec", "max_duration_sec", 10, 7200)
    timeout_sec = follow("video_timeout_sec", "timeout_sec", 10, 600)

    gap_ms = _int_conf(conf, "cut_min_gap_ms", 0)
    if gap_ms <= 0:
        cut_min_gap = float(tier["cut_min_gap"])
    else:
        cut_min_gap = max(0.0, min(3.0, gap_ms / 1000.0))

    sec_per_frame = conf.get("video_sec_per_frame", 4.0)
    try:
        sec_per_frame = float(sec_per_frame)
    except (TypeError, ValueError):
        sec_per_frame = 4.0
    if sec_per_frame <= 0:
        sec_per_frame = 4.0

    grid_columns = follow_or_zero("video_grid_columns", "grid_columns", 0, 8)
    cells_per_grid = follow_or_zero("video_cells_per_grid", "cells_per_grid", 0, 24)
    max_edge = follow_or_zero("image_max_edge", "max_edge", 0, 4096)
    # 装不进宫格的帧不抽：一张图 N 格 × 最多 M 张就是总容量。
    if cells_per_grid > 0:
        max_frames = max(2, min(max_frames, cells_per_grid * max_images))

    return {
        "tier": tier_name,
        "select_mode": mode,
        "decode_fps": decode_fps,
        "scan_w": int(tier["scan_w"]),
        "scan_h": int(tier["scan_h"]),
        "max_frames": max_frames,
        "grid_columns": grid_columns,
        "cells_per_grid": cells_per_grid,
        "max_edge": max_edge,
        "max_images": max_images,
        "max_duration_sec": max_duration,
        "timeout_sec": timeout_sec,
        "cut_abs": float(cut_abs),
        "cut_min_gap": cut_min_gap,
        "integral_seconds": float(integral_seconds),
        "sec_per_frame": sec_per_frame,
        "show_labels": bool(conf.get("show_labels", True)),
        "ffmpeg_path": str(conf.get("ffmpeg_path") or ""),
        # 单张图字节预算（KB）。0 关闭；默认 700KB，只影响编码，不改帧数。
        "image_max_bytes": max(200, min(2000, _int_conf(conf, "image_max_bytes", 700))),
    }


# ---------------------------------------------------------------- 选帧状态机


@dataclass
class _Entry:
    t: float
    score: float | None  # 与上一帧的分数；首帧 None
    prev_score: float  # 再上一帧的分数（没有则 0）
    hsv: bytes
    prev_hsv: bytes | None = None
    mc: float = 0.0  # 邻域匹配后仍变化的格子占比 ×255
    span_y: float = 0.0  # 变化格的纵向跨度（占画面高度）
    bg: dict | None = None  # 稳定背景模型（bg_stats 结果）
    guard_y: float = 1.0  # 有效画面高度占比（扣黑边）
    hist: tuple[bytes, ...] = ()  # 本帧之前的历史帧（用于识别「闪一下又回来」）


def _gone(result: dict) -> bool:
    """bgKeep 的判定：改掉的背景格足够多，且到未来帧基本都回来了。"""
    if not result or result.get("changed", 0) < CUT_FUTURE_MIN_CHANGED:
        return False
    score = result.get("score")
    return score is not None and score < CUT_FUTURE_KEEP


class ScenePicker:
    """按 see-now 的规则决定「这一帧要不要留」。

    用法：
        p = ScenePicker(fps=6, cut_abs=16, cut_min_gap=0.5, max_frames=6)
        for i, hsv in enumerate(frames):
            p.push(i / fps, hsv)
        picks = p.finish()
    """

    def __init__(
        self,
        *,
        fps: float,
        cut_abs: float,
        cut_min_gap: float,
        max_frames: int,
        integral_seconds: float = INTEGRAL_SECONDS,
        silent_floor_sec: float = SILENT_FLOOR_SEC,
        dup_min: float = DUP_MIN,
        mode: str = "auto",
    ) -> None:
        self.fps = max(0.1, float(fps))
        self.cut_abs = float(cut_abs)
        self.cut_min_gap = max(0.0, float(cut_min_gap))
        self.max_frames = max(1, int(max_frames))
        self.integral_need = INTEGRAL_PER_SEC * self.fps * float(integral_seconds)
        self.silent_floor_sec = max(1.0, float(silent_floor_sec))
        self.dup_min = float(dup_min)
        self.mode = mode if mode in ("auto", "scene") else "auto"

        self.picks: list[dict] = []
        self.acc = 0.0
        self.decoded = 0
        self.cuts = 0
        self.marks = 0
        self.floors = 0
        self.dups = 0
        self.fills = 0

        self._pending: deque[_Entry] = deque()
        self._prev_hsv: bytes | None = None
        self._prev_score: float | None = None
        self._last_kept_hsv: bytes | None = None
        self._last_hsv: bytes | None = None
        self._last_t = 0.0
        self._last_cut = -1e9
        self._last_bound = 0.0
        self._started = False
        self._history: deque[bytes] = deque(maxlen=CUT_FUTURE_REF_WINDOW)

    # -- 对外 ---------------------------------------------------------
    def push(self, t: float, hsv: bytes) -> None:
        if len(hsv) < HSV_GRID_BYTES:
            raise ValueError("HSV 网格长度不足：%d" % len(hsv))
        self.decoded += 1
        self._last_t = float(t)
        self._last_hsv = hsv
        if not self._started:
            self._started = True
            self._prev_hsv = hsv
            self._prev_score = None
            self._history.append(hsv)
            self._keep(_Entry(float(t), None, 0.0, hsv), "start")
            return

        score = score_pair(self._prev_hsv, hsv)  # type: ignore[arg-type]
        prev_score = float(self._prev_score or 0.0)
        entry = _Entry(
            float(t), score, prev_score, hsv, prev_hsv=self._prev_hsv,
            hist=tuple(self._history),
        )
        self._attach_stats(entry)
        self._history.append(hsv)
        self._pending.append(entry)
        # 延迟一帧判定：切点尖峰要拿「后一帧」的分数做比较；
        # 高分候选还要再等 0.5s，用后续帧确认不是「手挡了一下」。
        while len(self._pending) >= 2:
            e = self._pending[0]
            fut = None
            if self._needs_future(e):
                fut = self._find_future(e)
                if fut is None:
                    break
            self._pending.popleft()
            self._decide(e, self._pending[0].score, fut)
        self._prev_hsv = hsv
        self._prev_score = score

    def finish(self) -> list[dict]:
        while self._pending:
            e = self._pending.popleft()
            nxt = self._pending[0].score if self._pending else None
            fut = self._find_future(e) if self._needs_future(e) else None
            self._decide(e, nxt, fut)
        # scene 模式承诺「只保留硬切点」，连尾帧也不补。
        if self.mode != "scene":
            self._add_tail()
        self._trim()
        if self.mode != "scene":
            self._fill_gap()
        return list(self.picks)

    # -- 判定辅助 -----------------------------------------------------
    def _attach_stats(self, e: _Entry) -> None:
        s = float(e.score or 0.0)
        if s < CUT_MC_MIN_SCORE:
            return
        mc = mc_stats(e.prev_hsv, e.hsv, radius=GATE_RADIUS)  # type: ignore[arg-type]
        e.mc = float(mc["score"])
        e.span_y = float(mc["span_y"])
        if len(self._history) < CUT_FUTURE_REF_WINDOW:
            return
        e.bg = bg_stats(list(self._history), e.hsv)
        if s < CUT_BG_MAX_SCORE:
            e.guard_y = guard_height_ratio(e.hsv)

    def _needs_future(self, e: _Entry) -> bool:
        return float(e.score or 0.0) >= CUT_FUTURE_MIN_SCORE and e.bg is not None

    def _find_future(self, e: _Entry) -> "_Entry | None":
        for x in self._pending:
            if x.t - e.t >= CUT_FUTURE_DELAY - 1e-9:
                return x
        return None

    def _future_fg(self, e: _Entry, fut: "_Entry | None") -> bool:
        """候选帧之后 0.5s，被改掉的背景格还没回来 → 只是前景（手）离开画面。"""
        if fut is None or not e.bg or not e.bg.get("model"):
            return False
        model = e.bg["model"]
        if _gone(bg_keep(model, e.hsv, fut.hsv)):
            return True
        if e.prev_hsv is not None and _gone(bg_keep(model, e.prev_hsv, e.hsv)):
            return True
        return False

    def _fg_motion(self, e: _Entry) -> bool:
        """低中分 + 小面积变化 + 纵向跨度有限 → 判手/物体遮挡，不切。"""
        s = float(e.score or 0.0)
        if s >= CUT_BG_MAX_SCORE or not e.bg:
            return False
        bg_score = e.bg.get("score")
        if bg_score is None or not (0 < bg_score < CUT_BG_ABS):
            return False
        if e.bg.get("stable", 0) < CUT_BG_MIN_CELLS:
            return False
        if e.bg.get("changed", 0) > CUT_BG_MAX_CHANGED:
            return False
        if e.guard_y < 0.25:
            return False
        if e.span_y / max(1e-6, e.guard_y) >= CUT_BG_MAX_SPAN_Y:
            return False
        return True

    def _returns_to_recent_scene(self, e: _Entry) -> bool:
        """候选帧和 0.5s 前的画面几乎一样 → 这是「闪了一下又回来」，不是新场景。

        mc 只看「邻域里找不找得到对应」，闪光帧的前后两条边都很像换镜头；
        真实的硬切之后不会回到刚才那张画面，靠这条把回边挡掉。
        """
        return any(score_pair(h, e.hsv) < self.dup_min for h in e.hist)

    def _decide(self, e: _Entry, next_score: float | None, future: "_Entry | None" = None) -> None:
        s = float(e.score or 0.0)
        px = float(e.prev_score or 0.0)
        nx = float(next_score) if next_score is not None else None

        # 尖峰：本帧变化明显大于前后两帧。nx 为空说明是最后一帧，按尖峰处理。
        spike = nx is None or (s > CUT_SPIKE * max(1.0, px, nx))
        mc_cut = s >= CUT_MC_MIN_SCORE and e.mc >= CUT_MC_ABS
        spike_cut = s >= self.cut_abs and spike and e.mc >= CUT_SPIKE_MC_ABS
        if (mc_cut or spike_cut) and self._returns_to_recent_scene(e):
            # 闪一下又回到刚才那张画面：前后两条边都不算换镜头
            mc_cut = spike_cut = False
        if mc_cut or spike_cut:
            blocked = self._fg_motion(e) or self._future_fg(e, future)
            if not blocked and (e.t - self._last_cut) >= self.cut_min_gap:
                self._last_cut = e.t
                self.acc = 0.0
                self._keep(e, "cut")
                return

        if self.mode == "scene":
            # 场景模式只认硬切，不靠积分补帧
            return

        self.acc += s
        if self.acc >= self.integral_need and (e.t - self._last_bound) >= MARK_MIN_GAP:
            if self._keep(e, "mark"):
                self.acc = 0.0
            return

        if (e.t - self._last_bound) >= self.silent_floor_sec:
            self._keep(e, "floor")

    def _keep(self, e: _Entry, via: str) -> bool:
        # 硬切永远保留；mark / floor / end 要跟上一张留下的画面比，太像就跳过。
        # 注意：see-now 原版 floor 不走去重，这里故意改了 —— 否则 60s 静止片
        # 每 20s 会重复一张同一画面，违反「静止段不重复出帧」。
        if via != "cut" and self._last_kept_hsv is not None:
            if score_pair(self._last_kept_hsv, e.hsv) < self.dup_min:
                self.dups += 1
                if via == "floor":
                    # 跳过也要推进 last_bound，否则之后每一帧都会重试
                    self._last_bound = e.t
                return False
        if self.picks and abs(self.picks[-1]["t"] - e.t) < 1e-6:
            return False
        self.picks.append({"t": round(float(e.t), 3), "via": via})
        self._last_kept_hsv = e.hsv
        self._last_bound = e.t
        if via == "cut":
            self.cuts += 1
        elif via == "mark":
            self.marks += 1
        elif via == "floor":
            self.floors += 1
        return True

    def _add_tail(self) -> None:
        """补尾帧。

        静止片只留首帧时，必须补一张尾帧（卡 15 明确要求「首帧 + 尾帧」）；
        硬切片最后一刀如果已经是同色尾段，就不补，免得浪费一格。
        """
        if self._last_hsv is None:
            return
        if not self.picks:
            self.picks.append({"t": round(self._last_t, 3), "via": "end"})
            return
        last_pick_t = float(self.picks[-1]["t"])
        gap = self._last_t - last_pick_t
        if gap < max(0.5, 2.0 / self.fps):
            return
        if len(self.picks) <= 1:
            self.picks.append({"t": round(self._last_t, 3), "via": "end"})
            return
        if self._last_kept_hsv is not None:
            if score_pair(self._last_kept_hsv, self._last_hsv) >= self.dup_min:
                self.picks.append({"t": round(self._last_t, 3), "via": "end"})

    def _trim(self) -> None:
        """按预算裁帧：首帧、尾帧、硬切优先，积分/兜底帧填剩下的位置。"""
        if len(self.picks) <= self.max_frames:
            return
        picks = self.picks
        start = picks[0] if picks and picks[0]["via"] == "start" else None
        end = picks[-1] if picks and picks[-1]["via"] == "end" else None
        cuts = [p for p in picks if p["via"] == "cut"]
        others = [p for p in picks if p["via"] in ("mark", "floor")]

        must: list[dict] = []
        if start is not None:
            must.append(start)
        if end is not None and end not in must:
            must.append(end)
        slots = self.max_frames - len(must)
        chosen: list[dict] = list(must)
        if slots > 0:
            if len(cuts) <= slots:
                chosen.extend(cuts)
                rest = slots - len(cuts)
                if rest > 0:
                    chosen.extend(_evenly(others, rest))
            else:
                chosen.extend(_evenly(cuts, slots))
        chosen.sort(key=lambda p: p["t"])
        # 按时间戳去重，防止 start/end 与切点重合
        deduped: list[dict] = []
        for p in chosen:
            if deduped and abs(deduped[-1]["t"] - p["t"]) < 1e-6:
                continue
            deduped.append(p)
        self.picks = deduped[: self.max_frames]

    def _fill_gap(self) -> None:
        """预算没用满时，在最大时间空档补一帧。

        短场景（比如 14s 里塞 4 个梗）容易卡在切点阈值以下：既没有硬切，
        积分又差一点到阈值，最后整段没人看。这里只在「变化稀疏」的片子里
        补一帧中点，避免硬切密集的片子把同一段画面重复展示。
        """
        if self.mode == "scene":
            return
        if len(self.picks) >= self.max_frames:
            return
        # 只有首尾两帧的短片不补：信息量已经够，补中间容易和两端重复。
        if len(self.picks) < 3:
            return
        if self.decoded < 3:
            return
        # 静止片：大部分帧都被去重挡掉，补帧只会得到同一张图。
        if self.dups > self.decoded * 0.5:
            return
        # 硬切密集：切点之间再补，基本是同一段画面。
        if self.cuts >= 2:
            return
        picks = sorted(self.picks, key=lambda p: float(p["t"]))
        if len(picks) < 2:
            return

        min_side = max(0.5, 2.0 / self.fps)
        best_gap = 0.0
        best_t: float | None = None
        for a, b in zip(picks, picks[1:]):
            ta = float(a["t"])
            tb = float(b["t"])
            gap = tb - ta
            if gap <= 2.0 * min_side:
                continue
            mid = (ta + tb) / 2.0
            if mid - ta < min_side or tb - mid < min_side:
                continue
            if gap > best_gap:
                best_gap = gap
                best_t = mid
        if best_t is None:
            return
        t = round(best_t, 3)
        if any(abs(float(p["t"]) - t) < 1e-6 for p in picks):
            return
        self.picks.append({"t": t, "via": "fill"})
        self.picks.sort(key=lambda p: float(p["t"]))
        self.fills += 1

    # -- 统计 ---------------------------------------------------------
    def stats(self) -> dict:
        return {
            "decoded": self.decoded,
            "cuts": self.cuts,
            "marks": self.marks,
            "floors": self.floors,
            "dups": self.dups,
            "fills": self.fills,
            "frames": len(self.picks),
        }


def _evenly(items: list[dict], n: int) -> list[dict]:
    """从 items 里均匀取 n 个（含首尾），n<=0 返回空。"""
    if n <= 0 or not items:
        return []
    if n >= len(items):
        return list(items)
    if n == 1:
        return [items[0]]
    out: list[dict] = []
    last = len(items) - 1
    for i in range(n):
        idx = int(round(i * last / (n - 1)))
        if not out or out[-1] is not items[idx]:
            out.append(items[idx])
    return out


# ---------------------------------------------------------------- 解码与选帧


def _uniform_times(duration: float, n: int, sec_per_frame: float) -> list[float]:
    if duration <= 0:
        return []
    n = max(1, min(int(n), _MAX_FRAMES_CAP))
    if sec_per_frame and sec_per_frame > 0:
        n = min(n, max(2, int(duration / sec_per_frame) + 1))
    if n <= 1:
        return [0.0]
    return [round(i * duration / n, 3) for i in range(n)]


def _read_exact(stream, n: int, deadline: float) -> bytes | None:
    """从管道读满 n 字节；EOF 返回 None，超时抛 TimeoutError。"""
    chunks: list[bytes] = []
    got = 0
    while got < n:
        if time.monotonic() > deadline:
            raise TimeoutError
        chunk = stream.read(n - got)
        if not chunk:
            return None
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def select_video_frames(path: str, opts: dict, *, probe: dict | None = None) -> dict:
    """跑第一遍解码 + 打分，返回要保留的时间点。

    Args:
        path: 视频路径。
        opts: `resolve_options()` 的结果。
        probe: 可选的 `probe_media()` 结果，省一次探测。

    Returns:
        {ok, times, duration_sec, width, height, vcodec, mode, reason, stats}
    """
    from . import ffmpeg_path as ff

    t0 = time.monotonic()
    exe = ff.resolve_ffmpeg(opts.get("ffmpeg_path") or "")
    if not exe:
        return {"ok": False, "times": [], "reason": "ffmpeg 未找到", "mode": "none"}

    info = dict(probe or ff.probe_media(path, timeout=min(20.0, float(opts["timeout_sec"]))))
    duration = float(info.get("duration_sec") or 0.0)
    mode = str(opts.get("select_mode") or "auto")
    max_duration = float(opts.get("max_duration_sec") or 0)
    max_frames = int(opts.get("max_frames") or 12)

    # 等距模式 / 超时长：都走等距，最多 12 帧（卡 15 的降级约定）
    if mode == "uniform" or (max_duration > 0 and duration > max_duration):
        n = min(12, max_frames)
        times = _uniform_times(duration, n, float(opts.get("sec_per_frame") or 4.0))
        reason = ""
        if mode != "uniform" and max_duration > 0 and duration > max_duration:
            reason = "视频超过 %d 秒，已降级为等距抽帧（仅抽帧、未做变化分选帧）" % int(max_duration)
        return {
            "ok": True,
            "times": times,
            "duration_sec": duration,
            "width": int(info.get("width") or 0),
            "height": int(info.get("height") or 0),
            "vcodec": info.get("vcodec"),
            "mode": "uniform",
            "reason": reason,
            "stats": {"decoded": 0, "cuts": 0, "marks": 0, "floors": 0, "dups": 0, "fills": 0, "frames": len(times)},
        }

    if duration <= 0:
        return {"ok": False, "times": [], "reason": "读不出视频时长", "mode": mode}

    fps = float(opts["decode_fps"])
    sw = int(opts["scan_w"])
    sh = int(opts["scan_h"])
    frame_bytes = sw * sh * 3
    timeout = float(opts["timeout_sec"])

    cmd = [
        exe,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-i",
        path,
        "-an",
        "-sn",
        "-vf",
        "fps=%s,scale=%d:%d:flags=bilinear" % (fps, sw, sh),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]

    timed_out = {"hit": False}

    def _kill() -> None:
        timed_out["hit"] = True
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=frame_bytes * 2,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "times": [], "reason": "ffmpeg 启动失败：%s" % exc, "mode": mode}

    timer = threading.Timer(timeout, _kill)
    timer.daemon = True
    timer.start()
    picker = ScenePicker(
        fps=fps,
        cut_abs=float(opts["cut_abs"]),
        cut_min_gap=float(opts["cut_min_gap"]),
        max_frames=max_frames,
        integral_seconds=float(opts["integral_seconds"]),
        mode=mode,
    )
    deadline = time.monotonic() + timeout
    err_text = ""
    try:
        while True:
            buf = _read_exact(proc.stdout, frame_bytes, deadline)
            if buf is None:
                break
            from .cuts import frame_hsv

            hsv = frame_hsv(buf, sw, sh)
            idx = picker.decoded
            picker.push(idx / fps, hsv)
        picks = picker.finish()
        try:
            code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = -9
        if proc.stderr is not None:
            err_text = proc.stderr.read().decode("utf-8", "replace")[-1500:]
    except TimeoutError:
        timed_out["hit"] = True
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": False,
            "times": [],
            "reason": "打分解码超时（%ds）" % int(timeout),
            "mode": mode,
        }
    except Exception as exc:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "times": [], "reason": "打分解码失败：%s" % exc, "mode": mode}
    finally:
        timer.cancel()
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:  # noqa: BLE001
            pass

    if timed_out["hit"]:
        return {"ok": False, "times": [], "reason": "打分解码超时（%ds）" % int(timeout), "mode": mode}
    if picker.decoded == 0:
        return {
            "ok": False,
            "times": [],
            "reason": "没有解出任何帧" + (("：" + err_text.strip()) if err_text.strip() else ""),
            "mode": mode,
        }

    stats = picker.stats()
    stats["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    times = [float(p["t"]) for p in picks]
    return {
        "ok": True,
        "times": times,
        "picks": picks,
        "duration_sec": duration,
        "width": int(info.get("width") or 0),
        "height": int(info.get("height") or 0),
        "vcodec": info.get("vcodec"),
        "mode": mode,
        "reason": "",
        "stats": stats,
    }
