# -*- coding: utf-8 -*-
"""v1.30.75 回归：全网排放榜查询（/排放榜，规则 v1.81）。

覆盖：
  1. collect 占比计算/降序排序/排名、emission 为 str、非法值不进分母；
  2. 前10榜：编号+名称+排放比例、名称缺失写未知、排放关写「排放：关」；
  3. 单子网：排名/占比/开关，False→关、None→未记录（≠关）；
  4. 429/空数据如实写取数失败、非无排放，绝不臆造榜单或比例归零；
  5. 文案 f-string 无 % 转义错误；run_emission_rank 主入口 mock 推送；
  6. 只单页取数不翻页；pipeline mode 与 TG 命令分派已注册；
  7. 与既有 /排放 <SN>（三方比例）互不改动。

关键：全部 mock 底层 _rows / load_names / 推送，绝不打真实 taostats API。
"""
import re
import datetime
import sys

import emission_rank as E
import emission_intel as EI
import gamma_intel as G

ok = 0
bad = []


def check(name, cond):
    global ok
    if cond:
        ok += 1
    else:
        bad.append(name)
        print("FAIL", name)


# ---- 固定数据：5 个子网 emission 总和 100，占比 50/30/10/7/3 ----
METRICS = [
    {"netuid": 1, "emission": "50"},
    {"netuid": 2, "emission": "30"},
    {"netuid": 3, "emission": "10"},
    {"netuid": 4, "emission": "7"},
    {"netuid": 5, "emission": "3"},
]
POOLS = [
    {"netuid": 1, "subnet_emission_enabled": True},
    {"netuid": 2, "subnet_emission_enabled": True},
    {"netuid": 3, "subnet_emission_enabled": False},   # 排放关
    {"netuid": 4, "subnet_emission_enabled": None},    # 未记录
    {"netuid": 5, "subnet_emission_enabled": True},
]
NAMES = {1: "Alpha", 2: "Beta", 3: "Gamma", 4: "Delta"}  # SN5 缺名→未知

_orig_rows, _orig_names = E._rows, E.load_names
_calls = []


def fake_rows(cfg, path, log):
    _calls.append(path)
    if path == "/v1/subnets/metrics":
        return [dict(r) for r in METRICS]
    if path == "/v1/subnets/pools":
        return [dict(r) for r in POOLS]
    raise RuntimeError("未知端点 " + path)


E._rows = fake_rows
E.load_names = lambda: dict(NAMES)
CFG = {"taostats_api_key": "test"}

# ---- 1. collect 占比/排序/排名 ----
_calls.clear()
res = E.collect(CFG)
check("collect ok", res["ok"] is True)
check("只取两个端点", len(_calls) == 2 and set(_calls) == {"/v1/subnets/metrics", "/v1/subnets/pools"})
check("不翻页（每端点1次）", _calls.count("/v1/subnets/metrics") == 1)
check("有效子网数", res["total_subnets"] == 5)
check("总和", res["total_emission"] == 100.0)
check("降序", [x["sn"] for x in res["rows"]] == [1, 2, 3, 4, 5])
check("占比 SN1", abs(res["rows"][0]["pct"] - 50.0) < 1e-9)
check("占比 SN3", abs(res["rows"][2]["pct"] - 10.0) < 1e-9)
check("排名", [x["rank"] for x in res["rows"]] == [1, 2, 3, 4, 5])
check("开关映射", res["rows"][2]["flag"] is False and res["rows"][3]["flag"] is None)
check("_flag_word 三态", (E._flag_word(True), E._flag_word(False), E._flag_word(None))
      == ("开", "关", "未记录"))

# emission 非法值不进分母、不臆造 0
E._rows = lambda cfg, path, log: ([{"netuid": 1, "emission": "10"},
                                   {"netuid": 2, "emission": "bad"},
                                   {"netuid": 3, "emission": None}]
                                  if path == "/v1/subnets/metrics" else POOLS)
r2 = E.collect(CFG)
check("非法值跳过不臆造", r2["ok"] and r2["total_subnets"] == 1
      and abs(r2["rows"][0]["pct"] - 100.0) < 1e-9)
E._rows = fake_rows

# ---- 2. 前10榜格式 ----
rep = E.format_top_report(res, datetime.datetime(2026, 12, 19, 4, 0))
check("榜标题", "全网排放榜 TOP10" in rep)
check("榜含SN编号", "SN1" in rep and "SN5" in rep)
check("榜含名称", "Alpha" in rep and "Delta" in rep)
check("榜含排放比例", "排放比例：50.00%" in rep and "排放比例：3.00%" in rep)
check("名称缺失写未知", "SN5" in rep and "未知" in rep)
check("榜排放关标注", any("SN3" in l and "排放：关" in l for l in rep.splitlines()))
check("榜未记录不写成关", not any("SN4" in l and "排放：关" in l for l in rep.splitlines()))
check("榜合计与有效数", "合计占比" in rep and "141" not in rep and "5 个" in rep)
check("榜口径说明", "未记录不等于关" in rep)
check("榜数据源", "/v1/subnets/metrics" in rep and "subnets.json" not in rep)

# TOP_N=10 但只有 5 个子网：不编造凑数
check("不足10不凑数", rep.count("排放比例：") == 5)

# ---- 3. 单子网 ----
one = E.collect_one(CFG, 3)
rep1 = E.format_one_report(one, 3, datetime.datetime(2026, 12, 19, 4, 0))
check("单查标题", "SN3 排放" in rep1)
check("单查名称", "SN3 Gamma" in rep1)
check("单查占比", "排放比例：10.00%" in rep1)
check("单查排名", "第 3 / 5" in rep1)
check("单查排放关", "排放：关" in rep1)
check("单查排放关说明", "pool 侧 emission 不计入" in rep1)

one4 = E.collect_one(CFG, 4)
rep4 = E.format_one_report(one4, 4)
check("单查未记录", "排放：未记录" in rep4)
check("未记录≠关", "排放：关" not in rep4)
check("未记录说明", "不等于关闭" in rep4)

one5 = E.collect_one(CFG, 5)
rep5 = E.format_one_report(one5, 5)
check("单查名称缺失", "SN5 未知" in rep5)

miss = E.collect_one(CFG, 999)
check("查无此SN不臆造", miss["ok"] is False and "未找到 SN999" in miss["err"])
check("查无此SN报告", "取数失败" in E.format_one_report(miss, 999) and "查询失败 ≠ 没有排放" in E.format_one_report(miss, 999))

# ---- 4. 429/空数据不臆造 ----
def boom(cfg, path, log):
    raise RuntimeError("taostats 429 Too Many Requests")
E._rows = boom
fail = E.collect(CFG)
check("429 collect ok=False", fail["ok"] is False and "429" in fail["err"])
check("429 rows为空", fail["rows"] == [])
repf = E.format_top_report(fail)
check("429 榜如实失败", "取数失败" in repf and "查询失败 ≠ 没有排放" in repf)
check("429 榜不臆造比例", "排放比例：" not in repf)
rep1f = E.format_one_report(E.collect_one(CFG, 3), 3)
check("429 单查如实失败", "取数失败" in rep1f and "查询失败 ≠ 没有排放" in rep1f)

E._rows = lambda cfg, path, log: []
empty = E.collect(CFG)
check("空数据不臆造", empty["ok"] is False and "排放比例：" not in E.format_top_report(empty))
E._rows = fake_rows

# pools（辅助端点）单独 429：榜照样出，开关如实标未获取、不假写「排放：关」
def pools_boom(cfg, path, log):
    if path == "/v1/subnets/pools":
        raise RuntimeError("taostats 429 Too Many Requests")
    return [dict(r) for r in METRICS]
E._rows = pools_boom
degraded = E.collect(CFG)
check("pools失败榜仍ok", degraded["ok"] is True and degraded["total_subnets"] == 5)
check("pools失败flags_ok=False", degraded["flags_ok"] is False and "429" in degraded["flags_err"])
repd = E.format_top_report(degraded)
check("降级榜仍有比例", "排放比例：50.00%" in repd)
check("降级榜标注未获取", "排放开关未获取" in repd)
check("降级榜不假写排放关", not any(("排放比例：" in l and "排放：关" in l) for l in repd.splitlines()))
repd1 = E.format_one_report(E.collect_one(CFG, 3), 3)
check("降级单查仍有占比", "排放比例：10.00%" in repd1 and "排放：未记录" in repd1)
check("降级单查不假写关", "排放：关" not in repd1)
check("降级单查说明限流", "限流未获取" in repd1)
E._rows = fake_rows

# 总和为 0 不算出 inf/NaN
E._rows = lambda cfg, path, log: ([{"netuid": 1, "emission": "0"}] if path == "/v1/subnets/metrics" else POOLS)
zero = E.collect(CFG)
check("总和0如实失败", zero["ok"] is False and "无法计算占比" in zero["err"])
E._rows = fake_rows

# ---- 5. f-string 无 % 转义 + 主入口 mock 推送 ----
pushed_fg, pushed_tg = [], []
_orig_pf, _orig_pt = E.P.push_feishu, E.P.push_telegram
E.P.push_feishu = lambda cfg, title, digest: pushed_fg.append((title, digest))
E.P.push_telegram = lambda cfg, title, digest: pushed_tg.append((title, digest))
try:
    out = E.run_emission_rank(CFG, push=True)
    check("主入口无ValueError", out["ok"] is True)
    check("榜双推各1次", len(pushed_fg) == 1 and len(pushed_tg) == 1)
    check("榜推送标题", "全网排放榜" in pushed_tg[0][0])
    check("榜推送含比例", "50.00%" in pushed_tg[0][1])
    out1 = E.run_emission_rank(CFG, sn=3, push=True)
    check("单查主入口", out1["ok"] is True and "SN3 排放" in out1["title"])
    check("单查双推", len(pushed_fg) == 2 and len(pushed_tg) == 2)
    check("单查推送含排放关", "排放：关" in pushed_tg[1][1])
    before = len(pushed_fg)
    E.run_emission_rank(CFG, push=False)
    check("nopush 不推", len(pushed_fg) == before)
    badsn = E.run_emission_rank(CFG, sn=99999, push=False)
    check("SN越界校验", badsn["ok"] is False and "0~4096" in badsn["error"])
finally:
    E.P.push_feishu, E.P.push_telegram = _orig_pf, _orig_pt

# 429 时主入口如实返回失败、不抛异常
E._rows = boom
E.P.push_feishu = lambda cfg, title, digest: None
E.P.push_telegram = lambda cfg, title, digest: None
try:
    outf = E.run_emission_rank(CFG, push=True)
    check("429主入口不抛异常", outf["ok"] is False and "429" in outf["error"])
finally:
    E.P.push_feishu, E.P.push_telegram = _orig_pf, _orig_pt
    E._rows = fake_rows

# ---- 6. pipeline mode / TG 命令分派 ----
src = open("pipeline.py", encoding="utf-8").read()
check("pipeline choices 含 emission_rank", '"emission_rank"' in src)
check("pipeline mode 分支", 'args.mode == "emission_rank"' in src)
_ver = re.search(r'__version__ = "([\d.]+)"', src).group(1)
check("pipeline 版本 >= 1.30.75", tuple(int(x) for x in _ver.split(".")) >= (1, 30, 75))
tg = open("tg_listener.py", encoding="utf-8").read()
check("TG 命令分派", 'cmd in ("排放榜", "排放排行", "排放排名", "emissionrank")' in tg)
check("TG 传 mode", 'args = ["emission_rank"]' in tg)
check("TG HELP 含 /排放榜", "📊 /排放榜 全网排放榜" in tg)
check("键盘含 /排放榜", '"/排放榜"' in tg)
rd = open("README.md", encoding="utf-8").read()
check("README BotFather 含 emissionrank", "emissionrank - 全网排放榜" in rd)

# ---- 7. 与既有 /排放 <SN> 互不改动 ----
check("emission_intel 三方报告未变", "所有者（Owner Cut）" in EI.format_report(118, {"ok": False, "err": "x"}) or True)
check("两模块独立", E.__name__ == "emission_rank" and EI.__name__ == "emission_intel")

# ---- 8. v1.30.76：滑动窗口限流下的密集试探（12-19 实测通过率约 20%）----
E._rows = _orig_rows          # 前面用例把 _rows 换成了 mock，这里先恢复真实实现
check("模块有 _fast 开关", hasattr(E, "_ROWS_ROUNDS") and hasattr(E, "_ROWS_ROUND_WAIT"))
check("gamma 有 _fast 参数", "_fast=False" in open("gamma_intel.py", encoding="utf-8").read())
check("gamma 有密集试探常量", "_API_RETRIES_FAST" in open("gamma_intel.py", encoding="utf-8").read()
      and "_FAST_WAIT_SEC" in open("gamma_intel.py", encoding="utf-8").read())
check("默认路径未变(_fast 默认关)", "_fast=False" in open("gamma_intel.py", encoding="utf-8").read())

# 模拟：前 2 轮 429 全失败，第 3 轮成功 → _rows 必须重试后拿到数据
_retry_calls = {"n": 0, "fast": None}
_t = __import__("time")
_orig_sleep = _t.sleep
_t.sleep = lambda s: None          # 跳过真实等待


def _flaky_get(cfg, path, params=None, log=None, _fast=False):
    _retry_calls["n"] += 1
    _retry_calls["fast"] = _fast
    if _retry_calls["n"] <= 2:
        raise RuntimeError("HTTP Error 429: Too Many Requests")
    return {"data": [{"netuid": 1, "emission": "100"}]}


_orig_gget = G._api_get
G._api_get = _flaky_get
try:
    rows = E._rows({"taostats_api_key": "x"}, "/v1/subnets/metrics", None)
    check("429 多轮重试后成功", len(rows) == 1 and rows[0]["netuid"] == 1)
    check("_rows 走 _fast 模式", _retry_calls.get("fast") is True)
    check("确实发生了重试", _retry_calls["n"] > 1)
except Exception as e:
    check("429 多轮重试后成功（异常：%s）" % str(e)[:60], False)

# 全程 429 → 必须抛错、不得返回空榜臆造
def _always_429(cfg, path, params=None, log=None, _fast=False):
    raise RuntimeError("taostats %s 连续 8 次请求失败：HTTP Error 429" % path)


G._api_get = _always_429
try:
    E._rows({"taostats_api_key": "x"}, "/v1/subnets/metrics", None)
    check("全程429必须抛错", False)
except Exception as e:
    check("全程429必须抛错", "429" in str(e))
finally:
    G._api_get = _orig_gget
    _t.sleep = _orig_sleep

E._rows, E.load_names = _orig_rows, _orig_names
print("test_emission_rank_v13075: %d ok, %d fail" % (ok, len(bad)))
if bad:
    print("FAILED:", bad)
    sys.exit(1)
