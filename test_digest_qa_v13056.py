# -*- coding: utf-8 -*-
"""/retry 针对日报本身的提问 → 日报问答（v1.30.56）。

事故：2026-12-10 /retry「刚才的日报，必读重点第一条，cats称const认可，表述是否正确，
const表态的原话是什么」被误判成 SN116 报告问答（句里有 116 + 疑问句 + SN116 近期有报告），
跑去读投研报告答非所问（问牛答马）。用户其实问的是日报表述对不对、Const 原话是什么，
答案在日报 + 当天群聊原文里。

用户规则（v1.30.56 同批）：
  - 核查后日报正确（质疑不成立）→ 只回答解释，不重出日报；
  - 核查后日报确实写错（质疑成立）→ 回答后必须自动重出一份日报。

本测试锁死：
  1. 日报本身的表述/原话提问 → 日报问答路由，不读投研报告；
  2. 真正的投研报告提问（SN23 phase4）不被日报问答抢走；
  3. digest_qa 只读日报原文 + 当天群聊原文，喂给模型的材料里没有投研报告；
  4. 提示词要求核查表述、逐字追原话、区分当事人表态与他人转述、输出核查标记；
  5. 核查标记 right→不重出、wrong→重出一份日报，且标记不出现在推送正文。
不依赖真实 key 与网络。
"""
import os
import tempfile

import pipeline as P
import tg_listener as T

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


# ===== 1) 路由分派：日报问答 vs 报告问答 vs 日报重总结 =====
cfg = P.load_config()
P._CFG = cfg

REAL_FB = ("刚才的日报，必读重点第一条，cats称const对此认可，表述是否正确，"
           "cats是非常反对116的新政策的，const表态的原话是什么")
ck(T._is_digest_question(REAL_FB) is True, "真实反馈→日报问答（不再读投研报告）")

DIGEST_QA_CASES = [
    "刚才的日报，必读重点第一条，这句话表述是否正确？",
    "今天日报里 Cats 称 Const 认可 SN116，这个说法对不对？",
    "刚发的日报一句话总结里说 Const 认可，Const 的原话是什么？",
    "这份日报的重要人物观点是不是张冠李戴了？谁说的？",
    "日报必读重点第一条，CATS 真的说过认可吗？",
]
for fb in DIGEST_QA_CASES:
    ck(T._is_digest_question(fb) is True, "日报表述/原话提问→日报问答：%s" % fb[:24])

# 真正的投研报告提问，绝不能被日报问答抢走（v1.30.42 事故回归保护）
REPORT_QA_CASES = [
    "SN23日报里提到的phase 4是什么？",
    "SN23 phase4 是什么意思？",
    "SN23 的 Phase 4 具体指什么",
]
for fb in REPORT_QA_CASES:
    ck(T._is_digest_question(fb) is False, "投研报告提问不被日报问答抢：%s" % fb[:24])
    # 放宽时间窗：测试档案里的报告日期固定，不能随真实时间流逝而失效
    ck(T._research_question_sn(fb, within_hours=24 * 365) == 23,
       "投研报告提问仍走 SN23 报告问答：%s" % fb[:24])

# 非疑问句 / 陈述句反馈不进日报问答（仍走重总结或投研重做）
for fb in ["SN34 是宣布转型不是跑路", "今天日报漏了 SN23 的进展"]:
    ck(T._is_digest_question(fb) is False, "陈述句不进日报问答：%s" % fb[:24])


# ===== 2) digest_qa：只读日报原文 + 当天群聊原文 =====
tmp = tempfile.mkdtemp(prefix="digest_qa_test_")
outdir = os.path.join(tmp, "exports")
os.makedirs(outdir, exist_ok=True)
DAY = "2026-12-09"
DIGEST_BODY = ("**🔥 必读重点**\n"
               "- ⚠️ **SN116 Carbon** 被质疑，**Cats**称**Const**对此认可。\n"
               "**💡 一句话总结**\n- 当天主线是 SN116 高息质押争议。")
with open(os.path.join(outdir, "dtao_%s.digest.txt" % DAY), "w", encoding="utf-8") as f:
    f.write(DIGEST_BODY)

# 群聊原文：Cats 反对、Xzistance 转述（apparently）——正是本次核查的关键原话
ITEMS = [
    (0, "15:55", "Cats", "It's dumb on Const part."),
    (0, "18:40", "Cats", "Const gotta be reasonable about this nonsense."),
    (0, "18:50", "Xzistance", "const has given it a thumbs up apparently"),
]
ANSWER_WRONG = ("日报写错了：Cats 从没说 Const 认可，他的原话是 \"It's dumb on Const part.\"；"
                "\"const has given it a thumbs up apparently\" 是 Xzistance 转述，非 Const 本人原话。"
                "\n<<<CHECK:wrong>>>")

captured = {}
resummon = {"calls": []}


def run_qa(llm_answer):
    """在 mock 环境下跑一次 digest_qa，返回 (title, answer, day)。"""
    cap = {}
    rsm = {"calls": []}

    def fake_llm(cfg, text, system_prompt=None, tries=3):
        cap["text"] = text
        cap["sys"] = system_prompt
        return llm_answer

    def fake_resum(cfg, day, feedback, targets=None):
        rsm["calls"].append((day, feedback, targets))
        return "new digest"

    orig = {
        "HERE": P.HERE, "day_exports": P._day_exports, "overlap": P._overlap_ids_from_prev_day,
        "merge": P.merge_substantive, "llm": P.call_deepseek, "feishu": P.push_feishu,
        "tg": P.push_telegram, "resum": P.resummarize_with_feedback, "qa": P.research_qa,
    }
    pushed = []
    try:
        P.HERE = tmp
        P._day_exports = lambda cfg, day: [{"json": os.path.join(outdir, "dtao_%s.1.json" % day)}]
        P._overlap_ids_from_prev_day = lambda cfg, day, log_fn=None: set()
        P.merge_substantive = lambda paths, exclude_ids=None: ITEMS
        P.call_deepseek = fake_llm
        P.push_feishu = lambda cfg, t, d, **kw: pushed.append(("feishu", t, d))
        P.push_telegram = lambda cfg, t, d, **kw: pushed.append(("tg", t, d))
        P.resummarize_with_feedback = fake_resum
        # 若误走投研报告问答则直接失败
        P.research_qa = lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该读投研报告"))
        result = P.digest_qa({}, REAL_FB, DAY, targets=["tg"])
    finally:
        P.HERE = orig["HERE"]
        P._day_exports = orig["day_exports"]
        P._overlap_ids_from_prev_day = orig["overlap"]
        P.merge_substantive = orig["merge"]
        P.call_deepseek = orig["llm"]
        P.push_feishu, P.push_telegram = orig["feishu"], orig["tg"]
        P.resummarize_with_feedback = orig["resum"]
        P.research_qa = orig["qa"]
    return result, cap, rsm, pushed


# --- 情形 A：核查发现日报确实写错（wrong）→ 回答 + 重出 ---
(title, answer, day), cap, rsm, pushed = run_qa(ANSWER_WRONG)
ck(day == DAY, "返回所问答的日报日期")
ck("SN116 Carbon" in cap.get("text", "") and "对此认可" in cap.get("text", ""), "材料含日报原文那条表述")
ck("It's dumb on Const part." in cap.get("text", ""), "材料含群聊原话（Cats 反对）")
ck("thumbs up apparently" in cap.get("text", ""), "材料含转述原话（apparently）")
ck("重要事件跟踪报告" not in cap.get("text", ""), "材料里没有投研报告")
ck("表述是否正确" in cap.get("text", "") and REAL_FB[:20] in cap.get("text", ""),
   "材料含用户问题")
_sys = cap.get("sys", "")
ck("原话" in _sys and "转述" in _sys, "提示词要求追原话、区分转述")
ck("张冠李戴" in _sys or "安到" in _sys, "提示词要求核查表述是否写错主体")
ck("CHECK" in _sys, "提示词要求输出核查结论标记")
ck("日报写错了" in answer, "返回模型答案")
ck("<<<CHECK" not in answer and ">>>" not in answer, "核查标记不出现在推送正文")
ck("日报问答" in title and DAY in title, "标题带日报问答标识与日期")
ck(len(pushed) == 1 and pushed[0][0] == "tg", "核查解释只推指定渠道 tg（不双推）")
ck(len(rsm["calls"]) == 1, "规则：日报确实写错→自动重出一份日报")
ck(rsm["calls"][0][0] == DAY and "Cats" in rsm["calls"][0][1], "重出时把核查发现作为改写反馈")

# --- 情形 B：核查认为日报正确（right）→ 只解释、不重出 ---
ANSWER_RIGHT = "日报这条没错，Const 的表态确有原文依据。\n<<<CHECK:right>>>"
(title2, answer2, day2), cap2, rsm2, pushed2 = run_qa(ANSWER_RIGHT)
ck("<<<CHECK" not in answer2, "right 情形标记也不出现在正文")
ck(len(rsm2["calls"]) == 0, "规则：日报正确→只解释、不重出日报")
ck(len(pushed2) == 1, "right 情形仍推送解释")

# ===== 3) 注册检查 =====
src = open(P.__file__, encoding="utf-8").read()
tsrc = open(T.__file__, encoding="utf-8").read()
ck('"digest_qa"' in src and 'args.mode == "digest_qa"' in src, "pipeline 注册 digest_qa mode")
ck("def digest_qa" in src and "_DIGEST_QA_SYSTEM_PROMPT" in src, "问答函数与专用提示词存在")
ck("_is_digest_question" in tsrc and "run_digest_qa" in tsrc, "TG 注册日报问答分派")
ck('if _is_digest_question(feedback, day):' in tsrc, "/retry 先判日报问答再判报告问答")
ck("resummarize_with_feedback(cfg, day_str, rewrite_fb" in src, "核查为 wrong 时接自动重出")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
if FAIL:
    raise SystemExit(1)
