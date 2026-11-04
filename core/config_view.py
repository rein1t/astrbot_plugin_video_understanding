# -*- coding: utf-8 -*-
"""配置视图：把分组 schema 产生的嵌套配置摊平成一层。

AstrBot 的 `type: object` 分组会把配置存成嵌套 dict；插件内部统一按扁平键
读取。这里深度遍历，嵌套值后写、覆盖同名顶层值，旧版平铺配置照样能用。
"""

from __future__ import annotations


def flatten_config(cfg) -> dict:
    """返回配置的扁平视图；不是 dict 时返回空字典。"""
    out: dict = {}
    if not isinstance(cfg, dict):
        return out
    for key, value in cfg.items():
        if not isinstance(value, dict):
            out[key] = value
    for key, value in cfg.items():
        if isinstance(value, dict):
            out.update(flatten_config(value))
    return out
