# -*- coding: utf-8 -*-
"""本地测试用 astrbot 桩：只提供 core 模块需要的 logger。

不启动 AstrBot，也不改插件目录以外的任何东西。
"""
from __future__ import annotations

import logging
import sys
import types


def install() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("astrbot.test")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
