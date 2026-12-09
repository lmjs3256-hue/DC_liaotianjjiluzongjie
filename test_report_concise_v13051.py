"""v1.30.51 回归：报告去冗余解释（用户 12-09 要求）。

1) 当前数据板块：只写当前价格数值+单位，不带 [bittensor.ai] 来源、不带多源核对括号；
2) 外部收入未获取：只写「未获取」三字，不解释「数据源不披露」；
3) 近 30 天协议回购：不带具体日期范围；
4) 排查到的冗余：所有者回购「零」不写「不代表没收入…」、跨子网分配不写「与 Gamma 花费分开算」；
5) 保留项：两类收入区分、Owner Cut 概念、机制2 新名词注释、未记录≠关 等仍保留。
"""
import subnet_research as R

OK = [0]
BAD = []


def check(name, cond, detail=""):
    if cond:
        OK[0] += 1
    else:
        BAD.append("%s %s" % (name, detail))


# ---------- 构造带完整数据的 income ----------
inc = {
    "ok": True, "owner_tao": "2.91", "owner_alpha": "1296",
    "owner_cut_pct": "18.00", "daily_tao": "16.15", "daily_alpha": "7200",
    "owner_pct": "18.00", "miner_pct": "33.00", "validator_pct": "49.00",
    "protocol_buy": {"days": 30, "sum": 97.68, "avg": 3.26,
                     "active_days": 16, "zero_days": 14,
                     "first": "2026-11-09", "last": "2026-12-08",
                     "half_early": 33.98, "half_late": 63.70},
    "ob": {"burn_alpha_30d": 0, "pool_alpha_30d": 0,
           "burn_tao_30d": 0, "pool_tao_30d": 0, "pool_share_30d": 0,
           "burn_alpha_life": 0, "pool_alpha_life": 0},
    "chain_flags": {"ok": True, "emission_enabled": True, "gamma_enabled": False,
                    "gamma_minted": 0, "gamma_spent": 0, "gamma_outstanding": 0,
                    "alpha_burned_for_gamma": 0,
                    "gamma_emission_shares": [{"target_netuid": 120, "pct": 12.5}]},
}
txt, snap = R.income_block(inc)

# ---------- 2) 外部收入 ----------
check("外部收入只写未获取", "- 外部收入：未获取" in txt)
check("外部收入不带解释", "不披露链外客户营收" not in txt and "数据源不披露" not in
      txt.split("外部收入：未获取")[1][:40])

# ---------- 3) 协议回购无日期范围 ----------
check("协议回购标注近30天", "协议回购（近 30 天）" in txt)
check("协议回购不带日期区间", "2026-11-09" not in txt and "~ 2026-12-08" not in txt)

# ---------- 4) 排查的冗余 ----------
check("所有者回购零不补充解释", "不代表没收入" not in txt)
check("跨子网分配去掉冗余解释", "与 Gamma 花费分开算" not in txt)
check("跨子网分配保留机制2", "机制2" in txt)

# ---------- 5) 保留项未被误删 ----------
check("两类收入区分仍在", "链上排放收入" in txt and "不是项目卖产品或服务赚的钱" in txt)
check("Owner Cut 概念保留", "Owner Cut" in txt)
check("三方比例保留", "排放比例分配" in txt and "所有者 18.00%" in txt)
check("开关分两行保留", "排放开关：开" in txt and "gamma支付开关：关" in txt)

# ---------- 1) prompt 当前价格格式 ----------
sp = R.research_prompt(14)
check("提示词当前价格不带来源示例", "当前价格：0.002504 τ [bittensor.ai]" not in sp)
check("提示词当前价格新格式", "当前价格：0.002504 τ`" in sp)
check("提示词禁写多源核对括号", "不写括号里的多源核对/精度说明" in sp)
check("提示词外部收入不解释", "只写「未获取」三个字，不要任何解释" in sp)

print("=== %d passed, %d failed ===" % (OK[0], len(BAD)))
for b in BAD:
    print("FAIL:", b)
if BAD:
    raise SystemExit(1)
