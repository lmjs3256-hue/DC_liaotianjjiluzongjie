# -*- coding: utf-8 -*-
"""单子网 Gamma 收支明细回归测试（v1.0.10）。

覆盖本次修复的三件事：
  A. /gamma SN53 必须**服务端按 netuid 过滤**，不能拉全网再本地筛
     （旧缺陷：fetch_activity(cfg, "spend") 无 netuid → 8,217 行 / 42 页 → 429）
  B. 每日收支聚合口径：mint + emission_mint 为收入，spend 为支出
  C. 日环比涨跌百分比，含 prev<=0 无法计算时的降级
不依赖真实 key，全部用构造数据。
"""
import datetime

import gamma_intel as G

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


def rao(x):
    return str(int(x * 1e9))


# ---------------------------------------------------------------- A. netuid 必传
_captured = []


def _fake_api_all(cfg, path, params=None, log=None):
    _captured.append(dict(params or {}))
    return [], 0


_orig = G._api_all
G._api_all = _fake_api_all
try:
    G.fetch_activity({"taostats_api_key": "x"}, "spend", netuid=53)
    ck(_captured and _captured[-1].get("netuid") == 53,
       "fetch_activity 传 netuid=53 进请求参数")
    ck(_captured[-1].get("type") == "spend", "fetch_activity 保留 type=spend")

    _captured.clear()
    G.fetch_activity({"taostats_api_key": "x"}, "spend")
    ck("netuid" not in _captured[-1], "不传 netuid 时不带该参数（兼容旧调用）")

    _captured.clear()
    G.sn_activity({"taostats_api_key": "x", "cache_dir": "exports"}, 53,
                  log=None, use_cache=False)
    ck(_captured and _captured[-1].get("netuid") == 53,
       "sn_activity 强制带 netuid")
finally:
    G._api_all = _orig


# ---------------------------------------------------------------- B. 每日聚合
def ev(day, et, gamma, **kw):
    d = {"timestamp": "%sT06:00:00.000Z" % day, "event_type": et,
         "gamma": rao(gamma), "netuid": 53}
    d.update(kw)
    return d


acts = [
    ev("2026-12-22", "mint", 10.0),
    ev("2026-12-22", "emission_mint", 90.0, source_netuid=76),
    ev("2026-12-22", "spend", 20.0),
    ev("2026-12-21", "mint", 20.0),
    ev("2026-12-21", "emission_mint", 80.0, source_netuid=76),
    ev("2026-12-21", "spend", 40.0),
    ev("2026-12-20", "emission_mint", 50.0, source_netuid=93),
    # 其它子网的流水必须被排除
    {"timestamp": "2026-12-22T06:00:00.000Z", "event_type": "mint",
     "gamma": rao(9999), "netuid": 7},
]
daily = G.agg_daily(acts, 53)

d22 = daily.get("2026-12-22") or {}
ck(abs(d22.get("income", 0) - 100.0) < 1e-6, "12-22 收入=mint10+em90=100")
ck(abs(d22.get("spend", 0) - 20.0) < 1e-6, "12-22 支出=spend=20")
ck(abs(d22.get("net", 0) - 80.0) < 1e-6, "12-22 净额=80")
ck(abs(d22.get("mint", 0) - 10.0) < 1e-6, "12-22 客户充值拆出=10")
ck(abs(d22.get("em", 0) - 90.0) < 1e-6, "12-22 跨网emission拆出=90")
ck(abs(d22.get("income", 0)) < 9999, "其它子网流水被排除")

d21 = daily.get("2026-12-21") or {}
ck(abs(d21.get("income", 0) - 100.0) < 1e-6, "12-21 收入=100")

d20 = daily.get("2026-12-20") or {}
ck(abs(d20.get("income", 0) - 50.0) < 1e-6, "12-20 仅 emission_mint 也算收入")
ck(d20.get("spend_n") == 0, "12-20 无 spend 笔数=0")

ck(list(daily.keys())[0] == "2026-12-22", "按日期倒序，最新在前")


# ---------------------------------------------------------------- C. 涨跌幅
ck(abs(G._pct_change(120.0, 100.0) - 20.0) < 1e-9, "环比 +20%")
ck(abs(G._pct_change(80.0, 100.0) + 20.0) < 1e-9, "环比 -20%")
ck(G._pct_change(100.0, 0.0) is None, "上期为 0 → 无法计算（不臆造）")
ck(G._pct_change(100.0, None) is None, "上期为 None → 无法计算")
ck(G._chg_short(12.34) == "+12.3%", "紧凑格式 +12.3%")
ck(G._chg_short(-5.04) == "-5.0%", "紧凑格式 -5.0%")
ck(G._chg_short(None) == "—", "None 显示 —")
ck("无法计算" in G._chg_str(None), "完整格式说明无法计算")

# 日期按北京时间归集：UTC 16:00 → 北京次日 00:00
ck(G._day_key({"timestamp": "2026-12-21T16:00:00.000Z"}) == "2026-12-22",
   "UTC16点归入北京次日")
ck(G._day_key({"timestamp": "2026-12-21T15:59:00.000Z"}) == "2026-12-21",
   "UTC15:59 仍属北京当日")

# ---------------------------------------------------------------- D. 大额标注
big = G.agg_daily([ev("2026-12-19", "mint", 5000.0),
                   ev("2026-12-19", "spend", 5000.0),
                   ev("2026-12-19", "mint", 5.0)], 53)
ck(len(big["2026-12-19"]["big"]) == 2, "≥1000 Γ 的两笔被标记为大额")
ck(big["2026-12-19"]["big"][0][0] >= big["2026-12-19"]["big"][-1][0],
   "大额按金额降序")

# ---------------------------------------------------------------- E. 报告结构
ck(G._INCOME_TYPES == ("mint", "emission_mint", "deposit_credit"),
   "收入类型含 mint 与 emission_mint")
ck(G._SPEND_TYPES == ("spend",), "支出类型仅 spend")


# ---------------------------------------------------------------- F. 横向对比
def srow(sn, minted, spent, outstanding=0.0, enabled=True):
    return {"netuid": sn, "gamma_enabled": enabled,
            "gamma_minted": rao(minted), "gamma_spent": rao(spent),
            "gamma_outstanding": rao(outstanding)}


subs = [
    srow(51, 300.0, 250.0, 50.0),    # 花费第 1
    srow(53, 120.0, 119.0, 1.0),     # 花费第 2
    srow(64, 100.0, 99.0, 1.0),      # 花费第 3
    srow(7, 900.0, 0.0, 900.0, enabled=False),   # 未开通：必须被排除
    srow(135, 57.0, 0.0, 57.0),      # 开通但一分没花
]

pos, n, val, items = G._rank_of(subs, 53, "gamma_spent")
ck(n == 4, "排名只在已开通子网内（未开通的 SN7 被排除）")
ck(pos == 2, "SN53 累计花费第 2 名")
ck(abs(val - 119.0) < 1e-6, "排名取值正确")
ck(items[0][0] == 51, "榜首是 SN51")

pos9, _, _, _ = G._rank_of(subs, 999, "gamma_spent")
ck(pos9 is None, "不存在的子网返回 pos=None 而不是 0 或 n")

ck(G._ntile(1, 42) == "第 1 名（榜首）", "分位-榜首")
ck(G._ntile(2, 42) == "前 5%", "分位-前5%")
ck(G._ntile(4, 42) == "前 10%", "分位-前10%")
ck(G._ntile(10, 42) == "前 25%（靠前）", "分位-前25%")
ck(G._ntile(21, 42) == "前 50%（中上）", "分位-前50%")
ck(G._ntile(30, 42) == "中下（50%~75%）", "分位-中下")
ck(G._ntile(40, 42) == "后 25%", "分位-后25%")
ck(G._ntile(1, 0) == "—", "分位-空集不除零")

blk = "\n".join(G.cross_section_block(subs, 53))
ck("第 2 / 4 名" in blk, "对比块含排名")
ck("占榜首（SN51" in blk, "对比块含占榜首比例")
ck("距前一名 SN51" in blk, "对比块含与前一名差距")
ck("领先后一名 SN64" in blk, "对比块含与后一名差距")
ck("未开通子网" in blk, "对比块说明排除未开通子网")

# 一分没花的子网要给出「余额沉淀」告警
blk135 = "\n".join(G.cross_section_block(subs, 135))
ck("一笔都没花过" in blk135, "开通但零花费 → 余额沉淀告警")

# 空集不炸
ck("无法对比" in "\n".join(G.cross_section_block([], 53)), "无开通子网时降级不报错")


print("=" * 50)
print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  FAIL:", f)
print("=" * 50)
