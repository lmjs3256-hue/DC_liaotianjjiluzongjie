# -*- coding: utf-8 -*-
"""v1.30.44 回归：「收入与回购」区分链上排放收入 vs 外部收入。

2026-12-07 用户要求：链上 emission（协议补贴）不是产品营收，报告必须分开写，
不能让读者误以为子网有真实商业收入。bittensor.ai/dtaoscan 只披露前者，
后者须如实标注未获取（或社区线索标 ⚠️未验证）。
"""
import os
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


INC = {
    "ok": True, "owner_cut_pct": "18.00", "owner_tao": 2.91, "owner_alpha": 1296,
    "daily_tao": 16.15, "miner_pct": "33.00", "validator_pct": "49.00", "owner_pct": "18.00",
    "protocol_buy": {"days": 30, "sum": 0, "avg": 0, "active_days": 0, "zero_days": 30,
                     "first": "2026-11-07", "last": "2026-12-06", "half_early": 0, "half_late": 0},
    "ob": {"burn_alpha_30d": 0, "pool_alpha_30d": 0},
}
txt, snap = R.income_block(INC)

# ---- 1. 数据输入块：两类口径都在、明确区分 ----
check("输入块含链上排放收入行", "链上排放收入" in txt and "2.91 τ/日" in txt)
check("标明协议补贴非产品营收", "协议补贴非产品营收" in txt)
check("输入块含外部收入行", "外部收入：未获取" in txt)
check("外部收入如实未获取不解释", "外部收入：未获取" in txt and "不披露链外客户营收" not in txt)
check("口径硬区分说明存在", "收入分两类" in txt and "绝不能混为一谈" in txt)
check("明禁相加/冒充", "不得拿链上 emission 冒充外部营收" in txt and "不得把两者相加" in txt)
check("社区线索须标未验证", "⚠️未验证" in txt)
check("对比指标改名链上排放", any("链上排放收入" in str(m) for m in R._INCOME_METRICS))

# ---- 2. 提示词：要求报告分两类写 ----
sp = R.RESEARCH_SYSTEM_PROMPT
check("提示词要求收入分两类", "收入必须分两类写" in sp and "各写一行、分开标注" in sp)
check("提示词禁把emission说成营收", "严禁" in sp and "真实商业收入" in sp)
check("提示词禁相加", "把两者相加" in sp)
check("提示词示例用链上排放收入", "链上排放收入：<font" in sp)
check("提示词外部收入只写未获取", "只写「未获取」三个字，不要任何解释" in sp)

# ---- 3. 快照字段不变（不破坏历史对比） ----
check("快照仍记owner_tao", "owner_tao" in (snap or {}))
check("快照不含外部收入字段", "external_revenue" not in (snap or {}))

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
