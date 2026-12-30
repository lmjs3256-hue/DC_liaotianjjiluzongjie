#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LLM 网络层通道兜底回归测试（v1.30.69）。

事故：2026-12-15 13:22 SN92 投研失败——api.engy.ai 走代理 127.0.0.1:7890，
Clash 节点偶发 SSL EOF / remote closed，三次尝试全挂；同一时刻直连 HTTP 200。
主通道死到底没有兜底。

修复：call_llm 遇到 URLError（传输层，非 HTTP 业务错误）时惰性切换一次到
备用通道（代理<->直连互切）再试。HTTP 4xx / 空正文不切通道。不依赖网络：mock。
"""
import io
import json
import urllib.error

import pipeline as P

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


class FakeResp:
    def __init__(self, body):
        self._body = json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


class FakeOpener:
    """按 responses 依次返回；记录 open 调用次数；带标签识别主/备用通道。"""
    def __init__(self, responses, label="?"):
        self.responses = list(responses)
        self.label = label
        self.calls = 0

    def open(self, req, timeout=None):
        self.calls += 1
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return FakeResp(r)


def good(content="ok"):
    return {"choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


def urlerr(msg="SSL: UNEXPECTED_EOF_WHILE_READING"):
    return urllib.error.URLError(msg)


def http_err(code, msg):
    return urllib.error.HTTPError(
        "http://x", code, "err", {},
        io.BytesIO(json.dumps({"error": {"message": msg}}).encode("utf-8")))


CFG = {"deepseek_api_key": "k", "deepseek_base_url": "https://api.engy.ai/v1",
       "deepseek_model": "kimi-k3.1-pro", "deepseek_total_budget": 60}


def run(cfg, primary, alternate, tries=3):
    """primary/alternate 为 FakeOpener；分别 mock _opener_for 与 _alt_opener_for。"""
    o_primary = P._opener_for
    o_alt = P._alt_opener_for
    o_sleep = P.time.sleep
    P._opener_for = lambda url: primary
    P._alt_opener_for = lambda url, op=None: alternate
    P.time.sleep = lambda s: None   # 跳过退避等待，加速测试
    try:
        out = P.call_llm(cfg, "hi", system_prompt="sys", tries=tries)
    finally:
        P._opener_for = o_primary
        P._alt_opener_for = o_alt
        P.time.sleep = o_sleep
    return out


# ===== 1. 版本号 =====
ck(P.__version__ in ("1.30.69", "1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77", "1.30.78", "1.30.79", "1.30.80", "1.30.81", "1.30.82", "1.30.83", "1.30.84", "1.30.85", "1.30.86", "1.30.87", "1.30.88", "1.30.89"), "流水线版本 v1.30.69+")

# ===== 2. _alt_opener_for 存在且通道取反正确 =====
ck(callable(getattr(P, "_alt_opener_for", None)), "_alt_opener_for 可调用")

# engy.ai 是境外→主通道走代理；备用应走直连。
# build_opener(ProxyHandler({})) 传空 dict 时 urllib 不挂载 ProxyHandler，
# 即「没有 ProxyHandler」= 直连，正是我们要的备用通道。
alt_engy = P._alt_opener_for("https://api.engy.ai/v1")
proxy_h = [h for h in alt_engy.handlers if type(h).__name__ == "ProxyHandler"
           and getattr(h, "proxies", None)]
ck(not proxy_h, "engy.ai（境外）备用通道=直连（无有效代理项）")

# deepseek.com 是境内直连→主通道直连；备用应走代理（ProxyHandler 带真实代理项）
alt_ds = P._alt_opener_for("https://api.deepseek.com/v1")
proxy_h2 = [h for h in alt_ds.handlers if type(h).__name__ == "ProxyHandler"
            and getattr(h, "proxies", None)]
ck(bool(proxy_h2), "deepseek.com（境内）备用通道=代理（有代理项）")

# 构造异常时不炸：_host_of 传 None 的路径
try:
    r = P._alt_opener_for("")
    ck(r is not None, "空 URL 备用通道构造不抛异常")
except Exception:
    ck(False, "空 URL 备用通道构造不抛异常")

# ===== 3. 核心：网络层错误触发切换，备用通道成功 =====
primary = FakeOpener([urlerr("SSL: UNEXPECTED_EOF_WHILE_READING")], label="primary")
alternate = FakeOpener([good("RECOVERED")], label="alternate")
out = run(dict(CFG), primary, alternate, tries=3)
ck(out == "RECOVERED", "主通道 SSL EOF 后切备用通道成功（核心修复）")
ck(primary.calls == 1 and alternate.calls == 1,
   "切换后主/备各调用一次（primary=%d alt=%d）" % (primary.calls, alternate.calls))

# connection reset 也算传输层
primary2 = FakeOpener([urlerr("Connection reset by peer")], label="primary")
alternate2 = FakeOpener([good("RESET_OK")], label="alternate")
out2 = run(dict(CFG), primary2, alternate2, tries=3)
ck(out2 == "RESET_OK", "connection reset 后切通道成功")

# ===== 4. 主通道连续两次网络错误：只切一次，不来回抖 =====
primary3 = FakeOpener([urlerr("SSL EOF #1"), urlerr("SSL EOF #2")], label="primary")
alternate3 = FakeOpener([urlerr("SSL EOF alt")], label="alternate")
try:
    run(dict(CFG), primary3, alternate3, tries=3)
    ck(False, "全失败应抛 RuntimeError")
except RuntimeError:
    # 主1次 + 备1次 = 2次；第3次若切回主则 primary3.calls==2
    ck(primary3.calls == 1 and alternate3.calls == 2,
       "只切一次不来回：主%d次 备%d次" % (primary3.calls, alternate3.calls))

# ===== 5. HTTP 4xx 业务错误不切通道（直接抛）=====
primary4 = FakeOpener([http_err(401, "invalid api key")], label="primary")
alternate4 = FakeOpener([good("SHOULD_NOT_USE")], label="alternate")
try:
    run(dict(CFG), primary4, alternate4, tries=3)
    ck(False, "401 应直接抛 RuntimeError")
except RuntimeError:
    ck(primary4.calls == 1 and alternate4.calls == 0,
       "HTTP 401 不切通道（主%d 备%d）" % (primary4.calls, alternate4.calls))

# upstream_400 是可重试抖动，但不切通道（仍走主通道重试）
primary5 = FakeOpener(
    [http_err(400, '{"upstream_400":"glitch"}'), good("UPSTREAM_OK")], label="primary")
alternate5 = FakeOpener([], label="alternate")
out5 = run(dict(CFG), primary5, alternate5, tries=3)
ck(out5 == "UPSTREAM_OK" and alternate5.calls == 0,
   "upstream_400 走主通道重试、不切备用")

# ===== 6. 空正文（RuntimeError，非 URLError）不切通道 =====
primary6 = FakeOpener([{"choices": [{"message": {"content": ""}}], "usage": {}},
                       good("FILL")], label="primary")
alternate6 = FakeOpener([], label="alternate")
out6 = run(dict(CFG), primary6, alternate6, tries=3)
ck(out6 == "FILL" and alternate6.calls == 0,
   "空正文走主通道重试成功、不切备用（结果=%s 备%d次）" % (out6, alternate6.calls))

# ===== 7. 备用构造失败（返回 None）时保持原逻辑，不炸 =====
o_primary = P._opener_for
o_alt = P._alt_opener_for
o_sleep = P.time.sleep
P._opener_for = lambda url: FakeOpener([urlerr("SSL EOF"), urlerr("SSL EOF")], label="primary")
P._alt_opener_for = lambda url, op=None: None
P.time.sleep = lambda s: None
try:
    try:
        P.call_llm(dict(CFG), "hi", system_prompt="sys", tries=2)
        ck(False, "无备用通道应最终失败")
    except RuntimeError:
        ck(True, "备用构造返回 None 时不炸、按原逻辑失败")
finally:
    P._opener_for = o_primary
    P._alt_opener_for = o_alt
    P.time.sleep = o_sleep

print("结果：%d PASS / %d FAIL" % (len(PASS), len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  FAIL", f)
import sys
sys.exit(0 if not FAIL else 1)
