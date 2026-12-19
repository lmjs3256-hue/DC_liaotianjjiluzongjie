# -*- coding: utf-8 -*-
"""治理权挑战：429 限流静默失败修复 + 缓存降级回归测试（v1.30.60）。

事故：12-10 用户「治理挑战查询怎么没有了」——taostats pools/owners/metrics
全 429，_rows 吞异常返回空列表 → threshold=0 → 所有子网跳过 →
报告照常输出「0 个子网锁仓总量达门槛」，让人误以为挑战消失。

修复点：
  1) gamma_intel._api_get 对 429 走退避重试（2/4/8/16s），不再一撞即抛；
  2) challenge_intel._rows(required=True) 关键端点失败/空数据抛错；
  3) collect() 失败时降级到 24h 内缓存快照，报告显著标注「非实时」；
  4) 缓存也没有 → run_challenge 返回 ok=False 且文案明示「失败≠无挑战」。
不依赖真实 key 与网络：全部 mock。
"""
import datetime
import json
import os
import tempfile
import urllib.error

import challenge_intel as C
import gamma_intel as G
import pipeline as P

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


def alpha(x):
    return str(int(x * 1e9))


# --- 1) _api_get 对 429 退避重试后成功 ---
_real_net = P.net_open
_calls = []


def fake_net_ok(req, timeout=30, url=None, **kw):
    _calls.append(url)
    if len(_calls) < 3:
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
    return json.dumps({"data": [], "pagination": {"total_items": 0, "next_page": None}}).encode()


G.time.sleep = lambda s: None   # 测试不真等
P.net_open = fake_net_ok
cfg = {"taostats_api_key": "test-key"}
try:
    obj = G._api_get(cfg, "/v1/subnets/pools", {}, log=lambda s: None)
    ck(isinstance(obj, dict), "429 后重试最终拿到数据")
    ck(len(_calls) == 3, "429 恰好重试 2 次后成功（共 3 次请求）")
except Exception as e:
    ck(False, "429 后重试不应抛异常：%s" % e)

# --- 2) _api_get 连续 429 抛 RuntimeError ---
_calls2 = []


def fake_net_429(req, timeout=30, url=None, **kw):
    _calls2.append(url)
    raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)


P.net_open = fake_net_429
try:
    G._api_get(cfg, "/v1/subnets/pools", {}, log=lambda s: None)
    ck(False, "连续 429 应抛错")
except RuntimeError as e:
    ck("连续 4 次" in str(e), "连续 429 抛 RuntimeError（含次数提示）")
    ck(len(_calls2) == 4, "连续 429 最多请求 4 次")
except Exception as e:
    ck(False, "连续 429 应抛 RuntimeError 而非 %s" % type(e).__name__)

# --- 3) _api_get 401/403 立即失败不重试 ---
_calls3 = []


def fake_net_401(req, timeout=30, url=None, **kw):
    _calls3.append(url)
    raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)


P.net_open = fake_net_401
try:
    G._api_get(cfg, "/v1/subnets/pools", {}, log=lambda s: None)
    ck(False, "401 应抛错")
except RuntimeError as e:
    ck("拒绝访问" in str(e), "401 提示 key 无效/额度不足")
    ck(len(_calls3) == 1, "401 不重试")

P.net_open = _real_net

# --- 4) _rows(required=True) 空数据抛错；required=False 吞掉 ---
_orig_api_all = G._api_all
G._api_all = lambda cfg, path, params=None, log=None: ([], 0)
try:
    C._rows(cfg, "/x", log=None, required=True)
    ck(False, "required 空数据应抛错")
except RuntimeError as e:
    ck("空数据" in str(e) and "非「无挑战」" in str(e), "required 空数据抛错且注明非无挑战")
ck(C._rows(cfg, "/x", log=None, required=False) == [], "非 required 空数据仍返回空列表")
G._api_all = _orig_api_all

# --- 5) collect 关键端点失败 → 降级缓存 → 报告标注 ---
_orig_cache = C._CACHE_PATH
tmpdir = tempfile.mkdtemp(prefix="chg_cache_")
C._CACHE_PATH = os.path.join(tmpdir, "_challenge_cache.json")
try:
    HOT = "5FxbnWf1rjbE869u7gAmJH4wjU4qCeDMx8cYBrnW3yBpBPuh"
    ts = datetime.datetime.now(C._TZ8).isoformat()
    cache_payload = {
        "ts": ts,
        "locks": [{"netuid": 74, "hotkey": HOT, "coldkey": "ckA",
                   "conviction": alpha(400000), "amount_locked": alpha(600000),
                   "perpetual": True, "is_owner_hotkey": False, "is_owner_coldkey": False}],
        "owners": [{"netuid": 74, "owner": "ownerA", "block_number": "1"}],
        "pools": [{"netuid": 74, "alpha_out": alpha(3000000), "subnet_protocol_alpha": alpha(500000)}],
        "metrics": [{"netuid": 74, "owner": "ownerA", "owner_hotkey": "ohk",
                     "registration_timestamp": "2024-01-01T00:00:00Z"}],
    }
    with open(C._CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache_payload, f)

    _orig_rows = C._rows
    fail_paths = ["/v1/subnets/conviction", "/v1/subnets/pools"]

    def fake_rows(cfg, path, params=None, log=None, required=False):
        if path in fail_paths:
            raise RuntimeError("taostats %s 取数失败：429" % path)
        return _orig_rows(cfg, path, params, log, required=False)

    C._rows = fake_rows
    logs = []
    items = C.collect(cfg, log=logs.append)
    ck(len(items) >= 1 and items[0]["netuid"] == 74, "collect 失败时降级缓存仍能取到 SN74")
    ck(C._stale_cache_hours is not None and C._stale_cache_hours < 0.1,
       "缓存时间被记录为「刚刚」")
    report = C.format_report(items)
    ck("数据源限流中" in report and "非实时" in report and "刚刚" in report,
       "缓存报告显著标注非实时（<0.1h 显示「刚刚」）")
    ck("SN74" in report, "缓存报告含 SN74")
    C._rows = _orig_rows

    # --- 6) 缓存过期（>24h）不采用 ---
    old = dict(cache_payload)
    old["ts"] = (datetime.datetime.now(C._TZ8) - datetime.timedelta(hours=30)).isoformat()
    with open(C._CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(old, f)
    C._rows = fake_rows
    try:
        C.collect(cfg, log=lambda s: None)
        ck(False, "过期缓存不应被采用")
    except RuntimeError:
        ck(True, "缓存超过 24h 抛错而非拿陈旧数据冒充")
    C._rows = _orig_rows

    # --- 7) 无缓存 + 取数失败 → run_challenge 返回 ok=False 且文案正确 ---
    os.remove(C._CACHE_PATH)
    C._rows = fake_rows
    res = C.run_challenge(cfg, push=False, log=lambda s: None)
    ck(res.get("ok") is False, "无缓存且限流 → ok=False")
    ck("失败 ≠ 没有挑战" in res.get("digest", ""), "失败文案明示失败≠无挑战")
    ck("0 个子网" not in res.get("digest", ""), "失败文案不再出现误导性「0 个子网」")
    C._rows = _orig_rows
finally:
    C._CACHE_PATH = _orig_cache

# --- 8) 专项查询 /挑战 74：未达门槛也展示进度 ---
_orig_api_all2 = G._api_all
SN74_HOT = "5FxbnWf1rjbE869u7gAmJH4wjU4qCeDMx8cYBrnW3yBpBPuh"


def api_targeted(cfg2, path, params=None, log=None):
    if path == "/v1/subnets/conviction":
        # SN74 锁仓 400k α < 门槛 500k（锁仓总量就未达门槛）；SN18 是达门槛的干扰项
        return ([{"netuid": 74, "hotkey": SN74_HOT, "coldkey": "ck74",
                  "conviction": alpha(200000), "amount_locked": alpha(400000),
                  "perpetual": True, "is_owner_hotkey": False, "is_owner_coldkey": False},
                 {"netuid": 18, "hotkey": "hot18", "coldkey": "ck18",
                  "conviction": alpha(900000), "amount_locked": alpha(900000),
                  "perpetual": True, "is_owner_hotkey": False, "is_owner_coldkey": False}], 2)
    if path == "/v1/subnets/pools":
        return ([{"netuid": 74, "alpha_out": alpha(3000000), "subnet_protocol_alpha": alpha(500000)},
                 {"netuid": 18, "alpha_out": alpha(5000000), "subnet_protocol_alpha": alpha(0)}], 2)
    if path == "/v1/subnets/owners":
        return ([{"netuid": 74, "owner": "owner74", "block_number": "1"}], 1)
    if path == "/v1/subnets/metrics":
        return ([{"netuid": 74, "owner": "owner74", "owner_hotkey": "ohk74",
                  "registration_timestamp": "2024-01-01T00:00:00Z"}], 1)
    return [], 0


G._api_all = api_targeted
C.resolve_owner_coldkeys = lambda cfg2, hks, log=None: {}
try:
    cfg2 = {"taostats_api_key": "k"}
    all_items = C.collect(cfg2, log=lambda s: None)
    ck(all([x["netuid"] != 74 for x in all_items]), "全量查询：SN74 未达门槛默认不列出")
    one = C.collect(cfg2, log=lambda s: None, netuid=74)
    ck(len(one) == 1 and one[0]["netuid"] == 74, "专项查询：只返回 SN74，不含干扰子网 SN18")
    ck(one[0]["ratio"] and one[0]["ratio"] > 0 and one[0]["ratio"] < 1,
       "专项查询：未达门槛也给出 >0 的进度比例")
    ck("尚差" in one[0]["eta_note"], "专项查询：未达门槛说明还差多少锁仓")
    rep = C.format_report(one, netuid=74)
    ck("SN74 治理权挑战进度" in rep, "专项报告：标题标注 SN74 进度")
    ck("未达门槛也展示当前进度" in rep, "专项报告：规则行说明专项口径")
    ck("锁仓总量" in rep, "专项报告：展示锁仓总量/conviction/门槛")
    # 无锁仓子网 → 占位说明
    empty_one = C.collect(cfg2, log=lambda s: None, netuid=99)
    ck(len(empty_one) == 1 and empty_one[0].get("no_lock") is True,
       "专项查询：无锁仓子网返回占位项而非空列表")
    ck("暂无治理权挑战锁仓记录" in C.format_report(empty_one, netuid=99),
       "专项报告：无锁仓明确提示")
finally:
    G._api_all = _orig_api_all2

# --- 9) CLI / TG 路由解析 SN 参数 ---
ck('r"(?:sn)?(\\d{1,4})"' in open("pipeline.py", encoding="utf-8").read(),
   "pipeline CLI 支持 SN 参数解析")
ck('r"(?:sn)?(\\d{1,4})"' in open("tg_listener.py", encoding="utf-8").read(),
   "TG 路由支持 /挑战 74 参数解析")

# --- 10) 版本号与模块属性 ---
ck(P.__version__ in ("1.30.60", "1.30.61", "1.30.62", "1.30.63", "1.30.64", "1.30.65", "1.30.66", "1.30.67", "1.30.68", "1.30.69", "1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77"), "版本号 1.30.60+")

print("PASS %d / %d" % (len(PASS), len(PASS) + len(FAIL)))
for n in FAIL:
    print("FAIL:", n)
if FAIL:
    raise SystemExit(1)
