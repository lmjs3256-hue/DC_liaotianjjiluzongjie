# -*- coding: utf-8 -*-
"""v1.30.52 回归（用户 12-09 要求）：

1) 子网重要事件跟踪报告「当前数据」板块增加「矿工神经元」行（照抄 Neurons 数值，
   不带来源标记、不带「满员/需 burn」等括号解释）；
2) 收入模块「排放开关」「gamma支付开关」行尾省略 [taostats API]，只写 开/关/未记录；
   gamma支付明细的 [taostats API] 保留（用户只要求开关省掉）。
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


sp = R.research_prompt(14)

# ---- 1. 当前数据：价格 + 矿工神经元两行 ----
seg = sp.split("**📊 当前数据**")[1].split("**💰 收入与回购**")[0]
check("提示词当前数据要求两行", "**当前价格** + **矿工神经元**" in seg)
check("提示词当前价格格式", "当前价格：0.002504 τ`" in seg)
check("提示词矿工神经元格式", "矿工神经元：256 / 256`" in seg)
check("提示词神经元照抄Neurons", "Neurons" in seg and "已注册 / 上限" in seg)
check("提示词神经元无来源标记", "不写来源标记" in seg)
check("提示词神经元无满员解释", "满员/需 burn" in seg)
check("提示词神经元未获取兜底", "矿工神经元：未获取" in seg)
check("报告四问含矿工神经元", "有多少矿工神经元（当前数据）" in sp)
check("禁止事项改为两行", "只留当前价格和矿工神经元那两行" in sp)
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "subnet_research.py"), encoding="utf-8").read()
check("压缩保护含矿工神经元", "「当前价格」「矿工神经元」两行" in src
      and "永远不许删" in src)


# ---- 2. 开关行去掉 [taostats API] ----
inc = {
    "ok": True, "owner_cut_pct": "18.00", "owner_tao": "2.91",
    "owner_alpha": "1296", "daily_tao": "16.15", "daily_alpha": "7200",
    "owner_pct": "18.00", "miner_pct": "33.00", "validator_pct": "49.00",
    "chain_flags": {"ok": True, "emission_enabled": True, "gamma_enabled": False,
                    "gamma_minted": 0, "gamma_spent": 0, "gamma_outstanding": 0,
                    "alpha_burned_for_gamma": 0},
}
txt, snap = R.income_block(inc)
check("排放开关只写开", "- 排放开关：开\n" in txt)
check("gamma开关只写关", "- gamma支付开关：关\n" in txt)
check("排放开关行无来源标记", "- 排放开关：开 [taostats API]" not in txt)
check("gamma开关行无来源标记", "- gamma支付开关：关 [taostats API]" not in txt)
check("gamma明细仍带API标记", "gamma支付明细：" in txt and "[taostats API]" in txt)
check("提示词排放开关无标记", "- 排放开关：开`" in sp)
check("提示词gamma开关无标记", "- gamma支付开关：开`" in sp)
check("提示词明确行尾不写来源", "行尾不写任何来源标记" in sp)

# 关 / 未记录 / 未获取三态同样无标记
for label, kw, want in (
    ("关态", {"emission_enabled": False, "gamma_enabled": False}, "- 排放开关：关\n"),
    ("未记录态", {"emission_enabled": None, "gamma_enabled": None}, "- 排放开关：未记录\n"),
):
    cf = dict(inc["chain_flags"])
    cf.update(kw)
    t, _ = R.income_block(dict(inc, chain_flags=cf))
    check(label + "排放无标记", want in t and "[taostats API]" not in t.split("排放开关")[1].split("\n")[0])

t_no, _ = R.income_block(dict(inc, chain_flags={"ok": False, "err": "接口未返回"}))
check("未获取排放无标记", "- 排放开关：未获取（接口未返回）——不得编造，如实写未获取\n" in t_no)
check("未获取gamma开关仍有开关词", "gamma支付开关：未获取" in t_no)

# audit_sources：无标记的开关行不因网页版 taostats 失败被误判
fake = {"taostats": {"ok": False, "err": "网页失败"}, "bittensor.ai": {"ok": True}}
d = "- 排放开关：开\n- gamma支付开关：开\n- other [taostats]\n"
_, hits = R.audit_sources(d, fake)
check("无标记开关行不被audit判失败", len(hits) == 1 and "[taostats]" in hits[0][1])

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
