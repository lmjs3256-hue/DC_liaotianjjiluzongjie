# -*- coding: utf-8 -*-
"""立场归属专项核查闸门（v1.30.57）。

事故：2026-12-09 日报写「Cats 称 Const 认可 SN116」，但 Cats 本人原话是
「It's dumb on Const part.」「Const gotta be reasonable about this nonsense.」
（强烈反对）；说 Const 认可的是 daanish/Pineapple/Xzistance 且都是 apparently 转述，
当天频道没有 Const 本人表态原话。用户如果没有了解 Cats 的言论就会被误导。

本测试锁死（源头提示词 + 生成后闸门双保险）：
  1. 日报生成提示词含「立场归属与转述」硬规则 + 真实事故反例；
  2. 校对轮 VERIFY_PROMPT 含第 9 条立场专项；
  3. 专项闸门提示词聚焦「说话人/转述vs本人/极性」三类 + 事故反例；
  4. 闸门抓到张冠李戴 → 返回修正稿（changed=True）；
  5. 闸门判「核查通过」→ 保留原稿（changed=False），不误改；
  6. 闸门输出元说明/残篇/缩水/扩写/报错 → 一律软回退原稿；
  7. config.stance_verify_pass=false → 跳过闸门；
  8. generate_digest / resummarize_with_feedback 两条路径均已接入闸门。
不依赖真实 key 与网络。
"""
import pipeline as P

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


# ===== 1) 源头提示词硬规则 =====
sp = P.SYSTEM_PROMPT
ck("8e." in sp and "立场归属与转述" in sp, "日报提示词含 8e 立场归属硬规则")
ck("当事人本人" in sp and "第三方转述" in sp, "硬规则区分本人表态与第三方转述")
ck("明确反对/批评的，绝不能写成他认可" in sp, "硬规则禁止把反对者写成认可者")
ck("Cats 称 Const 认可" in sp and "It's dumb on Const part." in sp,
   "硬规则内置本次真实事故反例")

# ===== 2) 校对轮提示词 =====
vp = P.VERIFY_PROMPT
ck("立场归属与转述" in vp and "Cats 称 Const 认可" in vp,
   "校对轮含第 9 条立场专项 + 事故反例")

# ===== 3) 专项闸门提示词 =====
svp = P.STANCE_VERIFY_PROMPT
for kw in ("说话人对不对", "本人表态还是第三方转述", "极性对不对",
           "Cats 称 Const 认可", "未经本人证实", "核查通过"):
    ck(kw in svp, "闸门提示词含要点：" + kw)

# ===== 4/5/6) 闸门行为：mock call_llm =====
orig_llm = P.call_llm
orig_log = P.log
P.log = lambda *a, **k: None

DRAFT = ("**🔥 必读重点**\n"
         "- ⚠️ **SN116 Carbon** 被群内指把矿工排放转给质押者并承诺高年化收益率，引发争议："
         "**Cats**称**Const**对此认可，SN116 新政策获背书，群内多人随后围绕该机制展开讨论。\n"
         "- 📌 **SN53 engy** 当晚被多人看好，**Banana**称将超越 **SN64 Chutes**，"
         "**Pineapple**称其为最明显的选择，另有群友持不同意见。\n"
         "\n**👥 重要人物观点**\n"
         "- **Cats**：认可 Const 的 SN116 政策，并就此与群内其他人交换看法。\n"
         "- **Banana**：看好 SN53 engy，认为其有清晰商业逻辑、估值被低估。\n"
         "\n**📎 其他细节**\n"
         "- 群内另有人提到 SN10 的高年化收益率调侃，以及 SN41 的抽奖设想。\n"
         "\n**💡 一句话总结**\n"
         "- SN116 获 Cats 认可，SN53 engy 被看好。")

FIXED = ("**🔥 必读重点**\n"
         "- ⚠️ **SN116 Carbon** 被群内指把矿工排放转给质押者并承诺高年化收益率，引发争议："
         "**Cats**直斥 SN116 新政策「荒唐」、强烈反对；**Const** 是否批准仅 **daanish**/"
         "**Pineapple**/**Xzistance** 以 apparently 转述（未经本人证实），当天频道无 Const 本人表态原话。\n"
         "- 📌 **SN53 engy** 当晚被多人看好，**Banana**称将超越 **SN64 Chutes**，"
         "**Pineapple**称其为最明显的选择，另有群友持不同意见。\n"
         "\n**👥 重要人物观点**\n"
         "- **Cats**：强烈反对 SN116 新政策，直斥其操纵排放、荒唐。\n"
         "- **Banana**：看好 SN53 engy，认为其有清晰商业逻辑、估值被低估。\n"
         "\n**📎 其他细节**\n"
         "- 群内另有人提到 SN10 的高年化收益率调侃，以及 SN41 的抽奖设想。\n"
         "\n**💡 一句话总结**\n"
         "- SN116 引发争议，Cats 强烈反对；SN53 engy 被看好。")

TB = "【原始聊天记录】Cats: It's dumb on Const part."

# 抓到错误 → 修正稿
P.call_llm = lambda cfg, text, system_prompt=None, tries=3, budget=None: FIXED
got, changed = P.stance_attribution_verify({}, TB, DRAFT, tag="t")
ck(changed is True and "强烈反对" in got and "Cats称Const对此认可" not in got,
   "闸门抓到张冠李戴→返回修正稿 changed=True")

# 核查通过 → 保留原稿
P.call_llm = lambda cfg, text, system_prompt=None, tries=3, budget=None: "核查通过"
got, changed = P.stance_attribution_verify({}, TB, DRAFT, tag="t")
ck(changed is False and got == DRAFT, "闸门判核查通过→保留原稿不误改")

# 元说明 → 软回退
meta = "【校对说明】发现 1 处错误：用户原稿 Cats 称 Const 认可，AI 输出 ... 校对结论：必须修正"
P.call_llm = lambda cfg, text, system_prompt=None, tries=3, budget=None: meta
got, changed = P.stance_attribution_verify({}, TB, DRAFT, tag="t")
ck(changed is False and got == DRAFT, "闸门输出元说明→软回退原稿")

# 残篇 → 软回退
P.call_llm = lambda cfg, text, system_prompt=None, tries=3, budget=None: "一句话而已"
got, changed = P.stance_attribution_verify({}, TB, DRAFT, tag="t")
ck(changed is False and got == DRAFT, "闸门输出残篇→软回退原稿")

# 缩水 → 软回退
P.call_llm = lambda cfg, text, system_prompt=None, tries=3, budget=None: "**🔥 必读重点**\n- 太短"
got, changed = P.stance_attribution_verify({}, TB, DRAFT, tag="t")
ck(changed is False and got == DRAFT, "闸门稿缩水→软回退原稿")

# 异常扩写 → 软回退（用不重复的长句子，避免被 dedupe 压回去）
bloat = DRAFT + "\n- 📌 " + ("补充了一段各不相同的独立信息" * 40)
P.call_llm = lambda cfg, text, system_prompt=None, tries=3, budget=None: bloat
got, changed = P.stance_attribution_verify({}, TB, DRAFT, tag="t")
ck(changed is False and got == DRAFT, "闸门稿异常扩写→软回退原稿")

# 抛错 → 软回退
def boom(*a, **k):
    raise RuntimeError("network down")
P.call_llm = boom
got, changed = P.stance_attribution_verify({}, TB, DRAFT, tag="t")
ck(changed is False and got == DRAFT, "闸门调用报错→软回退原稿不影响推送")

# 关闭开关 → 跳过
P.call_llm = lambda cfg, text, system_prompt=None, tries=3, budget=None: FIXED
got, changed = P.stance_attribution_verify({"stance_verify_pass": False}, TB, DRAFT, tag="t")
ck(changed is False and got == DRAFT, "config 关闭立场核查→跳过闸门")

# 传给模型的 payload 必须同时含原文与日报正文
seen = {}
def spy(cfg, text, system_prompt=None, tries=3, budget=None):
    seen["text"] = text
    seen["sys"] = system_prompt
    return "核查通过"
P.call_llm = spy
P.stance_attribution_verify({}, TB, DRAFT, tag="t")
ck("原始聊天记录" in seen.get("text", "") and "必读重点" in seen.get("text", ""),
   "闸门喂给模型的材料含原文+日报正文")
ck(seen.get("sys") == P.STANCE_VERIFY_PROMPT, "闸门用专项提示词")

P.call_llm = orig_llm
P.log = orig_log

# ===== 8) 两条路径接入 =====
import inspect
src_gen = inspect.getsource(P.generate_digest)
ck("stance_attribution_verify" in src_gen, "generate_digest 已接入立场核查闸门")
src_re = inspect.getsource(P.resummarize_with_feedback)
ck("stance_attribution_verify" in src_re, "resummarize_with_feedback 已接入立场核查闸门")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for f in FAIL:
    print("  FAIL:", f)
if FAIL:
    raise SystemExit(1)
