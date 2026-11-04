# -*- coding: utf-8 -*-
"""ffmpeg 定位与调用。

设计原则（照搬 QQ Agent 那边的经验）：
  1. **永不假设 PATH 里有 ffmpeg**。Windows 上 99% 的用户没有。
  2. 优先用 imageio-ffmpeg 自带的静态构建 —— 它随 wheel 一起装，用户零配置。
  3. 探测结果缓存，避免每条消息都 spawn 一次进程。
  4. 所有调用都带超时，超时就杀，绝不让一个坏文件卡死事件循环。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time

from astrbot.api import logger

# 探测结果缓存。
_FFMPEG_LOCK = threading.Lock()
_FFMPEG_CACHE: dict[str, tuple[float, str | None]] = {}
# 缓存里存 None（没找到）时，只保留这么久的"负面结论"，之后允许重探：
# 用户可能在 AstrBot 跑着的时候才补装 imageio-ffmpeg，不能让他必须重启。
_NEGATIVE_TTL_SEC = 60.0
# 当前生效的 ffmpeg。run_ffmpeg / probe_media 都走它，保证配置里的
# ffmpeg_path 真正被用上（否则它们各自 resolve_ffmpeg('') 会把配置丢掉）。
_ACTIVE: str | None = None

# 已知的本地 ffmpeg-static 位置（QQ Agent / WeFlow 这些 Electron 应用会带）。
# 这些只是"锦上添花"的兜底，主路径是 imageio-ffmpeg。
_LOCAL_HINTS = [
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\WeFlow\resources\app.asar.unpacked\node_modules\ffmpeg-static\ffmpeg.exe"),
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\AstrWeChat\resources\app.asar.unpacked\node_modules\ffmpeg-static\ffmpeg.exe"),
]

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
# 编码名：Video: h264 (Constrained Baseline) (avc1 / 0x31637661), ...
_VCODEC_RE = re.compile(r"Video:\s*([A-Za-z0-9_]+)")
# 分辨率单独抓。注意不能把它塞进 _VCODEC_RE 的 .*? 里做可选分组：
# 惰性匹配会让可选分组直接落空（这正是第一版踩的坑，width/height 永远是 0）。
# 也特意要求前面不是字母数字，避开 avc1 / 0x31637661 这种十六进制串。
_RESOLUTION_RE = re.compile(r"(?<![0-9A-Za-z])(\d{2,5})x(\d{2,5})(?![0-9A-Za-z])")


def _is_executable(path: str | None) -> bool:
    if not path:
        return False
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 1024
    except OSError:
        return False


def _from_imageio() -> str | None:
    """imageio-ffmpeg 自带的静态 ffmpeg（首选来源）。"""
    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if _is_executable(exe):
            return exe
    except Exception as exc:  # noqa: BLE001 - 缺依赖/下载失败都只是"这条路不通"
        logger.debug("imageio-ffmpeg 不可用：%s", exc)
    return None


def _from_path() -> str | None:
    for name in ("ffmpeg", "ffmpeg.exe"):
        found = shutil.which(name)
        if _is_executable(found):
            return found
    return None


def _from_local_hints() -> str | None:
    for cand in _LOCAL_HINTS:
        if _is_executable(cand):
            return cand
    return None


def resolve_ffmpeg(configured: str = "") -> str | None:
    """按优先级找 ffmpeg，返回绝对路径或 None。

    Args:
        configured: 插件配置里用户手填的路径，空字符串表示没填。

    Returns:
        ffmpeg 可执行文件绝对路径，找不到返回 None。
    """
    global _ACTIVE
    key = (configured or "").strip()
    with _FFMPEG_LOCK:
        hit = _FFMPEG_CACHE.get(key)
        if hit is not None:
            ts, cached = hit
            if cached is not None or (time.time() - ts) < _NEGATIVE_TTL_SEC:
                if cached:
                    _ACTIVE = cached
                return cached

    result: str | None = None
    if key:
        # 用户手填的路径：填了但不存在，就明确告警一次，然后继续往下找
        if _is_executable(key):
            result = key
        else:
            logger.warning("配置的 ffmpeg_path 不可用：%s，继续自动探测", key)

    if result is None:
        env = (os.environ.get("ASTRBOT_MEDIA_FFMPEG") or "").strip()
        if _is_executable(env):
            result = env

    if result is None:
        result = _from_path()

    if result is None:
        result = _from_imageio()

    if result is None:
        result = _from_local_hints()

    with _FFMPEG_LOCK:
        _FFMPEG_CACHE[key] = (time.time(), result)
        if result:
            _ACTIVE = result

    if result:
        logger.info("视频理解插件使用 ffmpeg：%s", result)
    else:
        logger.warning(
            "视频理解插件没找到 ffmpeg：视频抽帧不可用（GIF 仍可用 Pillow 处理）。"
            "请确认 imageio-ffmpeg 已安装，或在插件配置里填 ffmpeg_path。"
        )
    return result


def reset_cache() -> None:
    """清空探测缓存（改配置后想立即生效时用）。"""
    global _ACTIVE
    with _FFMPEG_LOCK:
        _FFMPEG_CACHE.clear()
        _ACTIVE = None


def active_ffmpeg() -> str | None:
    """返回当前生效的 ffmpeg 路径（没探测过就先探测一次）。"""
    if _ACTIVE:
        return _ACTIVE
    return resolve_ffmpeg()


def run_ffmpeg(
    args: list[str],
    *,
    timeout: float = 30.0,
    input_bytes: bytes | None = None,
) -> tuple[int, bytes, str]:
    """跑一次 ffmpeg，返回 (退出码, stdout 字节, stderr 文本)。

    超时或启动失败不抛异常，统一返回非零退出码，让上层决定降级策略。

    Args:
        args: 不含可执行文件本身的参数列表。
        timeout: 超时秒数，超时直接 kill。
        input_bytes: 需要从 stdin 喂进去的字节（GIF 走管道时用）。

    Returns:
        (returncode, stdout, stderr_text)
    """
    exe = active_ffmpeg()
    if not exe:
        return 127, b"", "ffmpeg not found"
    cmd = [exe, "-hide_banner", "-nostdin", "-loglevel", "error", *args]
    try:
        proc = subprocess.run(
            cmd,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        logger.warning("ffmpeg 超时（%.1fs）：%s", timeout, " ".join(args[:6]))
        return 124, b"", "timeout"
    except Exception as exc:  # noqa: BLE001
        logger.warning("ffmpeg 调用失败：%s", exc)
        return 1, b"", str(exc)


def probe_media(path: str, *, timeout: float = 20.0) -> dict:
    """用 ffmpeg 自己（没有 ffprobe 也能用）读出时长/分辨率/编码。

    ffmpeg 把元信息打到 stderr，退出码必然是 1（因为没有指定输出），
    所以这里不看退出码，只解析 stderr。

    Args:
        path: 媒体文件路径。
        timeout: 超时秒数。

    Returns:
        {duration_sec, width, height, vcodec, has_video} 字典；读不出时字段为 0/None。
    """
    info: dict = {"duration_sec": 0.0, "width": 0, "height": 0, "vcodec": None, "has_video": False}
    exe = active_ffmpeg()
    if not exe:
        return info
    try:
        proc = subprocess.run(
            [exe, "-hide_banner", "-nostdin", "-i", path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("probe_media 失败：%s", exc)
        return info

    text = proc.stderr.decode("utf-8", "replace")
    m = _DURATION_RE.search(text)
    if m:
        info["duration_sec"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    for line in text.splitlines():
        if "Video:" not in line:
            continue
        info["has_video"] = True
        cm = _VCODEC_RE.search(line)
        if cm:
            info["vcodec"] = cm.group(1)
        rm = _RESOLUTION_RE.search(line)
        if rm:
            info["width"] = int(rm.group(1))
            info["height"] = int(rm.group(2))
        break
    return info
