# -*- coding: utf-8 -*-
"""v1.30.45/46/49 回归：收入模块链上状态 + 三组排版 + GitHub 组织页解析。

v1.30.46：来源标记改 [taostats API]（独立于网页版 [taostats]），防止 audit_sources
在 src_taostats 网页抓取失败时把这几行误判成「引用失败源」改写成未获取。
v1.30.49：收入模块按「同类放一起」重排为三组（①排放 ②Gamma ③外部收入与回购），
排放开关与 gamma 支付开关拆成两行分别归属①/②组，三方排放比例独立成行。
"""
import json
import re
import sys

import subnet_research as R

ok = 0
bad = []


def check(name, cond):
    global ok
    if cond:
        ok += 1
    else:
        bad.append(name)
        print("FAIL", name)


def base_flags(**kw):
    f = {"ok": True, "emission_enabled": True, "gamma_enabled": True,
         "gamma_minted": 2.06, "gamma_spent": 2.06, "gamma_outstanding": 0.0,
         "alpha_burned_for_gamma": 5.02, "mint_count": 3, "spend_count": 4,
         "deposit_count": 3, "gamma_price": "0.00224315",
         "gamma_emission_shares": []}
    f.update(kw)
    return f


def base_inc(**kw):
    inc = {"ok": True, "owner_tao": "2.91", "owner_alpha": "1296",
           "owner_cut_pct": "18.00", "daily_tao": "16.15", "daily_alpha": "7200",
           "owner_pct": "18.00", "miner_pct": "33.00", "validator_pct": "49.00",
           "owner_alpha": "1296", "miner_alpha": "2376", "validator_alpha": "3528",
           "owner_tao": "2.91", "miner_tao": "5.24", "validator_tao": "7.77"}
    inc.update(kw)
    return inc


# ---- 1. 开关拆两行、分属两组（v1.30.49）----
txt, snap = R.income_block(base_inc(chain_flags=base_flags()))
check("排放开关单独行", "- 排放开关：开 [taostats API]" in txt)
check("gamma支付开关单独行", "- gamma支付开关：开 [taostats API]" in txt)
check("旧合并行已移除", "- 排放：开 ｜ gamma支付：开" not in txt)
check("taostats API 标记", "[taostats API]" in txt)
check("gamma支付明细行", "gamma支付明细：累计铸造 2.06 Γ、花费 2.06 Γ、未花 0.00 Γ" in txt)
check("烧alpha与笔数", "烧 alpha 5.02 α" in txt and "铸造 3 笔 / 花费 4 笔" in txt)
check("Gamma价格格式化", "0.002243 τ" in txt and "0.0022431507843" not in txt)
# 三组顺序与三方比例（v1.30.49）
check("三组顺序正确", txt.index("【① 排放") < txt.index("【② Gamma") < txt.index("【③ 外部收入与回购"))
check("三方比例行", "排放比例分配" in txt and "矿工 33.00%" in txt)

# ---- 2. 三态区分 ----
txt_off, _ = R.income_block(base_inc(chain_flags=base_flags(
    emission_enabled=False, gamma_enabled=False)))
check("排放关/gamma关", "- 排放开关：关 [taostats API]" in txt_off
      and "- gamma支付开关：关 [taostats API]" in txt_off)
check("排放关含义说明", "pool 侧 emission 不计入" in txt_off)

txt_none, _ = R.income_block(base_inc(chain_flags=base_flags(
    emission_enabled=None, gamma_enabled=None)))
check("未记录写法", "- 排放开关：未记录 [taostats API]" in txt_none
      and "- gamma支付开关：未记录 [taostats API]" in txt_none)
check("未记录≠关说明", "不等于关闭" in txt_none)
check("未记录不写成关", "- 排放开关：关" not in txt_none)

# 单个组合：排放开、gamma关
txt_mix, _ = R.income_block(base_inc(chain_flags=base_flags(
    emission_enabled=True, gamma_enabled=False)))
check("混合态 开/关", "- 排放开关：开 [taostats API]" in txt_mix
      and "- gamma支付开关：关 [taostats API]" in txt_mix)

# ---- 3. 无数据如实标注 ----
txt_no, _ = R.income_block(base_inc(chain_flags={"ok": False, "err": "接口未返回"}))
check("无数据写未获取", "- 排放开关：未获取" in txt_no
      and "- gamma支付开关：未获取" in txt_no and "接口未返回" in txt_no)
check("无数据不编造", "累计铸造 2.06" not in txt_no)
txt_none2, _ = R.income_block(base_inc())
check("无 chain_flags 也写未获取", "排放开关：未获取" in txt_none2
      and "gamma支付开关：未获取" in txt_none2)

# ---- 4. 机制2 跨子网分配单列 ----
txt_share, _ = R.income_block(base_inc(chain_flags=base_flags(
    gamma_emission_shares=[{"target_netuid": 64, "pct": 12.5}])))
check("跨子网分配单列", "跨子网 emission 分配 → SN64 12.50%" in txt_share)
check("机制2标注保留", "机制2" in txt_share and "与 Gamma 花费分开算" not in txt_share)

# ---- 5. 核心回归：来源标记不被 audit_sources 误判 ----
check("[taostats API] 不在 _MARK_OF", "[taostats API]" not in R._MARK_OF)
check("[taostats] 仍在 _MARK_OF", "[taostats]" in R._MARK_OF)
# 模拟：src_taostats 网页失败，但带 [taostats API] 的三项行不应被判失败源
fake_sources = {"taostats": {"ok": False, "err": "网页未解析"}, "bittensor.ai": {"ok": True}}
line_ok = "- 排放开关：开 [taostats API]"
line_bad = "- something [taostats]"
d = "HEADER\n" + line_ok + "\n" + line_bad + "\nFOOT"
_, hits = R.audit_sources(d, fake_sources)
hit_lines = [h[1] for h in hits]
check("API标记行不被误判", line_ok not in hit_lines)
check("网页标记行仍被判", line_bad in hit_lines)

# ---- 6. 提示词 ----
sp = R.research_prompt(14)
check("提示词含排放开关新格式", "- 排放开关：开 [taostats API]" in sp)
check("提示词含gamma开关新格式", "- gamma支付开关：开 [taostats API]" in sp)
check("提示词三组顺序", "①「排放」组" in sp and "②「Gamma」组" in sp and "③「外部收入与回购」组" in sp)
check("提示词三方比例", "三方排放比例必须写" in sp)
check("提示词未记录≠关", "未记录≠关" in sp)
check("提示词强调独立API", "即使网页版 taostats 抓取失败" in sp)

# ---- 7. src_chain_flags：mock gamma_intel + pipeline ----
import pipeline as P
import gamma_intel as G
saved_pcfg = getattr(P, "_CFG", None)
saved_api = G._api_all
saved_sleep = R.time.sleep
R.time.sleep = lambda s: None  # 跳过重试退避，加速测试
try:
    P._CFG = {}

    def fake_api(cfg, path, params=None, log=None):
        if path == "/v1/subnets/pools":
            return [{"subnet_emission_enabled": False, "gamma_enabled": True,
                     "gamma_price": "0.003"}], 1
        if path == "/v1/gamma/subnets":
            return [{"gamma_enabled": True, "gamma_minted": "2000000000",
                     "gamma_spent": "1500000000", "gamma_outstanding": "500000000",
                     "alpha_burned_for_gamma": "3000000000", "mint_count": "2",
                     "spend_count": "3", "deposit_count": "1",
                     "gamma_emission_shares": [{"target_netuid": "64",
                                                "share": str(int(0.125 * (2**64 - 1)))}]}], 1
        return [], 0
    G._api_all = fake_api
    f = R.src_chain_flags(118)
    check("flags ok", f["ok"] is True)
    check("排放 False 保留", f["emission_enabled"] is False)
    check("Gamma True 保留", f["gamma_enabled"] is True)
    check("rao 折算", abs(f["gamma_minted"] - 2.0) < 1e-6
          and abs(f["gamma_outstanding"] - 0.5) < 1e-6)
    check("笔数转 int", f["mint_count"] == 2 and f["spend_count"] == 3)
    check("share 折算 pct", f["gamma_emission_shares"][0]["target_netuid"] == "64"
          and abs(f["gamma_emission_shares"][0]["pct"] - 12.5) < 0.1)

    def empty_api(cfg, path, params=None, log=None):
        return [], 0
    G._api_all = empty_api
    f2 = R.src_chain_flags(999)
    check("无数据 ok=False", f2["ok"] is False and "未返回" in f2["err"])
finally:
    G._api_all = saved_api
    P._CFG = saved_pcfg
    R.time.sleep = saved_sleep

# ---- 6b. GitHub 行标红标签不被英文清洗破坏 ----
_gh_line = ('- 12-06 · <font color="red">**📰 代码仓库最后一次更新在 12-06，'
            '改的是新增类改动；近 30 天至少 102 次提交（含合并 25 次）[GitHub]**</font> '
            '· ✅已验证（GitHub）')
_out, _n = R.tidy_github_line(_gh_line, {"sentence": "", "fallback": False}, log=lambda x: None)
check("标红开标签保留", '<font color="red">' in _out)
check("标红闭标签保留", "</font>" in _out)
check("无破损标签", '<="red">' not in _out)

# ---- 7. GitHub 组织页解析 ----
saved_fetch = R.fetch
try:
    def fake_fetch(url, **kw):
        if "api.github.com/orgs/ditto-assistant/repos" in url:
            rows = [
                {"full_name": "ditto-assistant/nlp_server", "fork": False,
                 "pushed_at": "2024-06-30T00:00:00Z"},
                {"full_name": "ditto-assistant/ditto-app", "fork": False,
                 "pushed_at": "2026-12-06T00:00:00Z"},
                {"full_name": "ditto-assistant/forked-x", "fork": True,
                 "pushed_at": "2026-12-07T00:00:00Z"},
            ]
            return True, json.dumps(rows)
        if "api.github.com/orgs/empty-org/repos" in url:
            return True, "[]"
        return False, ""
    R.fetch = fake_fetch
    check("组织页解析最近仓库",
          R._gh_resolve_org_repo("ditto-assistant") == "ditto-assistant/ditto-app")
    check("空组织返回 None", R._gh_resolve_org_repo("empty-org") is None)
finally:
    R.fetch = saved_fetch

src = open(R.__file__, encoding="utf-8").read()
check("src_github 有组织页分支", 'if owner == "orgs":' in src)
check("组织页说明写进 out", '"org_note": org_note' in src)

print("\n%d/%d PASS" % (ok, ok + len(bad)))
if bad:
    sys.exit(1)
