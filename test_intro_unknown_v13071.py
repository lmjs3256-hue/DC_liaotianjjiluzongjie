#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.71：项目介绍复核输出自我陈述/空话时直接写「未知」。

SN43 2026-12-15 重要事件跟踪报告的事故：
  复核模型输出「我将以 Graphite 官方 GitHub README 为主要依据，结合素材中可核实的信息，
  提炼一句具体、客观的中文项目介绍，避免…」——没有业务信息，却混过了旧的
  长度/中文数闸门，被当成项目介绍写进报告并推送。

新口径：从复核输出里挑第一句真正带业务信号的介绍；全是自我陈述/空话就写「未知」，
不重试、不拼凑字数。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pipeline as P
import subnet_research as SR

PASS = []
FAIL = []


def ck(cond, name, extra=""):
    (PASS if cond else FAIL).append(name)
    if not cond:
        print("FAIL", name, extra)


SN43_RAW = (
    "我将以 Graphite 官方 GitHub README 为主要依据，结合素材中可核实的信息，"
    "提炼一句具体、客观的中文项目介绍，避免笼统口号、项目名重复和未经证实的推断。"
)
REAL_INTRO = "为创作者撮合品牌营销任务，按效果结算并回购平台代币"

ck(P.__version__ in ("1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77"), "流水线版本 v1.30.71+")
ck(SR._INTRO_UNKNOWN == "未知", "未知占位符统一")
ck(not SR._intro_is_concrete(SN43_RAW), "SN43 自我陈述判为无效介绍")
ck(SR._intro_is_concrete(REAL_INTRO), "具体业务介绍仍可通过")
ck(SR._intro_pick_line(SN43_RAW) == "", "SN43 输出挑不出合格介绍句")
ck(SR._intro_pick_line(SN43_RAW + "\n" + REAL_INTRO) == REAL_INTRO,
   "多行输出可救回后面的有效介绍句", SR._intro_pick_line(SN43_RAW + "\n" + REAL_INTRO))
ck("未知" in SR._BUSINESS_RECHECK_PROMPT and "我" in SR._BUSINESS_RECHECK_PROMPT,
   "提示词明确要求未知与禁止第一人称")

# 与 SN43 同路径：旧描述为空 + README 素材 + 复核吐自我陈述。
meta = {"sn": 43, "name": "Graphite", "desc": "", "url": "", "github": ""}
intro, changed = SR._project_intro_block(
    meta, llm=lambda *a, **k: SN43_RAW,
    text_block="GitHub README 称做去中心化计算网络", readme_intro="README 原文片段",
    log=lambda *a: None)
ck("SN43 Graphite：未知。" in intro, "SN43 项目介绍写未知", intro)
ck("我将" not in intro and "README" not in intro, "自我陈述不进报告", intro)
ck(not changed and not meta.get("desc"), "失败结果不写回档案", (changed, meta))

print("结果：%d PASS / %d FAIL" % (len(PASS), len(FAIL)))
sys.exit(0 if not FAIL else 1)
