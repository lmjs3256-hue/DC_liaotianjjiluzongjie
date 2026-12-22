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
import pipeline as _P
cfg = _P.load_config()
r = G.report_detail.__wrapped__ if hasattr(G.report_detail, "__wrapped__") else None
# 不触网：直接验证文案契约（用构造 daily 走渲染路径不可行，故只验常量与标题函数）
ck(G._INCOME_TYPES == ("mint", "emission_mint", "deposit_credit"),
   "收入类型含 mint 与 emission_mint")
ck(G._SPEND_TYPES == ("spend",), "支出类型仅 spend")


print("=" * 50)
print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  FAIL:", f)
print("=" * 50)
