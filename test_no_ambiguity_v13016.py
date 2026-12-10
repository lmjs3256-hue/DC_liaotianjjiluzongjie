#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.16 自测：日报标题确定性归一 + 歧义/极性硬规则 + 校对过短重试。"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pipeline as P

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS %s" % name)
    else:
        FAIL += 1
        print("  FAIL %s %s" % (name, extra))


print("=== v1.30.16 日报歧义与结构修复 ===")

bad = ("🔥 核心趋势\n- 一条要点\n\n"
       "⚠\n\n**️ 风险汇总**\n- 另一条要点\n\n"
       "👥 人物观点\n- 某人称某事\n")
fixed = P.sanitize_digest(bad)
check("核心趋势归一为必读重点", "**🔥 必读重点**" in fixed and "核心趋势" not in fixed, fixed)
check("拆行的 ⚠ 合并回标题", "**⚠️ 风险汇总**" in fixed and "\n⚠\n" not in fixed, fixed)
check("其他标题保留", "人物观点" in fixed, fixed)

weekly = "🔥 本周核心趋势\n- 一周主线\n"
check("周报标题不受影响", "本周核心趋势" in P.sanitize_digest(weekly))

check("主提示词含语法指代铁律", "8d. **语法、指代与极性" in P.SYSTEM_PROMPT)
check("校对提示词含歧义核对", "语法、指代与极性" in P.VERIFY_PROMPT)
check("压缩提示词不再写核心趋势",
      "🔥 必读重点、全部小节标题" in P.compress_digest.__doc__ or
      "🔥 必读重点、全部小节标题" in open(os.path.join(HERE, "pipeline.py"), encoding="utf-8").read())
src = open(os.path.join(HERE, "pipeline.py"), encoding="utf-8").read()
check("源码无残留的错误提示语", "🔥 核心趋势、全部小节标题" not in src)

meta = "先读当日消息与反馈，定位 **tao.app、SN44、SN41、SN17** 等事实，再按正确主体改写日报。"
check("元说明不算日报正文", not P._looks_like_daily_body(meta))
check("正常日报算正文", P._looks_like_daily_body(
    "**🔥 必读重点**\n- 一件事的清晰表述，带人名和 SN 编号与依据说明。\n\n"
    "**👥 重要人物观点**\n- 某人称看多，依据是一笔回购已经发生并写进原文。\n\n"
    "**📎 其他细节**\n- 另一个独立细节，同样有明确主体和原文依据，写清楚是谁在什么场景下说了什么，"
    "并且没有跨句使用「其」或「对方」这类模糊指代。\n\n"
    "**💡 一句话总结**\n- 当天主线一句话收束，把最重要的 subnet 与人物观点放在同一句里说清。"))
check("重试提示词要求直接出正文", "不要写任何操作说明" in P._retry_generation_prompt("test"))

# 校对轮只回十几个字：必须重试，不能因为「缩水」直接放弃纠错
draft = ("**🔥 必读重点**\n" + "\n".join("- 第%d条：某人称某子网有进展，原文另有细节说明。" % i
                                            for i in range(12)) + "\n\n"
         "**👥 重要人物观点**\n- 某人称看多某子网，依据是一笔回购。\n")
good = ("**🔥 必读重点**\n- 修正后的一条：Fish 说没人抄底；cicada 回应："
        "如果 Fish 指的是 SN41，可能是大家预期 5gurle 卖掉剩余 Alpha，"
        "且流动性只在少数交易者和机器人间轮转。\n" + "\n".join(
            "- 第%d条补充：某人称某子网有进展，原文另有细节说明。" % i for i in range(8))
        + "\n\n**👥 重要人物观点**\n- **Fish**：称没人抄底，cicada 回应预期卖盘。")
orig_llm = P.call_llm
calls = []
try:
    def fake_llm(cfg, text_block, system_prompt=None, **kw):
        calls.append(system_prompt or "")
        return "OK" if len(calls) == 1 else good
    P.call_llm = fake_llm
    out = P.polish_digest({"llm_verify_pass": True}, "【原文】" + draft, draft)
finally:
    P.call_llm = orig_llm
check("校对过短会重试", len(calls) == 2, len(calls))
check("重试采用严格指令", "上一轮输出过短" in (calls[1] if len(calls) > 1 else ""))
check("重试结果被采用", "如果 Fish 指的是 SN41" in out, out[:200])

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
