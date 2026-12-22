# -*- coding: utf-8 -*-
"""taostats API key 池（v1.0.0）

背景（2026-12-21）：taostats 免费/共享档对**连续请求**限流，实测 gamma activity
连续翻 10 页成功率约 50%（`Rate Limited. Try Again Later.`，非额度耗尽）。
单 key 撞壁只能干等；多 key 轮换可把成功率拉到接近 100%。

配置方式（config.json，两种都支持、可共存）：
    "taostats_api_key":  "tao-xxx:yyy"                    # 旧字段，单 key
    "taostats_api_keys": ["tao-aaa:bbb", "tao-ccc:ddd"]   # 新字段，key 列表

合并规则：`taostats_api_keys` 优先并按顺序在前，`taostats_api_key` 去重后补在后面。
两者都没配 → 返回空列表，调用方按原有报错处理（不改变旧行为）。

轮换语义：调用方撞到 429 时调用 `next_key()` 取下一把，绕开当前被限的 key。
只做「顺序轮换」，不做健康探测、不做后台线程——保持零依赖、可单测。
"""
import threading

_LOCK = threading.Lock()
_CURSOR = {"i": 0}


def key_list(cfg):
    """从 cfg 提取去重后的 key 列表（保持顺序，列表字段优先）。"""
    out = []
    seen = set()

    def _add(v):
        s = str(v or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)

    if isinstance(cfg, dict):
        multi = cfg.get("taostats_api_keys")
        if isinstance(multi, (list, tuple)):
            for v in multi:
                _add(v)
        elif isinstance(multi, str):
            # 容错：允许写成逗号分隔的字符串
            for part in multi.split(","):
                _add(part)
        _add(cfg.get("taostats_api_key"))
    return out


def primary_key(cfg):
    """主 key（取第一个）；未配置返回空串。"""
    keys = key_list(cfg)
    return keys[0] if keys else ""


def count(cfg):
    """配置了几把 key。"""
    return len(key_list(cfg))


def next_key(cfg, failed_key=None):
    """轮换到下一把 key。

    failed_key: 刚撞 429/失效的那把；若给定且就在列表里，从它的下一位开始取。
    只有一把 key 时原样返回它（调用方自行退避等待，行为与旧版一致）。
    未配置任何 key 返回空串。
    """
    keys = key_list(cfg)
    if not keys:
        return ""
    if len(keys) == 1:
        return keys[0]
    with _LOCK:
        i = _CURSOR["i"]
        if failed_key:
            f = str(failed_key).strip()
            if f in keys:
                i = (keys.index(f) + 1) % len(keys)
                _CURSOR["i"] = i
                return keys[i]
        i = (i + 1) % len(keys)
        _CURSOR["i"] = i
        return keys[i]


def reset():
    """重置轮换游标（测试用）。"""
    with _LOCK:
        _CURSOR["i"] = 0
