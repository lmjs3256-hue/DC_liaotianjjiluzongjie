#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.72 自测：CDP 通道卡死自愈（重复标签清理 + 快速失败重试）。

根因：Edge 重启恢复会话导致 dtt 标签累积（实测 5 个含 2 个长连接页），
Playwright connectOverCDP attach 全部标签时卡死超时，社区日报/实时推送取数全挂；
守护 alive() 只 ping HTTP /json/version 误判健康。本版三处修复：
  1) 守护 dtt_cdp_guard.prune_dtt_tabs：巡检清理重复 dtt 标签；
  2) 取数 community_fetch.prune_cdp_tabs + cdp_fetch_events 卡死清标签重试一次；
  3) dtt_cdp.js 所有 connectOverCDP 加显式 timeout=12s，快速失败。
不依赖真人 Edge：mock HTTP /json/list、/json/close 与 _run_cdp。
"""
import os, sys, json

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import community_fetch as CF
import dtt_cdp_guard as G
import pipeline as P

PASS = FAIL = 0
def ck(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1; print("  PASS %s" % name)
    else:
        FAIL += 1; print("  FAIL %s %s" % (name, extra))

print("=== v1.30.72 CDP 标签清理自愈测试 ===")

# ---- 1. 版本号 ----
ck("流水线版本 v1.30.72+", P.__version__ in ("1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77"), P.__version__)

# ---- 2. community_fetch.prune_cdp_tabs ----
print("-- 2. 取数侧标签清理 --")
import urllib.request
_orig_urlopen_cf = CF.urllib.request.urlopen

_TABS_5 = [
    {"id": "a1", "type": "page", "title": "消息集合监控", "url": "https://dtt.bigcatking.cc/"},
    {"id": "a2", "type": "page", "title": "dtt", "url": "https://dtt.bigcatking.cc/"},
    {"id": "a3", "type": "page", "title": "dtt", "url": "https://dtt.bigcatking.cc/"},
    {"id": "a4", "type": "page", "title": "dtt", "url": "https://dtt.bigcatking.cc/"},
    {"id": "a5", "type": "page", "title": "消息集合监控", "url": "https://dtt.bigcatking.cc/"},
]
_TABS_1 = [_TABS_5[0]]

class _Resp:
    def __init__(self, body): self._b = body.encode("utf-8")
    def read(self): return self._b
    def __enter__(self): return self
    def __exit__(self, *a): return False

def make_urlopen(tabs, closed):
    def f(url, timeout=None):
        if "/json/list" in url:
            return _Resp(json.dumps(tabs))
        if "/json/close/" in url:
            closed.append(url.rsplit("/", 1)[-1])
            return _Resp("true")
        raise OSError("unexpected url " + url)
    return f

closed = []
CF.urllib.request.urlopen = make_urlopen(_TABS_5, closed)
n = CF.prune_cdp_tabs(cfg={"dtt_cdp_port": 9444}, log=lambda *a: None)
ck("5标签关掉4个", n == 4, n)
ck("关闭的是多余4个id", closed == ["a2", "a3", "a4", "a5"], closed)

closed2 = []
CF.urllib.request.urlopen = make_urlopen(_TABS_1, closed2)
n = CF.prune_cdp_tabs(cfg={"dtt_cdp_port": 9444}, log=lambda *a: None)
ck("单标签不关", n == 0 and closed2 == [], (n, closed2))

def fail_urlopen(url, timeout=None):
    raise OSError("refused")
CF.urllib.request.urlopen = fail_urlopen
ck("HTTP异常静默返回0", CF.prune_cdp_tabs(cfg={}, log=lambda *a: None) == 0)
CF.urllib.request.urlopen = _orig_urlopen_cf

# ---- 3. cdp_fetch_events 卡死 -> 清标签重试 ----
print("-- 3. 卡死重试 --")
orig_prune = CF.prune_cdp_tabs
orig_run = CF._run_cdp
calls = {"run": 0, "prune": 0}
def fake_run(cmd, *a, **kw):
    calls["run"] += 1
    if calls["run"] == 1:
        return {"ok": False, "error": "browserType.connectOverCDP: Timeout 30000ms exceeded."}
    return {"ok": True, "events": [{"id": "x"}], "keywordSN": {}, "platforms": []}
def fake_prune(cfg=None, log=print, keep=1):
    calls["prune"] += 1
    return 1
CF._run_cdp = fake_run
CF.prune_cdp_tabs = fake_prune
res = CF.cdp_fetch_events(1, 2, cfg={}, log=lambda *a: None)
ck("超时后清理1次", calls["prune"] == 1, calls)
ck("清理后重试共2次取数", calls["run"] == 2, calls)
ck("重试成功返回结果", res.get("ok") is True and len(res.get("events", [])) == 1, res)
CF._run_cdp = orig_run
CF.prune_cdp_tabs = orig_prune

# 非卡死错误不应触发清理
calls2 = {"run": 0, "prune": 0}
def fake_run_auth(cmd, *a, **kw):
    calls2["run"] += 1
    return {"ok": False, "error": "HTTP 403 Forbidden"}
def fake_prune2(cfg=None, log=print, keep=1):
    calls2["prune"] += 1
    return 1
CF._run_cdp = fake_run_auth
CF.prune_cdp_tabs = fake_prune2
try:
    CF.cdp_fetch_events(1, 2, cfg={}, log=lambda *a: None)
except RuntimeError:
    pass
ck("非网络类错误不清理", calls2["prune"] == 0 and calls2["run"] == 1, calls2)
CF._run_cdp = orig_run
CF.prune_cdp_tabs = orig_prune

# ---- 4. 守护侧 cdp_page_tabs / prune_dtt_tabs ----
print("-- 4. 守护侧标签巡检 --")
import urllib.request as _ur
_orig_urlopen_g = _ur.urlopen
_tabs_mixed = _TABS_5 + [{"id": "z1", "type": "page", "title": "other", "url": "https://example.com/"}]
_closed_g = []
def g_urlopen(url, timeout=None):
    if "/json/list" in url:
        return _Resp(json.dumps(_tabs_mixed))
    if "/json/close/" in url:
        _closed_g.append(url.rsplit("/", 1)[-1])
        return _Resp("true")
    raise OSError("unexpected")
_ur.urlopen = g_urlopen
G.PORT = 9444
pg = G.cdp_page_tabs()
ck("守护只列dtt标签=5", len(pg) == 5, len(pg))
ng = G.prune_dtt_tabs(log=lambda *a: None)
ck("守护清理4个", ng == 4 and len(_closed_g) == 4, (ng, _closed_g))
ck("未动非dtt标签", "z1" not in _closed_g, _closed_g)
_ur.urlopen = fail_urlopen
ck("守护HTTP异常返回None", G.cdp_page_tabs() is None)
ck("守护HTTP异常清理返回0", G.prune_dtt_tabs(log=lambda *a: None) == 0)
_ur.urlopen = _orig_urlopen_g

# ---- 5. JS 显式超时参数 ----
print("-- 5. JS connectOverCDP 超时 --")
js = open(os.path.join(HERE, "dtt_cdp.js"), encoding="utf-8").read()
n_connect = js.count("connectOverCDP(CDP, { timeout: CDP_CONNECT_TIMEOUT })")
n_plain = js.count("connectOverCDP(CDP)")
ck("所有connectOverCDP带显式超时(3处)", n_connect == 3, n_connect)
ck("无裸connectOverCDP", n_plain == 0, n_plain)
ck("定义了超时常量12s", "CDP_CONNECT_TIMEOUT" in js and "'12000'" in js)

print("\n=== 结果: PASS=%d FAIL=%d ===" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
