# -*- coding: utf-8 -*-
"""LLM 调用 temperature 兼容性回归测试（v1.30.48）。

事故：2026-12-08 12:49 日报失败——kimi-k3.1-pro（engy.ai 中转）强制模型专用温度，
传自定义 temperature 报 400「invalid temperature: only 0.6/1 is allowed」，
且该约束值会随网关上游变化（0.6 → 1），无法硬编码。

修复：
  1) 默认不发送 temperature（网关用模型默认值，两个端点实测正常且输出确定）；
  2) 仅当配置显式给 deepseek_temperature 时才发送；
  3) 若显式值被 400「invalid temperature」拒，自动去掉该字段重试一次，
     且不消耗 tries 次数（tries=1 也能成功）。
不依赖网络：mock _opener_for。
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


def err400(msg):
    return urllib.error.HTTPError(
        "http://x", 400, "Bad Request", {},
        io.BytesIO(json.dumps({"error": {"message": msg}}).encode("utf-8")))


class FakeOpener:
    """记录每次请求的 body，按给定 responses 依次返回。"""
    def __init__(self, responses):
        self.responses = list(responses)
        self.bodies = []

    def open(self, req, timeout=None):
        self.bodies.append(json.loads(req.data.decode("utf-8")))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return FakeResp(r)


def good(content="ok"):
    return {"choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


def run(cfg, responses, tries=1):
    op = FakeOpener(responses)
    orig = P._opener_for
    P._opener_for = lambda url: op
    try:
        out = P.call_llm(cfg, "hi", system_prompt="sys", tries=tries)
    finally:
        P._opener_for = orig
    return out, op.bodies


CFG = {"deepseek_api_key": "k", "deepseek_base_url": "https://api.engy.ai/v1",
       "deepseek_model": "kimi-k3.1-pro"}

# --- 1) 默认不显式配置 temperature：payload 不含该字段 ---
out, bodies = run(dict(CFG), [good("A")])
ck(out == "A", "默认配置调用成功")
ck("temperature" not in bodies[0], "默认不发送 temperature（核心修复）")
ck(bodies[0]["messages"][0]["content"] == "sys", "system prompt 正常携带")

# --- 2) 显式配置 temperature：会发送 ---
cfg2 = dict(CFG, deepseek_temperature=0)
out, bodies = run(cfg2, [good("B")])
ck(out == "B" and bodies[0].get("temperature") == 0, "显式配置时发送 temperature")

# --- 3) 显式 temperature 被 400 拒：自动去掉重试，tries=1 也成功 ---
for msg in ("invalid temperature: only 0.6 is allowed for this model",
            "invalid temperature: only 1 is allowed for this model"):
    out, bodies = run(cfg2, [err400(msg), good("C")], tries=1)
    ck(out == "C", "温度被拒后 tries=1 仍能成功（不消耗尝试次数）")
    ck(len(bodies) == 2 and "temperature" in bodies[0] and "temperature" not in bodies[1],
       "第二次请求已去掉 temperature：%s" % msg[:35])

# --- 4) 其它 400（key 错误等）不重试，直接抛 ---
out_ok = False
op = FakeOpener([err400("invalid api key")])
orig = P._opener_for
P._opener_for = lambda url: op
try:
    try:
        P.call_llm(cfg2, "hi", system_prompt="sys", tries=3)
    except RuntimeError as e:
        out_ok = "invalid api key" in str(e)
finally:
    P._opener_for = orig
ck(out_ok, "非温度类 400 直接抛出、不掩盖")
ck(len(op.bodies) == 1, "非温度类 400 不重试（只发一次）")

# --- 5) extra_params 仍正常合并，且可覆盖 temperature（用户自由度） ---
cfg3 = dict(CFG, deepseek_extra_params={"temperature": 0.7, "thinking": {"type": "disabled"}})
out, bodies = run(cfg3, [good("D")])
ck(bodies[0].get("temperature") == 0.7 and bodies[0].get("thinking", {}).get("type") == "disabled",
   "extra_params 覆盖生效")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
if FAIL:
    raise SystemExit(1)
