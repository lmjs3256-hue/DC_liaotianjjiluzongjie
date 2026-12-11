# -*- coding: utf-8 -*-
"""/retry 路由：提问走报告问答、事实反馈走原路（v1.30.42）。

事故：用户刚做完 SN23 投研，/retry「SN23日报里提到的phase 4是什么？」
被旧逻辑的「日报」一票否决判成日报重总结，重跑 212 条消息且完全没碰到投研报告。
本测试锁死三路分派：
  疑问句 + SN + 近期投研报告 → 报告问答（只读报告）
  陈述事实 + SN             → 投研重做（原逻辑）
  改日报 / 引用批评          → 日报重总结（原逻辑）
不依赖真实 key 与网络。
"""
import json
import os
import tempfile

import pipeline as P
import tg_listener as T
import subnet_archive as SA

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


# ===== 1) 路由分派：提问 vs 事实反馈 vs 改日报 =====
cfg = P.load_config()
P._CFG = cfg

# SN23 今天刚做过投研（archive.json 里有 2026-12-06 报告），这些都应命中问答
QA_CASES = [
    "SN23日报里提到的phase 4是什么？",
    "SN23 phase4 是什么意思？",
    "SN23 的 Phase 4 具体指什么",
    "SN23 那个 phase 4 是谁提出的？",
]
for fb in QA_CASES:
    # 档案里的报告日期固定，放宽时间窗避免测试随真实日期流逝而失败
    ck(T._research_question_sn(fb, within_hours=24 * 365) == 23, "提问走问答：%s" % fb[:24])

# 陈述事实（非疑问句）→ 不命中问答，仍走原来的投研重做
FACT_CASES = [
    "SN23 已改名为 Zils，报告名字错了",
    "SN23 是团队宣布转型，不是跑路",
    "SN23 的 phase 4 应补充官方原文链接",
]
for fb in FACT_CASES:
    ck(T._research_question_sn(fb) is None, "事实反馈不进问答：%s" % fb[:24])
ck(T._research_sn_of_feedback("SN23 已改名为 Zils", within_hours=24 * 365) == 23,
   "事实反馈仍走投研重做（不漏处理）")

# 指向日报本身 / 修改诉求 / 引用批评 → 不进问答
DIGEST_CASES = [
    "今天日报漏了SN23的进展",
    "今天的日报里 SN23 是什么情况？",
    "SN23日报里 phase 4 写错了，漏了时间表",
    "“SN23 因 orange 未买入”这句话表述有问题",
]
for fb in DIGEST_CASES:
    ck(T._research_question_sn(fb) is None, "日报相关不进问答：%s" % fb[:24])

# 没有近期报告的子网 → 不命中问答（避免拿旧报告答非所问）
ck(T._research_question_sn("SN999 这个 phase 是什么？") is None, "无投研报告的子网不进问答")

# ===== 2) research_qa 只读报告原文 + 一次 LLM，不重跑日报/投研 =====
tmp = tempfile.mkdtemp(prefix="qa_test_")
arc_dir = os.path.join(tmp, "archive")
os.makedirs(os.path.join(arc_dir, "SN7"), exist_ok=True)
BODY = ("🎯 项目介绍：SN7 做去中心化存储。\n"
        "🗓 重要事件时间线：2026-12-05 官方宣布 Phase 9 上线测试网。\n"
        "💰 收入与回购：本期无收入披露。\n")
with open(os.path.join(arc_dir, "SN7", "archive.json"), "w", encoding="utf-8") as f:
    json.dump({"sn": 7, "name": "testnet", "reports": [
        {"date": "2026-12-05", "body": BODY, "file": "research_2026-12-05.md"}]}, f)
with open(os.path.join(arc_dir, "SN7", "research_2026-12-05.md"), "w", encoding="utf-8") as f:
    f.write(BODY)

orig_getdir = SA.get_arc_dir
orig_llm = P.call_deepseek
orig_push = (P.push_feishu, P.push_telegram)
captured = {}
try:
    SA.get_arc_dir = lambda cfg: arc_dir
    P.call_deepseek = lambda cfg, text, system_prompt=None, tries=3: (
        captured.setdefault("text", text),
        captured.setdefault("sys", system_prompt),
        "Phase 9 是 SN7 的测试网上线阶段（2026-12-05 官方宣布）。")[2]
    pushed = []
    P.push_feishu = lambda cfg, t, d, **kw: pushed.append(("feishu", t, d))
    P.push_telegram = lambda cfg, t, d, **kw: pushed.append(("tg", t, d))
    title, answer, day = P.research_qa({}, "7", "SN7 的 Phase 9 是什么？", targets=["tg"])
finally:
    SA.get_arc_dir = orig_getdir
    P.call_deepseek = orig_llm
    P.push_feishu, P.push_telegram = orig_push

ck(day == "2026-12-05", "取最近一份投研报告日期")
ck("Phase 9" in captured.get("text", "") and "2026-12-05" in captured.get("text", ""),
   "把报告原文喂给模型")
ck("SN7 的 Phase 9 是什么" in captured.get("text", ""), "把用户问题喂给模型")
ck("报告原文" in captured.get("sys", "") and "不编造" in captured.get("sys", ""),
   "系统提示要求只基于报告、不编造")
ck("Phase 9" in answer, "返回模型答案")
ck(len(pushed) == 1 and pushed[0][0] == "tg", "只推指定渠道 tg（不双推）")
ck("报告问答" in title and "SN7" in title, "标题带 SN 与问答标识")

# ===== 3) 无报告 / 空问题兜底 =====
try:
    P.research_qa({}, "7", "x", targets=[])
    P.call_deepseek = lambda *a, **k: ""
    P.research_qa({}, "7", "x", targets=[])
    ck(False, "空回答应报错")
except RuntimeError:
    ck(True, "空回答报错不推送")
finally:
    P.call_deepseek = orig_llm

# pipeline / TG 注册
src = open(P.__file__, encoding="utf-8").read()
ck('"research_qa"' in src and 'args.mode == "research_qa"' in src, "pipeline 注册 research_qa mode")
tsrc = open(T.__file__, encoding="utf-8").read()
ck("_research_question_sn" in tsrc and "run_report_qa" in tsrc, "TG 注册报告问答分派")
ck("def research_qa" in src and "_QA_SYSTEM_PROMPT" in src, "问答函数与专用提示词存在")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
if FAIL:
    raise SystemExit(1)
