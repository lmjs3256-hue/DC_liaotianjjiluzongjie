#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.26：TG 群日报正文闸门回归。

2026-12-04 事故：kimi-k3.1-pro 把飞书 API 响应 JSON 当正文吐出（38 token），
TG 群日报没有正文闸门，废稿直接落盘并推送飞书+TG。
本测试确保：
  1) API 响应残片 / 工具调用标记 / 元说明 / 残篇一律判为非法正文；
  2) 正常 TG 群日报（含板块标题）判为合法；
  3) 闸门不过时 run_tg_group_day 抛错，不覆盖旧稿、不推送。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_group_digest as T

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, extra)


BAD = [
    ('API响应JSON', '[{"type":"text","text":"{\\"status\\":\\"success\\",\\"error_code\\":0,'
                    '\\"errmsg\\":\\"\\",\\"res_raw\\":\\"\\",\\"err_url\\":\\"\\"}"}]'),
    ('工具调用标记', '<|open|>tools<|sep|><|open|>call tool="TaskCreate" index="1"'
                  '<|sep|><|open|>argument key="subject" type="string"<|sep|>整理日报<|close|>argument<|close|>call'),
    ('元说明', '我已将当日 71 条相关消息梳理成日报，下面开始生成：') ,
    ('残篇', '**🔥 群内热点**\n- 一条没写完的要点'),
    ('空稿', ''),
]
GOOD = [
    ('正常稿', '**🔥 群内热点**\n'
             '- **SN44 Score**：Alchemist 称该子网上周涨幅明显，关注后续公告落地情况。\n'
             '- **SN74 Gittensor**：Perez 表示 7 日涨幅超过六成，但会等公告后再决定是否深入。\n\n'
             '**💬 分群讨论**\n'
             '- Subnet Summer - τ：SydneyTammy 讨论部分功能已上线，BM 补充 SN3 也曾遭遇类似问题。\n'
             '- Hanlin.AI：群友围绕抗量子钱包的上手步骤展开讨论，关注实际可用性与签名兼容性。\n\n'
             '**💡 一句话总结**\n群内主线从扩容预期转向真实落地进度与项目安全性。'),
    ('含推文核实', '**🔥 群内热点**\n'
               '- **SN79 MVTRX**：群里集中讨论其十一月发布的 13 项进展，涉及软件与量化研究。\n\n'
               '**🔗 推文核实**\n'
               '- Alchemist 转发 SubnetSummerTAO 的推文，内容介绍如何在 Bittensor 上创建抗量子签名钱包，'
               '步骤清晰；热度浏览 2820、评论 3、赞 25、转发 11，可见评论主要询问兼容细节。\n\n'
               '**💡 一句话总结**\n抗量子钱包与项目月度进展是当天群里最实在的两条线索。'),
]

for name, text in BAD:
    check("拦截：" + name, not T._looks_like_tg_group_body(text), repr(text[:60]))
for name, text in GOOD:
    check("放行：" + name, T._looks_like_tg_group_body(text), repr(text[:60]))

# 闸门失败时 run_tg_group_day 抛错且不落盘/推送
import pipeline as P
_orig_llm, _orig_fetch, _orig_out = P.call_llm, None, None
try:
    import tg_group_fetch as TGF
    _orig_fetch = TGF.fetch_day
    _orig_out = T._out_dir
    bad = BAD[0][1]
    P.call_llm = lambda *a, **k: bad
    TGF.fetch_day = lambda day, cfg, **k: {
        "events": [{"groupId": "1002480957486", "groupName": "Subnet Summer - τ",
                    "author": "tester", "content": "SN44 is up 20% today", "timestamp": 1}],
        "bounds": {}, "stats": {}}
    T._out_dir = lambda cfg=None: os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_tg_gate_out")
    thrown = False
    try:
        T.run_tg_group_day({}, "2026-12-03", log=lambda *a: None, push=True,
                           group_id="1002480957486")
    except RuntimeError as e:
        thrown = "连续两次" in str(e)
    check("废稿触发闸门并拒绝推送", thrown)
    check("废稿未落盘", not os.path.exists(os.path.join(T._out_dir(), "tg_group_2026-12-03_1002480957486.digest.txt")))
finally:
    P.call_llm = _orig_llm
    if _orig_fetch is not None:
        TGF.fetch_day = _orig_fetch
    if _orig_out is not None:
        T._out_dir = _orig_out

# SN 编号统一：中文圈号（①②④）后紧跟正确写法，不能再补一次编号
_names = {"44": "Score", "74": "Gittensor"}
check("①SN44 Score 不重复编号",
      T.normalize_sn_names("①SN44 Score 代币机制", _names) == "①SN44 Score 代币机制",
      T.normalize_sn_names("①SN44 Score 代币机制", _names))
check("②SN74 Gittensor 不重复编号",
      T.normalize_sn_names("②SN74 Gittensor 行情", _names) == "②SN74 Gittensor 行情")
check("裸 SN44 仍补编号名",
      T.normalize_sn_names("SN44", _names) == "SN44 Score")

# v1.30.27：分群讨论改为社区日报式「人物：观点一句话」——提示词不得再要三段式
sp = T.TG_GROUP_SYSTEM_PROMPT
check("提示词不再要求三段式", "必须凑齐三段" not in sp and "每条讨论必须同时有" not in sp
      and "人物一句话" in sp)
check("提示词要求讨论归集", "归集到同一条" in sp and "人物与观点" in sp)
check("提示词要求提问必带答复", "提问必带答复状态" in sp and "无人回复" in sp)
_in = T.build_input(
    {"events": [{"groupId": "1", "groupName": "g", "author": "a@u",
                 "content": "SN44 is up today", "occurredAt": 1}],
     "bounds": {}, "day": "2026-12-03"}, {})[0]
check("输入含讨论归集提示", "讨论归集" in _in)
check("输入含提问答复提示", "提问必带答复" in _in and "无人回复" in _in)

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
