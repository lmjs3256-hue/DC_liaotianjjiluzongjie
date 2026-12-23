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
import time

_LOCK = threading.Lock()
_CURSOR = {"i": 0}

# 进程级最小请求间隔（v1.0.1）
# 背景（2026-12-23）：taostats 对**单位时间请求数**限流。此前各模块（gamma /
# challenge / lock_report）都各自 fire-and-forget，指纹爬虫式地打，1 把 key
# 十几秒内就能把窗口打满，随后整段请求全 429——/锁仓 4 卡 3 分钟、比例不可用，
# 就是这么来的。这里做统一节流：所有走 _api_get 的请求串行排队，间隔不小于
# `min_gap` 秒，把「突发打满」变成「匀速消耗」。多 key 时可按 key 数量自动放宽。
_MIN_GAP_DEFAULT = 0.35          # 秒；单 key 约 170 req/min，实测限流阈值在其之上
_GAP = {"v": _MIN_GAP_DEFAULT}
_GATE_LOCK = threading.Lock()
_LAST = {"t": 0.0}


def min_gap():
    return _GAP["v"]


def set_min_gap(sec):
    """调整最小请求间隔（秒）；传 0 关闭节流。测试与特殊场景用。"""
    _GAP["v"] = max(0.0, float(sec or 0))


def throttle(multiplier=1.0):
    """阻塞到距上次请求已过最小间隔；保证同进程内请求匀速。

    `multiplier` 供并发翻页用：并发 N 路时调用方传 N，实际间隔按 N 倍留白，
    使总吞吐仍不超过单 key 的匀速上限。
    """
    gap = _GAP["v"] * max(1.0, float(multiplier or 1.0))
    if gap <= 0:
        return 0.0
    with _GATE_LOCK:
        now = time.monotonic()
        wait = _LAST["t"] + gap - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _LAST["t"] = now
        return max(0.0, wait)


# 限流熔断（v1.0.2，2026-12-23）
# 背景：taostats 429 是**按窗口**计的，一旦窗口被打满，接下来几十秒内怎么重试都是 429。
# 而每个 `_api_get` 自带 8 次重试、每次 1.5s，并发 3 路翻页时相当于把同一条限流
# 待了 24 次——实测 /锁仓 4 出现「连续 8 次请求失败」刷屏 100 多行、白等 3 分钟。
# 这里记一个进程级连续失败计数：连续 N 次失败即判定「窗口已满」，其余请求**立即失败**，
# 让上层自己的重试与退避逻辑去处理，而不是在底层死磕。任一请求成功即清零。
_COOL = {"streak": 0, "until": 0.0}
COOL_STREAK = 8                  # 连续失败多少次判定限流窗口已满
COOL_SEC = 20.0                  # 判定后冷却多少秒（期间新请求直接快速失败）


def note_fail():
    """记录一次底层请求失败；返回是否已判定进入冷却期。"""
    with _LOCK:
        _COOL["streak"] += 1
        if _COOL["streak"] >= COOL_STREAK:
            _COOL["until"] = time.monotonic() + COOL_SEC
            return True
        return False


def note_ok():
    """任一请求成功即视为窗口恢复，清零计数与冷却。"""
    with _LOCK:
        _COOL["streak"] = 0
        _COOL["until"] = 0.0


def cooling():
    """当前是否处于限流冷却期。"""
    with _LOCK:
        return time.monotonic() < _COOL["until"]


def reset_cool():
    """清空熔断状态（测试用）。"""
    with _LOCK:
        _COOL["streak"] = 0
        _COOL["until"] = 0.0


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
