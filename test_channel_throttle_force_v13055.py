# -*- coding: utf-8 -*-
"""v1.30.55 回归：12h 节流按频道隔离 + force 强制重导 + rao 最新 digest 修复。

起因：用户 12-10 发 /rao日报 被「<12h 复用旧导出」挡住，误以为被 price-talk 串了。
实际上 state 文件本就按频道隔离，被挡是 rao 自己 00:35 有一条导出。
本测试固化三件事：
  1) 两频道 12h 节流互不影响（各自 state 文件）；
  2) force/强刷 绕过本频道 12h 与上限，且不碰另一频道；
  3) _latest_digest_date 按频道匹配（rao 不再被写死的 dtao_ 正则过滤掉）。
"""
import os
import sys
import json
import tempfile
import datetime

import pipeline as P

PASS, FAIL = [], []


def check(name, cond):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name)


TZ = datetime.timezone(datetime.timedelta(hours=8))
NOW = datetime.datetime(2026, 12, 10, 1, 0, tzinfo=TZ)


def _cfg(tmp, key):
    """构造隔离到 tmp 的 cfg，channel=key。"""
    import copy
    base = P.load_config()
    c = copy.deepcopy(base)
    c["output_dir"] = tmp
    c["min_export_interval_hours"] = 12
    c["max_exports_per_day"] = 2
    P.apply_channel(c, key)
    return c


def _state_path(tmp, key):
    name = "_digest_state.json" if key == "dtao" else "_digest_state_%s.json" % key
    return os.path.join(tmp, name)


def _write_exp(tmp, key, day, ts, count=10):
    p = _state_path(tmp, key)
    d = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
    d.setdefault(day, {"exports": []}).setdefault("exports", []).append({
        "ts": ts, "json": "fake_%s.json" % ts[:19], "count": count,
    })
    json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False)


print("==== 1) 两频道 state 文件隔离 ====")
with tempfile.TemporaryDirectory() as tmp:
    d = _cfg(tmp, "dtao")
    r = _cfg(tmp, "rao")
    check("state 文件不同", P._digest_state_path(d) != P._digest_state_path(r))
    check("dtao 用默认文件名", P._digest_state_path(d).endswith("_digest_state.json"))
    check("rao 用独立文件名", P._digest_state_path(r).endswith("_digest_state_rao.json"))

print("\n==== 2) 12h 节流按频道独立判定 ====")
with tempfile.TemporaryDirectory() as tmp:
    d = _cfg(tmp, "dtao")
    r = _cfg(tmp, "rao")
    day = "2026-12-09"
    # price-talk 在 30 分钟前导过；rao 无记录
    recent = (NOW - datetime.timedelta(minutes=30)).isoformat()
    _write_exp(tmp, "dtao", day, recent)
    act_d = P._plan_digest(d, day, TZ, now=NOW)[0]
    act_r = P._plan_digest(r, day, TZ, now=NOW)[0]
    check("dtao 30min 内 -> resummarize", act_d == "resummarize")
    check("rao 无记录 -> export1（不受 dtao 影响）", act_r == "export1")

    # 反过来：rao 刚导过，dtao 清空后应能 export
    os.remove(_state_path(tmp, "dtao"))
    _write_exp(tmp, "rao", day, recent)
    act_d2 = P._plan_digest(_cfg(tmp, "dtao"), day, TZ, now=NOW)[0]
    act_r2 = P._plan_digest(_cfg(tmp, "rao"), day, TZ, now=NOW)[0]
    check("dtao 清空后 -> export1（不受 rao 影响）", act_d2 == "export1")
    check("rao 刚导过 -> resummarize", act_r2 == "resummarize")

print("\n==== 3) force 绕过本频道节流 ====")
with tempfile.TemporaryDirectory() as tmp:
    r = _cfg(tmp, "rao")
    day = "2026-12-09"
    recent = (NOW - datetime.timedelta(minutes=30)).isoformat()
    _write_exp(tmp, "rao", day, recent)
    check("无 force -> resummarize", P._plan_digest(r, day, TZ, now=NOW)[0] == "resummarize")
    r["_force_export"] = True
    action, srcs = P._plan_digest(r, day, TZ, now=NOW)
    check("force -> export2（序号顺延）", action == "export2")
    check("force 导出不复用旧源", srcs == [])

    # force 也不碰 dtao
    d = _cfg(tmp, "dtao")
    check("dtao 仍 export1（force 只作用 rao cfg）", P._plan_digest(d, day, TZ, now=NOW)[0] == "export1")

print("\n==== 4) 上限 merge 时 force 仍能导出 ====")
with tempfile.TemporaryDirectory() as tmp:
    c = _cfg(tmp, "dtao")
    day = "2026-12-09"
    old = (NOW - datetime.timedelta(days=2)).isoformat()
    _write_exp(tmp, "dtao", day, old)
    _write_exp(tmp, "dtao", day, old)  # 达 2 次上限
    check("达上限 -> merge", P._plan_digest(c, day, TZ, now=NOW)[0] == "merge")
    c["_force_export"] = True
    check("force -> export3（越过上限）", P._plan_digest(c, day, TZ, now=NOW)[0] == "export3")

print("\n==== 5) _strip_force 参数解析 ====")
# v1.30.91：返回值从 2 元组变成 3 元组（多了 no_push），断言跟着更新
check("force 剥离", P._strip_force(["force"]) == ([], True, False))
check("日期+force", P._strip_force(["昨日", "force"]) == (["昨日"], True, False))
check("强刷别名", P._strip_force(["强刷"]) == ([], True, False))
check("无 force", P._strip_force(["2026-12-09"]) == (["2026-12-09"], False, False))
check("nopush 剥离（daily 以前漏了这个开关）",
      P._strip_force(["昨日", "nopush"]) == (["昨日"], False, True))
check("--no-push 别名", P._strip_force(["2026-12-09", "--no-push"]) == (["2026-12-09"], False, True))
check("force 与 nopush 可共存",
      P._strip_force(["昨日", "force", "nopush"]) == (["昨日"], True, True))

print("\n==== 6) _latest_digest_date 按频道匹配 ====")
with tempfile.TemporaryDirectory() as tmp:
    for fn in ("dtao_2026-12-08.digest.txt", "rao_2026-12-09.digest.txt"):
        open(os.path.join(tmp, fn), "w", encoding="utf-8").write("x")
    d = _cfg(tmp, "dtao")
    r = _cfg(tmp, "rao")
    check("dtao 最新=12-08", P._latest_digest_date(d) == "2026-12-08")
    check("rao 最新=12-09（修复前为 None）", P._latest_digest_date(r) == "2026-12-09")

print("\n==== %d passed, %d failed ====" % (len(PASS), len(FAIL)))
if FAIL:
    print("FAILED:", FAIL)
    sys.exit(1)
