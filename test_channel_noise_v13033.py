#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.33：子网频道补充的频道管理噪音清洗回归。

SN130 反例：DC 频道只抓到两条 Kat 的「读置顶帖 / 别刷屏」管理提醒，
模型照单全收写成两条要点 + 小结，占篇幅且没有业务信息。
要求：提示词明确排除、代码层兜底剔除；全是无实质内容时整节不写。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import subnet_research as SR
import community_fetch as CF

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, extra)


# 1) 噪音判定：纯置顶帖/禁刷屏/问候提醒算噪音
NOISE = [
    "Kat(dc) 表示：发帖前务必阅读置顶帖，否则可能被删帖并禁言一天",
    "Kat(dc) 表示：具体含义请查看置顶帖说明",
    "某人(dc) 表示：stop with counting games and greetings, please read pinned posts",
]
GOOD = [
    "Kat(dc) 表示：置顶帖里公布新版本 3.1 已上线，定价 0.2 τ",
    "团队(dc) 表示：近 7 天累计回购 1,296 α",
    "开发(dc) 表示：模型支持 262K 上下文与工具调用",
]
for s in NOISE:
    check("识别噪音：" + s[:16], SR._channel_line_is_noise(s))
for s in GOOD:
    check("不误杀实质：" + s[:16], not SR._channel_line_is_noise(s), s)

# 2) 提示词明确排除频道管理消息、同主题合并
sp = SR._SN_CHANNEL_SUMMARY_PROMPT
check("提示词排除频道管理", "频道管理消息不算有效内容" in sp and "置顶帖" in sp)
check("提示词要求同主题合并", "合并成一条" in sp)

# 3) 端到端：全是噪音 → 整节不写（不写小结、不列原文）
PAYLOAD = {
    "sn": 130,
    "windows": [{"label": "2026-12-04"}],
    "events": [
        {"author": "kat_frenone,备注:Kat", "content": "Please read the pinned posts.",
         "occurredAt": 1796392287000},
        {"author": "kat_frenone,备注:Kat", "content": "Stop with counting games and greetings.",
         "occurredAt": 1796324472000},
    ],
}
META = {"sn": 130, "name": "Unknown"}
CFG = {"research_sn_channel_platform": "discord"}
orig_read = CF.read_sn_channel
try:
    CF.read_sn_channel = lambda *a, **k: PAYLOAD
    out = SR._sn_channel_report_section(
        CFG, 130, "2026-12-05", META, log=lambda *a: None,
        llm=lambda b, sp=None: (
            "Kat(dc) 表示：发帖前务必阅读置顶帖，否则可能被删帖并禁言一天\n"
            "Kat(dc) 表示：具体含义请查看置顶帖说明\n"
            "小结：Kat 强调发帖前须先读置顶规则。"))
    check("全噪音整节不写", out == "", repr(out[:120]))

    # 模型明确回「无」→ 整节不写，不再回退列原文
    out = SR._sn_channel_report_section(
        CFG, 130, "2026-12-05", META, log=lambda *a: None,
        llm=lambda b, sp=None: "无")
    check("模型判无则整节不写", out == "", repr(out[:120]))

    # 有实质内容仍要保留
    out = SR._sn_channel_report_section(
        CFG, 130, "2026-12-05", META, log=lambda *a: None,
        llm=lambda b, sp=None: (
            "Kat(dc) 表示：置顶帖里公布新版本 3.1 已上线，定价 0.2 τ\n"
            "小结：频道公布新版本定价。"))
    check("实质内容仍保留", "🔎" in out and "3.1" in out and "0.2 τ" in out, repr(out[:160]))
finally:
    CF.read_sn_channel = orig_read

print("\n通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
