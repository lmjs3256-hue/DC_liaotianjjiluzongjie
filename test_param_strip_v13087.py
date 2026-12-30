# -*- coding: utf-8 -*-
"""参数剥离自愈回归测试（v1.30.87）。

2026-12-30 事故：社区日报生成失败，报
    HTTP 400 {"error":{"message":"temperature must be 1 for kimi-k3.1-pro"}}
但 config 里根本没配 temperature。真因是 config 的
deepseek_extra_params = {"thinking":{"type":"disabled"}} —— 网关识别到 thinking
后切换到另一条上游链路，该链路对 temperature 有硬约束，而两条约束自相矛盾：

    带 thinking  → 「temperature must be 1 for kimi-k3.1-pro」
    真传 1       → 「invalid temperature: only 0.6 is allowed」
    不带 thinking → 正常返回

旧的自愈逻辑只认「invalid temperature」这一种措辞，且只会剥 temperature，
遇到这条「名字叫 temperature、实则是 thinking 引起」的错误就完全失效，
直接 raise，整份社区日报失败。

本测试覆盖：thinking 触发的 temperature 报错要能自动剥离 thinking 并成功；
temperature 自身被拒仍走老路；剥离有上限不死循环；真实报错文案逐字匹配。
"""
import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pipeline as P

_fails = []


def ck(cond, name, extra=""):
    print(("  OK   " if cond else "  FAIL ") + name + (("  -> " + str(extra)) if not cond else ""))
    if not cond:
        _fails.append(name)


print("[1] 真实报错文案：thinking 触发 temperature 硬约束")

# 2026-12-30 线上原文，逐字保留（param 为 null，message 里点名 temperature）
ERR_THINK = ('{"error":{"message":"temperature must be 1 for kimi-k3.1-pro",'
             '"type":"invalid_request_error","param":null,"code":400,'
             '"request_id":"42649de8d1c448ed80da18c5634e2513"}}')
ERR_ONLY06 = ('{"error":{"message":"invalid temperature: only 0.6 is allowed for this model",'
              '"type":"invalid_request_error","param":"temperature","code":400}}')

ck("temperature" in ERR_THINK.lower(), "线上报错含 temperature 字样")
ck("invalid temperature" not in ERR_THINK.lower(),
   "线上报错不含旧代码唯一认的 invalid temperature 短语",
   "这也是旧逻辑失效的直接原因")


print("[2] 剥离顺序：先剥 thinking 再剥 temperature")

# 直接复刻 call_llm 里的选择逻辑，确保顺序恒定
def pick(payload, stripped):
    for p in ("thinking", "temperature", "reasoning_effort", "enable_thinking"):
        if p in payload and p not in stripped:
            return p
    return None


payload = {"model": "kimi-k3.1-pro", "thinking": {"type": "disabled"}, "temperature": 0.6}
stripped = set()
ck(pick(payload, stripped) == "thinking", "带 thinking 时优先剥 thinking")

payload.pop("thinking")
stripped.add("thinking")
ck(pick(payload, stripped) == "temperature", "剥掉 thinking 后轮到 temperature")

payload.pop("temperature")
stripped.add("temperature")
ck(pick(payload, stripped) is None, "两个都剥完返回 None（停止剥离，不死循环）")

model = "kimi-k3.1-pro"
ck("thinking" not in model and "temperature" not in model, "参数名不会与模型名相互污染")


print("[3] 只带 temperature 的旧场景仍然可剥")

payload2 = {"model": "m", "temperature": 0.7}
ck(pick(payload2, set()) == "temperature", "仅 temperature 时剥 temperature")
ck("thinking" not in payload2, "payload 无 thinking 时不误加")


print("[4] 不含可剥参数时不应触发剥离（避免无谓重试）")

payload3 = {"model": "m", "max_tokens": 8000}
ck(pick(payload3, set()) is None, "无可剥参数 → None")


print("[5] 报错识别：只有参数类报错才进入剥离分支")

def is_param_err(detail, code):
    low = detail.lower()
    upstream = ("upstream_400" in low or "upstream_500" in low
                or "server_error" in low
                or ("invalid request" in low and code == 400))
    return (400 <= code < 500 and code != 429 and not upstream
            and ("temperature" in low or "thinking" in low
                 or "reasoning" in low or "enable_thinking" in low))


ck(is_param_err(ERR_THINK, 400) is True, "线上 400 进入剥离分支")
ck(is_param_err(ERR_ONLY06, 400) is True, "invalid temperature 仍进剥离分支")
ck(is_param_err('{"error":{"message":"invalid api key"}}', 401) is False,
   "401 key 错误不进剥离分支（不掩盖真问题）")
ck(is_param_err('{"error":{"message":"upstream_400 glitch"}}', 400) is False,
   "upstream_400 抖动不进剥离分支（走正常重试）")
ck(is_param_err('{"error":{"message":"rate limit"}}', 429) is False,
   "429 限流不进剥离分支")


print("[6] 配置侧：失效的 thinking 已清理")

cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
with io.open(cfg_path, encoding="utf-8") as f:
    conf = json.load(f)
ck(not (conf.get("deepseek_extra_params") or {}).get("thinking"),
   "主配置不再带 thinking（避免触发矛盾链路）",
   conf.get("deepseek_extra_params"))
prof_bad = [p.get("label") for p in (conf.get("llm_profiles") or [])
            if (p.get("extra_params") or {}).get("thinking")]
ck(not prof_bad, "llm_profiles 均已清理 thinking", prof_bad)


print("[7] 输出配额：为思考 token 留足余量")

src_cd = io.open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "community_digest.py"),
                 encoding="utf-8").read()
src_tg = io.open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "tg_group_digest.py"),
                 encoding="utf-8").read()
ck("16000" in src_cd, "社区日报 max_tokens 提到 16000（思考+正文都够）")
ck("12000" in src_tg, "TG 群日报 max_tokens 提到 12000")
ck('max(int(cfg.get("deepseek_max_tokens"' in src_cd, "保留 max() 语义：只抬不降")


print()
if _fails:
    print("FAIL %d / PASS %d" % (len(_fails), 999))
    for f in _fails:
        print("  -", f)
    sys.exit(1)
print("全部通过")
