# -*- coding: utf-8 -*-
"""v1.30.44 回归：投研「当日社区动态」提炼输出闸门，防工具调用协议污染进报告。

2026-12-07 事故：SN118 报告的「📢 当日社区动态」写成
「我会先确认每条线索…|open|tools|sep||open|call tool="exec_command"…|close|message|sep|」——
kimi-k3.1-pro 偶发把 tool-call 协议 token 当正文吐出，逐行清洗的 `[<>]` 去除还帮它脱壳，
污染行一路进报告。整份报告正文闸门（五段骨架齐）拦不住这种小节级污染。
修复：在 _people_summary_block 清洗前加整段闸门 + 行级格式闸门。
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import subnet_research as R

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, extra)


# 事故原文（从 SN118 报告逐字提取）
POLLUTED = ('我会先确认每条线索是否明确指向 SN118 Ditto，再按人物和发言类型压缩成短句。'
            '|open|tools|sep||open|call tool="exec_command" index="1"|sep||open|argument '
            'key="cmd" type="string"|sep|pwd && rg --files -g \'AGENTS.md\'|close|argument|sep|'
            '|close|call|sep||close|tools|sep||close|message|sep|')
POLLUTED_ANGLE = ('<|open|>tools<|sep|><|open|>call tool="TaskCreate" index="1"'
                  '<|sep|><|open|>argument key="subject" type="string"<|sep|>整理日报'
                  '<|close|>argument<|close|>call')
GOOD = ['const(X) 表示：任意 agent 可经 MCP 迁移到 Ditto，一条 prompt 重建自身并带走知识。',
        'cats(X) 转推 @MSBIntel：Ditto 打开云电脑在 Google Flights 查航班并用 FlightAware 复核。']
GOOD_NO_SOURCE = ['const 表示：先确认每条线索是否明确指向本子网再压缩成短句。']

# ---- 1. 整段闸门 ----
check("拦截：事故污染原文", not R._people_summary_output_ok(POLLUTED))
check("拦截：原生tool token", not R._people_summary_output_ok(POLLUTED_ANGLE))
check("拦截：纯自述无提炼行", not R._people_summary_output_ok("我会先确认每条线索是否明确指向本子网，再逐条提炼。"))
check("拦截：空输出", not R._people_summary_output_ok(""))
check("拦截：无动词散句", not R._people_summary_output_ok("- 一些关于 Ditto 的消息\n- 另一些说法"))
check("放行：正常提炼行", R._people_summary_output_ok("\n".join(GOOD)))
check("放行：漏写来源的合法行", R._people_summary_output_ok("\n".join(GOOD_NO_SOURCE)))

# ---- 2. token 正则覆盖各变体 ----
for tok in ['|open|', '|sep|', '|close|', 'call tool="exec_command"',
            'argument key="cmd"', '<|im_start|>', 'tool_calls=', 'function_call']:
    # 前后用空格制造 \\b 边界（中文是 word 字符，紧贴会吞掉边界）
    check("token特征：" + tok[:18], bool(R._LLM_TOOL_TOKEN_RE.search(" %s " % tok)))

# ---- 3. 行级闸门：混合输出含协议残留 → 整段判失败（设计如此，回退从略）----
mixed = ("我会先确认每条线索是否明确指向 SN118 Ditto，再按人物和发言类型压缩成短句。\n"
         + "|open|tools|sep||open|call tool=\"exec_command\"|close|call\n"
         + "\n".join(GOOD))
check("混合输出含协议残留整段判失败", not R._people_summary_output_ok(mixed))
check("自述行被识别", bool(R._PEOPLE_META_LINE_RE.search("我会先确认每条线索是否明确指向本子网")))
check("协议行被识别", bool(R._LLM_TOOL_TOKEN_RE.search('|open|tools|sep||open|call tool="x"')))
check("合法行不带自述标记", not R._PEOPLE_META_LINE_RE.search(GOOD[0]))
check("合法行不带协议标记", not R._LLM_TOOL_TOKEN_RE.search(GOOD[0]))

# ---- 4. 收尾格式正则：合法行命中、垃圾行不命中 ----
check("收尾正则命中正常行", bool(R._PEOPLE_SUMMARY_ROW_RE.search(GOOD[0])))
check("收尾正则命中转推行", bool(R._PEOPLE_SUMMARY_ROW_RE.search(GOOD[1])))
check("收尾正则命中无来源行", bool(R._PEOPLE_SUMMARY_ROW_RE.search(GOOD_NO_SOURCE[0])))
check("收尾正则不命中污染行", not R._PEOPLE_SUMMARY_ROW_RE.search(POLLUTED))

# ---- 5. 清洗链路：确认 `[<>]` 去除会把 <|open|> 变成 |open|（事故根因），闸门在清洗前 ----
washed = re.sub(r"[<>]", "", POLLUTED_ANGLE)
check("洗壳后仍被token正则拦截", bool(R._LLM_TOOL_TOKEN_RE.search(washed)), washed[:60])

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
