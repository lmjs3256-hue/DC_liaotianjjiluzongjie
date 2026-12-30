# -*- coding: utf-8 -*-
"""思考量自适应回归测试（v1.30.89）。

2026-12-30 的实际事故：群消息日报（daily --dtt）连续失败 3 次，报
「kimi-k3.1-pro 返回空正文（finish_reason=length，思考 55941 字符，输出 16000 tokens）」。
实测定位到的因果链：
  · 同一份 430 条消息的 prompt，模型思考量在 2684~24468 tokens 之间大幅波动；
  · 网关默认档会一路思考到把 max_tokens 花光，正文一个字都出不来；
  · 单纯抬 max_tokens 治不了根——16000 吃满后抬到 64000，思考仍跑到 24468。

因此本测试卡死四件事：
  ① 配了 deepseek_reasoning_effort 就真的发出去；不配则完全不发（向后兼容）；
  ② 思考吃满、正文为空时，自动**降低**思考强度 + 翻倍 max_tokens 重试；
  ③ 网关不认识 reasoning_effort 时自动剥离，不因此把主体功能搞挂；
  ④ 自救封顶，不会无限放大 max_tokens 或无限重试。

全部用 mock，不发任何网络请求。动手前先看一遍 call_llm 的实际实现再改本文件。
"""
import io
import json
import os
import sys
import time
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pipeline as P

TL = None
try:
    import tg_listener as _TL
    TL = _TL
    TL.log = lambda _m: None      # 绝不让测试往生产日志里写
except Exception:
    pass

_fails = []
_n_ok = 0


def ck(cond, name, extra=""):
    global _n_ok
    print(("  OK   " if cond else "  FAIL ") + name + (("  -> " + str(extra)) if not cond else ""))
    if not cond:
        _fails.append(name)
    else:
        _n_ok += 1


BASE_CFG = {
    "deepseek_api_key": "sk-test",
    "deepseek_base_url": "https://example.invalid/v1",
    "deepseek_model": "kimi-k3.1-pro",
    "deepseek_timeout": 5,
    "deepseek_total_budget": 30,
    "deepseek_max_tokens": 1000,
}


class _Resp:
    def __init__(self, obj):
        self._b = json.dumps(obj).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _ok(content="正文", reasoning=0, finish="stop"):
    return {"choices": [{"message": {"content": content,
                                     "reasoning_content": "想" * 10},
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 200,
                      "completion_tokens_details": {"reasoning_tokens": reasoning}}}


def _empty(finish="length"):
    """思考吃满：正文空、finish_reason=length。"""
    return {"choices": [{"message": {"content": "", "reasoning_content": "想" * 5000},
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 1000,
                      "completion_tokens_details": {"reasoning_tokens": 1000}}}


def _hydrate(script, calls):
    """把 _opener_for 换成按 script 顺序吐响应的假 opener，并记录每次请求体。"""
    class _Op:
        def open(self, req, timeout=None):
            body = json.loads(req.data.decode())
            calls.append({"body": body, "timeout": timeout})
            item = script.pop(0) if script else _ok()
            if isinstance(item, Exception):
                raise item
            return _Resp(item)

    orig = P._opener_for
    P._opener_for = lambda url: _Op()
    return orig


def _run(cfg, script, calls, tries=3):
    orig_open = P._hydrate_orig if False else None
    o = _hydrate(script, calls)
    try:
        return P.call_llm(cfg, "测试输入", system_prompt="你是助手", tries=tries)
    finally:
        P._opener_for = o


print("[1] 配了 low 就发出去；不配就完全不发（向后兼容）")

calls = []
cfg = dict(BASE_CFG, deepseek_reasoning_effort="low")
out = _run(cfg, [_ok()], calls)
ck(out == "正文", "正常返回正文")
ck(calls[0]["body"].get("reasoning_effort") == "low", "请求体带 reasoning_effort=low",
   calls[0]["body"].get("reasoning_effort"))

calls = []
out = _run(dict(BASE_CFG), [_ok()], calls)
ck("reasoning_effort" not in calls[0]["body"], "未配置时不发该参数（老行为不变）",
   calls[0]["body"].get("reasoning_effort"))

calls = []
out = _run(dict(BASE_CFG, deepseek_reasoning_effort="乱填"), [_ok()], calls)
ck("reasoning_effort" not in calls[0]["body"], "非法值不发，避免网关 400")

print("[2] 思考吃满、正文为空：降档 + 翻倍 max_tokens 重试")

calls = []
cfg = dict(BASE_CFG, deepseek_reasoning_effort="medium", deepseek_max_tokens=1000)
out = _run(cfg, [_empty(), _ok("最终还是出稿了")], calls)
ck(out == "最终还是出稿了", "自救后成功拿到正文", out)
ck(len(calls) >= 2, "确实发生了重试", len(calls))
ck(calls[0]["body"].get("reasoning_effort") == "medium", "首次用配置档位 medium")
ck(calls[1]["body"].get("reasoning_effort") == "low", "重试时**降**到 low（吃满=想太多）",
   calls[1]["body"].get("reasoning_effort"))
ck(calls[1]["body"].get("max_tokens") == 2000, "重试时 max_tokens 翻倍 1000→2000",
   calls[1]["body"].get("max_tokens"))

print("[3] 已经是 low 档时，只翻倍 max_tokens 不再降档")

calls = []
cfg = dict(BASE_CFG, deepseek_reasoning_effort="low", deepseek_max_tokens=1000)
out = _run(cfg, [_empty(), _ok("出稿")], calls)
ck(calls[1]["body"].get("reasoning_effort") == "low", "low 已是最低档，保持不变")
ck(calls[1]["body"].get("max_tokens") == 2000, "仍然翻倍 max_tokens")

print("[4] 自救封顶：不无限放大、不无限重试")

calls = []
cfg = dict(BASE_CFG, deepseek_reasoning_effort="low", deepseek_max_tokens=1000,
           deepseek_total_budget=120)
try:
    _run(cfg, [_empty() for _ in range(10)], calls, tries=6)
    ck(False, "持续空正文最终必须抛错")
except RuntimeError as e:
    ck("空正文" in str(e), "持续空正文抛 RuntimeError 且原因清楚", str(e)[:60])
mts = [c["body"].get("max_tokens") for c in calls]
ck(len(calls) <= 3, "最多自救 2 次后立即放弃（总请求数受限，不无限重试）", len(calls))
ck(mts == sorted(mts) and (not mts or mts[-1] <= 1000 * 4),
   "max_tokens 只翻倍不爆炸（封顶 2 轮 → 最多 4000）", mts)

print("[5] 网关不认 reasoning_effort：自动剥离继续跑")

err = urllib.error.HTTPError(
    "https://example.invalid/v1/chat/completions", 400, "Bad Request", {},
    io.BytesIO(json.dumps({"error": {"message": "unknown parameter: reasoning_effort"}}).encode()))
calls = []
cfg = dict(BASE_CFG, deepseek_reasoning_effort="low")
out = _run(cfg, [err, _ok("剥离后正常")], calls)
ck(out == "剥离后正常", "剥离 reasoning_effort 后成功", out)
ck("reasoning_effort" not in calls[1]["body"], "第二次请求已不含该参数",
   calls[1]["body"].get("reasoning_effort"))

print("[6] 原有剥参数能力没被破坏（temperature / thinking 仍按序剥离）")

err_t = urllib.error.HTTPError(
    "https://example.invalid/v1/chat/completions", 400, "Bad Request", {},
    io.BytesIO(json.dumps({"error": {"message": "invalid temperature: only 0.6 is allowed"}}).encode()))
calls = []
cfg = dict(BASE_CFG, deepseek_temperature=0.7, deepseek_extra_params={"thinking": {"type": "disabled"}})
out = _run(cfg, [err_t, _ok("剥完能跑")], calls)
ck("thinking" not in calls[1]["body"], "先剥 thinking（换链路开关）",
   list(calls[1]["body"]))

print("[7] config 现状：真的配了 low，且档案不再把 max_tokens 压回 5000")
try:
    conf = json.load(open("config.json", encoding="utf-8"))
    ck(conf.get("deepseek_reasoning_effort") == "low", "主配置 reasoning_effort=low",
       conf.get("deepseek_reasoning_effort"))
    ck(int(conf.get("deepseek_total_budget") or 0) >= 400,
       "主配置总预算已放宽（思考吃满要留重试余量）", conf.get("deepseek_total_budget"))
    bad = [p.get("name") for p in (conf.get("llm_profiles") or [])
           if p.get("reasoning_effort") != "low" or int(p.get("max_tokens") or 0) < 16000]
    ck(not bad, "四个档案都带 low 且 max_tokens ≥16000（切档案不会退回旧值）", bad)
except FileNotFoundError:
    ck(False, "config.json 存在")

print()
if _fails:
    print("FAILED %d 项：" % len(_fails))
    for f in _fails:
        print("  - " + f)
    raise SystemExit(1)
print("全部通过（%d 项断言）" % _n_ok)
