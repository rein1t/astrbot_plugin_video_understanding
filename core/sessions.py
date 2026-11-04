# -*- coding: utf-8 -*-
"""会话级开关的落盘读写（纯标准库，不依赖 AstrBot，方便单测）。

文件是 data/plugin_data/<插件名>/sessions.json，结构：

    {"link_parse": {"<unified_msg_origin>": false, ...}}

只记录「被关掉」的会话（false）；没记录的会话按默认「开」处理。
这样配置文件不会随着群聊数量无限膨胀，删除某一行也等于恢复默认。
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def load(path: Path) -> dict[str, bool]:
    """读取会话开关；文件不存在/坏掉/结构不对都返回空字典。"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return {}
    data = raw.get("link_parse") if isinstance(raw, dict) else None
    if not isinstance(data, dict):
        return {}
    out: dict[str, bool] = {}
    for key, val in data.items():
        key = str(key or "").strip()
        if key:
            out[key] = bool(val)
    return out


def save(path: Path, links: dict[str, bool]) -> bool:
    """原子写回；成功 True，失败 False（调用方只记日志，不影响聊天）。"""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps({"link_parse": links}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, path)
        return True
    except OSError:
        return False
