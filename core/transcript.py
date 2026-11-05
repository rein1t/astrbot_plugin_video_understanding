# -*- coding: utf-8 -*-
"""视频文字增强：B 站字幕 + 音频转写（ASR）。

设计目标只有一个：给模型多一段「视频里说了什么」的文字，帮它理解画面。
所以这里的每个入口都允许失败 —— 字幕拿不到、ASR 没配、ffmpeg 抽不出音轨，
一律返回 None / 空串，调用方只记日志，绝不挡抽帧和看图。

三条文字来源的优先级（由 main.py 组合）：
  1. B 站 CC / AI 字幕（需要 bili_cookies 里有 SESSDATA）；
  2. AstrBot 内置 STT provider（主人在面板配好即用，插件不持 key）；
  3. 回退：本地 HTTP ASR（OpenAI /audio/transcriptions 或 whisper.cpp 风格）
     或 B 站必剪（BCut，免 key）。

B 站字幕接口字段参考了 MIT 许可的 astrbot_plugin_parser（Zhalslar）与
bcut-asr（SocialSisterYi）的公开协议说明；本文件是独立实现，没有拷贝代码。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin

import httpx

from . import bili, http
from .site_types import SiteVideo

logger = logging.getLogger(__name__)

# 字幕 / 转写缓存的目录名与保留天数（与 link_cache 同级）。
CACHE_DIR_NAME = "transcripts"
CACHE_DAYS = 7
CACHE_VERSION = 1

# B 站字幕接口。
_PLAYER_V2 = "https://api.bilibili.com/x/player/v2"
_REFERER = "https://www.bilibili.com/"

# 必剪（BCut）云端 ASR：匿名可用，按分片上传，轮询任务结果。
_BCUT_BASE = "https://member.bilibili.com/x/bcut/rubick-interface"
_BCUT_CREATE = _BCUT_BASE + "/resource/create"
_BCUT_COMPLETE = _BCUT_BASE + "/resource/create/complete"
_BCUT_TASK = _BCUT_BASE + "/task"
_BCUT_RESULT = _BCUT_BASE + "/task/result"
# 实测（2026-11-05）：建任务/上传用 model_id="8"，查询结果必须用 model_id=7。
_BCUT_UPLOAD_MODEL = "8"
_BCUT_QUERY_MODEL = 7

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


class TranscriptError(Exception):
    """文字增强失败，消息只进日志，不展示给用户。"""


@dataclass
class Cue:
    """一句带时间的文字。"""

    start: float
    end: float
    text: str


@dataclass
class ASRResult:
    """一次 ASR 的结果。"""

    text: str
    provider: str
    cues: list[Cue] = field(default_factory=list)
    detail: str = ""


@dataclass
class SubtitleResult:
    """一条 B 站字幕轨。"""

    text: str
    lang: str
    cues: list[Cue] = field(default_factory=list)
    ai: bool = False


# ----------------------------------------------------------------------
# 文本清洗与时间轴
# ----------------------------------------------------------------------
def clean_inline(text: str) -> str:
    """把换行/连续空白压成单个空格。"""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def fmt_ts(seconds: float) -> str:
    total = max(0, int(seconds or 0))
    return "%02d:%02d" % (total // 60, total % 60)


def _join_words(left: str, right: str) -> str:
    """中文直接拼，英文/数字之间补一个空格。"""
    if not left:
        return right
    if not right:
        return left
    if _CJK_RE.search(left[-1:]) or _CJK_RE.search(right[:1]):
        return left + right
    return left + " " + right


def format_cues(cues: list[Cue], max_chars: int = 2000) -> str:
    """把逐句字幕压成「[mm:ss] 一段话」，按字数预算截断。

    原始字幕通常 0.5~2 秒一句，直接逐句输出会占满预算且时间戳碎得没法读。
    这里按「间隔 > 2 秒」或「一段满 80 字」断行，时间戳取该段第一句。
    """
    limit = max(200, int(max_chars or 2000))
    lines: list[str] = []
    buf = ""
    buf_start = 0.0
    last_end = 0.0

    def flush() -> None:
        nonlocal buf, buf_start
        if buf.strip():
            lines.append("[%s] %s" % (fmt_ts(buf_start), buf.strip()))
        buf = ""

    for cue in cues:
        text = clean_inline(cue.text)
        if not text:
            continue
        start = max(0.0, float(cue.start or 0))
        end = max(start, float(cue.end or start))
        if not buf:
            buf_start = start
        elif start - last_end > 2.0 or len(buf) + len(text) > 80:
            flush()
            buf_start = start
        buf = _join_words(buf, text)
        last_end = end
    flush()

    out: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > limit:
            if out:
                out.append("…（字幕已截断）")
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


def format_plain(text: str, max_chars: int = 2000) -> str:
    """没有时间轴时，把整段文字按预算截断。"""
    limit = max(200, int(max_chars or 2000))
    body = clean_inline(text)
    if len(body) <= limit:
        return body
    return body[: max(0, limit - 1)] + "…"


def format_bili_info(site: SiteVideo, max_desc: int = 400) -> str:
    """B 站标题 / UP / 时长 / 简介。没有可用字段时返回空串。"""
    title = clean_inline(site.title)
    if not title:
        return ""
    desc = clean_inline(site.desc)
    if len(desc) > max_desc:
        desc = desc[: max(0, max_desc - 1)] + "…"
    lines = ["【B站视频信息】", "标题：%s" % title]
    if site.author:
        lines.append("UP主：%s" % site.author)
    if site.duration:
        lines.append("时长：%s" % fmt_ts(site.duration))
    if site.pages and site.pages > 1:
        lines.append("分P：第 %d/%d P" % (site.page, site.pages))
    lines.append("简介：%s" % (desc or "（无简介）"))
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 缓存
# ----------------------------------------------------------------------
def cache_base_key(site: SiteVideo | None, path: str) -> str:
    """稳定标识：B 站按 bvid+分P，本地文件按 路径+大小+mtime。

    不用视频内容 hash：大文件读一遍太慢，而路径+大小+mtime 已经足够
    区分「同一个文件的同一次内容」。文件被替换后 mtime 变了，缓存自然失效。
    """
    if site is not None and (site.bvid or site.aid):
        return "bili-%s-p%d" % (site.bvid or ("av%s" % site.aid), int(site.page or 1))
    try:
        st = os.stat(path)
        raw = "%s|%d|%d" % (os.path.abspath(path), int(st.st_size), int(st.st_mtime))
    except OSError:
        raw = os.path.abspath(path)
    return "file-" + hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:20]


def load_cache(cache_dir: Path, key: str) -> dict | None:
    """读一条缓存；超过 7 天或格式不对都当没有。"""
    path = Path(cache_dir) / (key + ".json")
    try:
        if time.time() - path.stat().st_mtime > CACHE_DAYS * 86400:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        return None
    return data


def save_cache(cache_dir: Path, key: str, payload: dict) -> None:
    """原子写缓存；失败只记 debug，不影响主流程。"""
    try:
        root = Path(cache_dir)
        root.mkdir(parents=True, exist_ok=True)
        data = dict(payload)
        data["version"] = CACHE_VERSION
        data["created"] = time.time()
        tmp = root / (key + ".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, root / (key + ".json"))
    except OSError:
        pass


def cleanup_cache(cache_dir: Path, days: int = CACHE_DAYS) -> int:
    """清掉过期缓存，返回删除条数。"""
    cutoff = time.time() - max(1, days) * 86400
    removed = 0
    try:
        for item in Path(cache_dir).iterdir():
            if not item.is_file() or item.suffix not in (".json", ".tmp"):
                continue
            try:
                if item.stat().st_mtime < cutoff:
                    item.unlink()
                    removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed


# ----------------------------------------------------------------------
# B 站字幕
# ----------------------------------------------------------------------
def _track_rank(track: dict) -> tuple:
    """选轨：简体/中文优先，AI 中文字幕次之，再次其他。"""
    lan = str(track.get("lan") or "").lower()
    if lan in ("zh-hans", "zh-cn", "zh"):
        return (0 if lan == "zh-hans" else 1, 0 if not track.get("ai_type") else 1)
    if lan.startswith("ai-zh"):
        return (2, 0)
    if lan.startswith("zh"):
        return (3, 0)
    if lan.startswith("ai-"):
        return (4, 0)
    return (5, 0)


def _track_url(track: dict) -> str:
    url = str(track.get("subtitle_url") or "").strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://"):
        return "https://" + url[len("http://"):]
    if url.startswith("https://"):
        return url
    return urljoin(_REFERER, url) if url else ""


def normalize_cookie_text(text: str) -> str:
    """允许只粘贴 SESSDATA 的值：没有 ``=`` / ``;`` 时自动补键名。"""
    value = (text or "").strip()
    if value and "=" not in value and ";" not in value and len(value) >= 20:
        return "SESSDATA=" + value
    return value


def cues_fit_duration(
    site: SiteVideo,
    cues: list[Cue],
    *,
    ratio: float = 1.5,
    slack: float = 30.0,
) -> bool:
    """字幕时间轴是否与视频时长匹配。

    实测（2026-11-05）：B 站 player/v2 偶发串轨，107 秒的视频返回了另一条
    1225 秒的手机评测字幕。只用 URL/轨道名看不出来，按末尾时间点能识别。
    """
    if not cues:
        return True
    try:
        duration = float(site.duration or 0)
    except (TypeError, ValueError):
        return True
    if duration <= 0:
        return True
    try:
        end = max(float(c.end) for c in cues)
    except (TypeError, ValueError):
        return True
    return end <= duration * ratio + slack


def _subtitle_cues(body: list) -> list[Cue]:
    cues: list[Cue] = []
    for row in body or []:
        if not isinstance(row, dict):
            continue
        text = clean_inline(row.get("content") or row.get("text") or "")
        if not text:
            continue
        try:
            start = float(row.get("from", row.get("start", 0)) or 0)
            end = float(row.get("to", row.get("end", start)) or start)
        except (TypeError, ValueError):
            start, end = 0.0, 0.0
        cues.append(Cue(start, end, text))
    return cues


async def _fetch_bili_subtitle_once(
    site: SiteVideo,
    cookies_text: str,
    *,
    timeout: float = 15.0,
) -> SubtitleResult | None:
    """取一条 B 站字幕；没有登录 cookie、没有字幕轨都返回 None。

    实测：不带 SESSDATA 时 player/v2 也返回 code 0，但 subtitles 恒为空，
    所以这里先看 cookie，省一次无意义的网络请求。
    """
    cookies = http.parse_cookies(normalize_cookie_text(cookies_text))
    if not cookies.get("SESSDATA"):
        return None
    if not site.cid:
        return None
    params: dict = {"cid": int(site.cid)}
    # 实测（2026-11-05）：只带 bvid+cid 时字幕轨时常为空，补上 aid 才稳定返回
    # （同一个 cid，带 aid 能拿到 ai-zh，不带就是 []）。bvid 仍一起带上。
    if site.aid:
        params["aid"] = site.aid
    if site.bvid:
        params["bvid"] = site.bvid
    elif not site.aid:
        return None
    headers = {"User-Agent": http.DESKTOP_UA, "Referer": _REFERER}
    async with http.client(headers=headers, cookies=cookies, timeout=timeout) as cli:
        try:
            await bili._ensure_buvid(cli)  # noqa: SLF001 - 同包内部复用
        except Exception:  # noqa: BLE001
            pass
        # 实测（2026-11-05）：同一个视频、同一份 cookie，player/v2 会间歇性
        # 返回空 subtitles（约 1/3 概率），重试一两次就能拿到。这里最多试 3 次。
        tracks: list[dict] = []
        info: dict = {}
        for attempt in range(3):
            try:
                info = await http.get_json(
                    cli, _PLAYER_V2, params=params, headers={"Referer": _REFERER}
                )
            except Exception as exc:  # noqa: BLE001
                raise TranscriptError("字幕接口请求失败：%s" % exc) from exc
            if info.get("code") != 0:
                raise TranscriptError(
                    "字幕接口返回 %s：%s"
                    % (info.get("code"), info.get("message") or "")
                )
            subtitle = (info.get("data") or {}).get("subtitle") or {}
            tracks = [
                t for t in (subtitle.get("subtitles") or [])
                if isinstance(t, dict) and _track_url(t)
            ]
            if tracks:
                break
            if attempt < 2:
                await asyncio.sleep(0.4 * (attempt + 1))
        if not tracks:
            return None
        track = min(tracks, key=_track_rank)
        url = _track_url(track)
        try:
            body = await http.get_json(cli, url, headers={"Referer": _REFERER})
        except Exception as exc:  # noqa: BLE001
            raise TranscriptError("字幕内容下载失败：%s" % exc) from exc
        cues = _subtitle_cues(body.get("body") or [])
        if not cues:
            return None
        lang = str(track.get("lan") or body.get("lang") or "")
        ai = bool(track.get("ai_type")) or lang.lower().startswith("ai-")
        text = "\n".join(c.text for c in cues)
        return SubtitleResult(text=text, lang=lang, cues=cues, ai=ai)


async def fetch_bili_subtitle(
    site: SiteVideo,
    cookies_text: str,
    *,
    timeout: float = 15.0,
) -> SubtitleResult | None:
    """取 B 站字幕，并丢弃与视频时长明显不符的串轨。

    实测（2026-11-05）：player/v2 偶发把另一个视频的字幕轨返回过来，
    107 秒的视频拿到 1225 秒的手机评测字幕。重试通常能恢复；三次仍
    不符就放弃，让上层回退 ASR。
    """
    for attempt in range(3):
        result = await _fetch_bili_subtitle_once(
            site, cookies_text, timeout=timeout
        )
        if result is None:
            return None
        if cues_fit_duration(site, result.cues):
            return result
        logger.info(
            "视频理解：字幕时长与视频不符（疑似串轨），重试 %d/3",
            attempt + 1,
        )
        if attempt < 2:
            await asyncio.sleep(0.4 * (attempt + 1))
    logger.info("视频理解：字幕连续 3 次与视频时长不符，丢弃")
    return None


# ----------------------------------------------------------------------
# 音频抽取
# ----------------------------------------------------------------------
async def extract_audio(
    video_path: str,
    *,
    ffmpeg: str,
    max_seconds: int = 600,
    timeout: float = 180.0,
) -> str | None:
    """抽单声道 16 kHz wav；没有音轨/超时都返回 None。"""
    if not ffmpeg or not os.path.isfile(video_path):
        return None
    fd, out = tempfile.mkstemp(prefix="vu-asr-", suffix=".wav")
    os.close(fd)
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", video_path,
        "-vn", "-map", "0:a:0?",
        "-t", str(max(1, int(max_seconds))),
        "-ac", "1", "-ar", "16000",
        "-f", "wav", out,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return None
        if proc.returncode != 0:
            return None
        if not os.path.isfile(out) or os.path.getsize(out) < 1024:
            return None
        return out
    except Exception:  # noqa: BLE001
        return None
    finally:
        # 调用方要么把文件读走，要么读失败；这里不删，交给 cleanup_audio。
        pass


def cleanup_audio(path: str | None) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


# ----------------------------------------------------------------------
# AstrBot 内置 STT
# ----------------------------------------------------------------------
async def transcribe_with_provider(
    provider,
    audio_path: str,
    *,
    timeout: float = 180.0,
) -> str:
    """调 AstrBot 的 STTProvider.get_text(本地路径)。失败抛 TranscriptError。"""
    if provider is None:
        raise TranscriptError("没有可用的内置 STT provider")
    try:
        text = await asyncio.wait_for(provider.get_text(audio_path), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise TranscriptError("内置 STT 超时（%.0f 秒）" % timeout) from exc
    except Exception as exc:  # noqa: BLE001
        raise TranscriptError("内置 STT 调用失败：%s" % exc) from exc
    text = clean_inline(text or "")
    if not text:
        raise TranscriptError("内置 STT 返回了空文本")
    return text


def provider_id(provider) -> str:
    """尽量拿到 provider 的配置 id（日志里要写清楚走了谁）。"""
    try:
        meta = provider.meta()
        pid = str(getattr(meta, "id", "") or "").strip()
        if pid:
            return pid
    except Exception:  # noqa: BLE001
        pass
    try:
        return str((provider.provider_config or {}).get("id") or "").strip() or "astrbot"
    except Exception:  # noqa: BLE001
        return "astrbot"


# ----------------------------------------------------------------------
# 必剪 BCut（免 key）
# ----------------------------------------------------------------------
async def _bcut_json(resp: httpx.Response, what: str) -> dict:
    try:
        data = resp.json()
    except ValueError as exc:
        raise TranscriptError(
            "BCut %s 返回的不是 JSON（HTTP %d）" % (what, resp.status_code)
        ) from exc
    if resp.status_code >= 400:
        raise TranscriptError("BCut %s HTTP %d" % (what, resp.status_code))
    if data.get("code"):
        raise TranscriptError(
            "BCut %s 失败（%s：%s）"
            % (what, data.get("code"), data.get("message") or "")
        )
    return data.get("data") or {}


async def transcribe_bcut(
    audio_path: str,
    *,
    timeout: float = 600.0,
    poll: float = 3.0,
) -> ASRResult:
    """必剪云端 ASR：申请上传 -> 分片 PUT -> 提交 -> 建任务 -> 轮询。"""
    try:
        payload = await asyncio.to_thread(Path(audio_path).read_bytes)
    except OSError as exc:
        raise TranscriptError("读取音频失败：%s" % exc) from exc
    if not payload:
        raise TranscriptError("音频是空的")
    name = Path(audio_path).name
    headers = {
        # 实测：BCut 只认这个 UA，不需要 cookie / referer。
        "User-Agent": "Bilibili/1.0.0 (https://www.bilibili.com)",
        "Content-Type": "application/json",
    }
    deadline = time.monotonic() + max(60.0, timeout)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=True
    ) as cli:
        resp = await cli.post(
            _BCUT_CREATE,
            headers=headers,
            json={
                "type": 2,
                "name": name,
                "size": len(payload),
                "ResourceFileType": "wav",
                "model_id": _BCUT_UPLOAD_MODEL,
            },
        )
        created = await _bcut_json(resp, "申请上传")
        upload_urls = created.get("upload_urls") or []
        per_size = int(created.get("per_size") or 0)
        if not upload_urls or per_size <= 0:
            raise TranscriptError("BCut 没有返回上传地址")
        etags: list[str] = []
        for index, url in enumerate(upload_urls):
            chunk = payload[index * per_size:(index + 1) * per_size]
            # 预签名地址是 http，且只接受裸字节；不要带 JSON 的 Content-Type。
            up = await cli.put(
                url, content=chunk,
                headers={"User-Agent": headers["User-Agent"]},
            )
            if up.status_code >= 400:
                raise TranscriptError("BCut 分片 %d 上传失败 HTTP %d"
                                      % (index, up.status_code))
            etag = up.headers.get("etag") or up.headers.get("Etag") or ""
            etags.append(etag)

        # complete 用 CamelCase（实测原文），和 create 的字段风格不同。
        resp = await cli.post(
            _BCUT_COMPLETE,
            headers=headers,
            json={
                "InBossKey": created.get("in_boss_key") or "",
                "ResourceId": created.get("resource_id") or "",
                "Etags": ",".join(etags),
                "UploadId": created.get("upload_id") or "",
                "model_id": _BCUT_UPLOAD_MODEL,
            },
        )
        done = await _bcut_json(resp, "提交上传")
        download_url = done.get("download_url") or ""
        if not download_url:
            raise TranscriptError("BCut 没有返回 download_url")

        resp = await cli.post(
            _BCUT_TASK,
            headers=headers,
            json={"resource": download_url, "model_id": _BCUT_UPLOAD_MODEL},
        )
        task = await _bcut_json(resp, "创建任务")
        task_id = task.get("task_id") or ""
        if not task_id:
            raise TranscriptError("BCut 没有返回 task_id")

        result_text = ""
        while time.monotonic() < deadline:
            resp = await cli.get(
                _BCUT_RESULT,
                headers=headers,
                params={"model_id": _BCUT_QUERY_MODEL, "task_id": task_id},
            )
            data = await _bcut_json(resp, "查询结果")
            state = int(data.get("state") or 0)
            if state == 4:
                result_text = data.get("result") or ""
                break
            if state == 3:
                raise TranscriptError(
                    "BCut 识别失败：%s" % (data.get("remark") or "未知原因")
                )
            await asyncio.sleep(poll)
        else:
            raise TranscriptError("BCut 识别超时（%.0f 秒）" % timeout)

    cues: list[Cue] = []
    try:
        parsed = json.loads(result_text) if result_text else {}
    except ValueError:
        parsed = {}
    for seg in (parsed.get("utterances") or []) if isinstance(parsed, dict) else []:
        if not isinstance(seg, dict):
            continue
        text = clean_inline(seg.get("transcript") or "")
        if not text:
            continue
        try:
            start = float(seg.get("start_time") or 0) / 1000.0
            end = float(seg.get("end_time") or 0) / 1000.0
        except (TypeError, ValueError):
            start, end = 0.0, 0.0
        cues.append(Cue(start, max(start, end), text))
    if not cues:
        raise TranscriptError("BCut 没有识别到语音")
    return ASRResult(
        text="\n".join(c.text for c in cues),
        provider="bcut",
        cues=cues,
        detail="%d 句" % len(cues),
    )


# ----------------------------------------------------------------------
# 本地 HTTP ASR（OpenAI /audio/transcriptions 兼容）
# ----------------------------------------------------------------------
def _segment_cues(segments: list) -> list[Cue]:
    cues: list[Cue] = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        text = clean_inline(seg.get("text") or "")
        if not text:
            continue
        try:
            start = float(seg.get("start", seg.get("from", 0)) or 0)
            end = float(seg.get("end", seg.get("to", start)) or start)
        except (TypeError, ValueError):
            start, end = 0.0, 0.0
        cues.append(Cue(start, max(start, end), text))
    return cues


async def transcribe_local(
    audio_path: str,
    *,
    url: str,
    model: str = "",
    api_key: str = "",
    timeout: float = 180.0,
) -> ASRResult:
    """调用自建/本地 HTTP ASR。

    兼容 OpenAI 风格的 ``POST <url>``（multipart：``file`` + 可选 ``model``），
    也兼容 whisper.cpp server 的 ``/inference``：只要它接受 multipart ``file``
    并返回 JSON ``text`` 即可。``url`` 要填完整端点；如果只填到 ``/v1``，
    会自动补 ``/audio/transcriptions``。
    """
    endpoint = (url or "").strip()
    if not endpoint:
        raise TranscriptError("没有配置本地 ASR 接口地址")
    if "://" not in endpoint:
        endpoint = "http://" + endpoint
    if endpoint.rstrip("/").endswith("/v1"):
        endpoint = endpoint.rstrip("/") + "/audio/transcriptions"

    try:
        payload = await asyncio.to_thread(Path(audio_path).read_bytes)
    except OSError as exc:
        raise TranscriptError("读取音频失败：%s" % exc) from exc

    headers = {}
    key = (api_key or "").strip()
    if key:
        headers["Authorization"] = "Bearer " + key

    form = {}
    model_name = (model or "").strip()
    if model_name:
        form["model"] = model_name

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=5.0), follow_redirects=True
        ) as cli:
            resp = await cli.post(
                endpoint,
                headers=headers,
                files={"file": (Path(audio_path).name, payload, "audio/wav")},
                data=form or None,
            )
    except httpx.HTTPError as exc:
        raise TranscriptError("本地 ASR 请求失败：%s" % exc) from exc

    if resp.status_code >= 400:
        raise TranscriptError(
            "本地 ASR HTTP %d：%s" % (resp.status_code, resp.text[:200])
        )

    body = resp.text or ""
    data = None
    ctype = resp.headers.get("content-type", "").lower()
    if "json" in ctype or body.lstrip().startswith(("{", "[")):
        try:
            data = resp.json()
        except ValueError:
            data = None

    cues: list[Cue] = []
    if isinstance(data, dict):
        error = data.get("error")
        if error:
            if isinstance(error, dict):
                error = error.get("message") or error.get("type") or str(error)
            raise TranscriptError("本地 ASR 返回错误：%s" % error)
        cues = _segment_cues(data.get("segments") or [])
        text = data.get("text") or data.get("result") or ""
        if not text and isinstance(data.get("transcription"), str):
            text = data["transcription"]
        text = clean_inline(text if isinstance(text, str) else str(text))
    else:
        text = clean_inline(body)

    if not text:
        text = "\n".join(c.text for c in cues)
    if not text:
        raise TranscriptError("本地 ASR 没有识别到语音")
    return ASRResult(
        text=text,
        provider="local",
        cues=cues,
        detail="%s / %d 段" % (model_name or "默认模型", len(cues)),
    )
