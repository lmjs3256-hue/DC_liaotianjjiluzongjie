# -*- coding: utf-8 -*-
"""v1.30.59 回归测试：英文思考草稿闸门 + 畸形初稿缩水兜底修正。

事故背景（2026-12-10 rao/dtt）：kimi-k3.1-pro 输出 15918 字英文思考草稿，
因自言自语提到板块词混过旧正文闸门，校对/核查稿又因「相对畸形初稿缩水」
被丢弃，最终英文草稿被原样推送飞书+TG 6 分片。本测试锁死三层修复。
"""
import os
import re
import sys

import pipeline as P

PASS = 0
FAIL = 0


def ck(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL: %s %s" % (name, extra))


# 英文思考草稿样本：内联常量为准，不依赖可能被更正版覆盖的真实事故文件。
# （2026-12-10 事故稿 rao_2026-12-09.digest.txt 已被中文更正版覆盖，不能再当 BAD 样本。）
_ENGLISH_DRAFT = (
    "I'll respond with the Chinese daily digest strictly per instructions. "
    "Should analyze all messages, ensure full coverage. Potential output structure: "
    "**🔥 必读重点** ... Should include all mentioned 子网. Could be 3000+ Chinese chars. " * 30
)
BAD = "exports/rao_2026-12-09.digest.txt"
_file_text = open(BAD, encoding="utf-8").read() if os.path.exists(BAD) else ""
# 仅当文件确实仍是英文草稿（闸门拦得住）时才用它，否则用内联常量
bad_text = _file_text if (not P._looks_like_daily_body(_file_text) and _file_text) else _ENGLISH_DRAFT
# 正常中文日报样本：用真实健康日报，避免构造重复文本被 sanitize_digest 去重
_GOOD_FILE = "exports/dtao_2026-12-09.digest.txt"
GOOD = (open(_GOOD_FILE, encoding="utf-8").read()
        if os.path.exists(_GOOD_FILE) else
        ("**🔥 必读重点**\n- ⚠️ **SN116 Carbon** 的 Loyalty Vault 把矿工排放导向长期持有者，引发全日争议。\n"
         "- 📌 **consttt** 给出的是有条件初步判断，要求核算，不是无条件批准。\n"
         "\n**👥 重要人物观点**\n- **cats_cr**：强烈反对该新政策，主张应允许短期销毁矿工排放而不受罚。\n"
         "\n**📎 其他细节**\n- **jamisolite** 贴出统计：12月2-9日金库收到约15,977 α、占矿工排放77%。\n"
         "\n**💡 一句话总结**\n- SN116 金库机制引发争议，团队称已整改、批评者要求链上数据核实。") * 6)

# ===== 1) 正文闸门：拦截思考草稿 =====
ck(P._looks_like_daily_body(bad_text) is False, "英文思考草稿被正文闸门拦下")
ck(P._looks_like_daily_body(GOOD) is True, "正常中文日报通过正文闸门")

# 中文占比边界：用纯英文长稿 + 板块词，必须拦
en_only = ("**🔥 必读重点**\n- SN116 emission debate, consttt conditional, cats_cr opposed, "
           "ryanbequette 34 percent floor, jamisolite 77 percent alpha, fitzy0909 challenge.\n") * 40
ck(P._looks_like_daily_body(en_only) is False, "纯英文+板块词仍被拦（中文占比门槛）")

# 思考短语检测：前 400 字命中 2 条即拦，即便中文占比够
think_mix = ("I'll respond with the digest. Should analyze all messages. Should include all subnets. "
             "SN116 争议持续，cats_cr 强烈反对，consttt 要求核算，ryanbequette 称已写入规则。") * 12
ck(P._looks_like_daily_body(think_mix) is False, "自检式英文短语命中 2 条即拦")

# 真实历史日报全部不误伤（只测普通日报，排除 chat/topic/week）
import glob
daily = [p for p in glob.glob("exports/*.digest.txt")
         if re.search(r"(dtao|rao)_\d{4}-\d{2}-\d{2}\.digest\.txt$", os.path.basename(p))]
# 分母里只剔「当日无实质讨论」的占位稿：它不是模型生成的日报，压根不走闸门
# （见 _is_empty_day_notice）。原来这里还按文件名排除了 rao_2026-12-09，
# 但那个文件后来被重总结成了一份 3477 字的正常日报、本身就能过闸门，
# 于是这条硬编码排除就成了永远不生效的死条件——一并删掉。
# 教训：按文件名排除历史事故产物，事故被修好后条件就失效了，而空日出稿又会
# 把测试重新打红（12-22/12-23 就是这么来的）。改成按性质排除，才不随数据变化。
real = [p for p in daily
        if not P._is_empty_day_notice(open(p, encoding="utf-8").read())]
ok = sum(1 for p in real if P._looks_like_daily_body(open(p, encoding="utf-8").read()))
ck(ok == len(real), "历史普通日报全部通过闸门（不误伤）", "ok=%d/%d" % (ok, len(real)))
# 顺带确认占位稿确实被识别成占位稿，而不是被漏判成「坏稿」
_ph = [p for p in daily if P._is_empty_day_notice(open(p, encoding="utf-8").read())]
ck(all(not P._looks_like_daily_body(open(p, encoding="utf-8").read()) for p in _ph),
   "占位稿按性质排除（不是硬编码文件名），共 %d 个" % len(_ph))

# ===== 2) 畸形初稿下校对稿不被误判缩水 =====
P.log = lambda *a, **k: None
_HEALTHY_FIX = GOOD
_MALFORMED_DRAFT = bad_text
_llm_calls = []


def fake_llm(cfg, text, system_prompt=None, tries=3, budget=None):
    _llm_calls.append(system_prompt or "")
    return _HEALTHY_FIX


P.call_llm = fake_llm
cfg = {"digest_max_chars": 1600, "llm_verify_pass": True, "stance_verify_pass": True}

# 校对轮：畸形英文初稿 + 健康中文校对稿 → 应采纳校对稿
fixed = P.polish_digest(cfg, "原文块", _MALFORMED_DRAFT)
ck(fixed == _HEALTHY_FIX, "畸形初稿下健康校对稿被采纳（未被缩水保护丢弃）")

# 立场核查：畸形英文初稿 + 健康中文核查稿 → 应采纳
fixed2, changed = P.stance_attribution_verify(cfg, "原文块", _MALFORMED_DRAFT, tag="t")
ck(fixed2 == _HEALTHY_FIX and changed is True, "畸形初稿下健康核查稿被采纳")

# 校对轮自身也过闸门：若模型给的校对稿还是英文草稿，必须拒绝、保留初稿
P.call_llm = lambda cfg, text, system_prompt=None, tries=3, budget=None: bad_text
kept = P.polish_digest(cfg, "原文块", GOOD)
ck(kept == GOOD, "校对稿是英文草稿时保留初稿（校对稿也过闸门）")

# ===== 3) 初稿阶段的闸门重试（generate_digest 路径）=====
# 第一次返回英文草稿，第二次（严格指令）返回健康稿 → 应成功出稿
seq = {"n": 0}


def seq_llm(cfg, text, system_prompt=None, tries=3, budget=None):
    seq["n"] += 1
    if seq["n"] == 1:
        return bad_text
    return GOOD


P.call_llm = seq_llm
P.call_deepseek = lambda cfg, text, system_prompt=None, tries=3: P.call_llm(cfg, text, system_prompt, tries)
# 关掉后续校对/核查/压缩/子网兜底对结果的改写，专测初稿闸门
P.polish_digest = lambda cfg, tb, d: d
P.stance_attribution_verify = lambda cfg, tb, d, tag="": (d, False)
P.compress_digest = lambda cfg, d, *a, **k: d
P.subnet_mentions = lambda items: {}
P._ensure_subnets_covered = lambda cfg, tb, d, m, **k: (d, False)
P.scrub_unsupported_links = lambda d, items: (d, False)
P.finalize_daily_digest = lambda d, log=None: d
# v1.30.90：generate_digest 末尾新增「子网补写后收尾裁剪」，同样要关掉。
# 真实稿 GOOD 有 3495 字、超过 1600 软上限，它会真的把稿子裁到 1939 字，
# 让 `out == GOOD` 这条断言失败——而本测试要验证的是「初稿闸门有没有重试」，
# 不是裁剪行为（裁剪见 test_trim_importance_v13090.py）。
P.trim_to_limit = lambda d, hi, log_fn=None: d
out = P.generate_digest(cfg, "原文块", "提示词", [])
ck(out == GOOD, "初稿是英文草稿时重试得到健康稿")
ck(seq["n"] >= 2, "初稿闸门触发了严格指令重试")

# 两次都返回英文草稿 → 应抛错拒绝推送
P.call_llm = lambda cfg, text, system_prompt=None, tries=3, budget=None: bad_text
P.call_deepseek = lambda cfg, text, system_prompt=None, tries=3: bad_text
try:
    P.generate_digest(cfg, "原文块", "提示词", [])
    ck(False, "连续两次英文草稿应抛错拒绝推送")
except RuntimeError as e:
    ck("拒绝推送" in str(e) or "正文" in str(e), "连续两次英文草稿抛错拒绝推送")

print("PASS %d / FAIL %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
