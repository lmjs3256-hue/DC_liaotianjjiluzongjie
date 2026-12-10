# -*- coding: utf-8 -*-
"""治理权挑战：联合锁仓地址逐行展示回归测试（v1.30.40）。

要求：多个地址联合锁到同一挑战 hotkey 时，报告把每个 coldkey 单独列一行，
地址只显示首尾各 4 位、点击跳 taostats；明细按锁仓量降序；单地址保持旧格式。
不依赖真实 key 与网络。
"""
import re

import challenge_intel as C
import gamma_intel as G

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


def alpha(x):
    return str(int(x * 1e9))


HOT = "5FxbnWf1rjbE869u7gAmJH4wjU4qCeDMx8cYBrnW3yBpBPuh"
ADDRS = [
    "5HMtFEQ9Kw3j4mKyQKX17HutMSB5o1jLWbFMTGgVkzeS8CCx",
    "5GYPzfvLascq5WRcHEg6WH4hY44NgfAcp33XqeJXxCNv8rR9",
    "5EWDWVFhwDHW3FmC3NSv9X3xzQLqN6ymaA6bGGfkGaYN2Pxh",
]
LOCKS = [400000, 550000, 450000]   # 故意乱序，合计 1.4M > 门槛，验证按锁仓量降序


def api_single(lock_count):
    def fake(cfg, path, params=None, log=None):
        if path == "/v1/subnets/conviction":
            x = [
                {"netuid": 74, "hotkey": HOT, "coldkey": ADDRS[i % len(ADDRS)],
                 "conviction": alpha(50000),
                 "amount_locked": alpha(800000 if lock_count == 1 else LOCKS[i % len(LOCKS)]),
                 "is_owner_hotkey": False, "is_owner_coldkey": False, "perpetual": True}
                for i in range(lock_count)
            ]
            return x, len(x)
        if path == "/v1/subnets/owners":
            return [], 0
        if path == "/v1/subnets/pools":
            x = [{"netuid": 74, "alpha_out": alpha(3562285), "subnet_protocol_alpha": alpha(94292)}]
            return x, len(x)
        if path == "/v1/subnets/metrics":
            return [{"netuid": 74, "owner": "5D1VXeeSdrfyrBdMe4SNwKnRsmzrjXES9dhx6kQkCHhJUPvS",
                     "owner_hotkey": "5Dnffftud49iScqvvymjuvS4D1MP4ApenAQG2R5wg4bXGH7L",
                     "registration_timestamp": "2025-03-08T22:34:36.000Z"}], 1
        return [], 0
    return fake


def collect_with(fake):
    orig = G._api_all
    G._api_all = fake
    try:
        return C.collect({})
    finally:
        G._api_all = orig


# 1) 多地址：明细逐行、掩码+链接、按锁仓量降序
items = collect_with(api_single(3))
s = next((x for x in items if x["netuid"] == 74), None)
ck(s is not None, "SN74 保留")
ck(s and len(s["challenger_ck_detail"]) == 3, "明细数=3（去重后按 coldkey）")
ck(s and [d["locked"] for d in s["challenger_ck_detail"]] == [550000, 450000, 400000],
   "明细按锁仓量降序")
rep = C.format_report(items)
ck("以下 3 个地址联合锁仓到该 hotkey（按锁仓量降序）：" in rep, "报告标明联合地址数与目标 hotkey")
ck("挑战方 hotkey（联合锁仓目标）：" in rep, "报告明确标识锁仓目标 hotkey")
ck("永续锁=锁定量冻结不衰减" in rep, "报告含永续锁术语说明")
for a in ADDRS:
    link = "[%s](%s)" % (C._mask_addr(a), C._ACCOUNT_URL % a)
    ck(link in rep, "报告含 %s 的掩码链接" % C._mask_addr(a))
labels = re.findall(r"\[([^\]]+)\]", rep)
ck(all(a not in lab for a in ADDRS for lab in labels), "正文标签不暴露完整地址")
lines = [l for l in rep.splitlines() if l.strip().startswith(tuple("%d." % i for i in range(1, 10)))]
ck(len(lines) == 3, "每个联合地址单独一行")
ck(all("锁仓" in l and "conv" in l for l in lines), "每行带锁仓与 conviction")

# 2) 单地址：保持旧格式，不出现「联合锁仓地址」块
items1 = collect_with(api_single(1))
s1 = next((x for x in items1 if x["netuid"] == 74), None)
rep1 = C.format_report(items1)
ck(s1 and len(s1["challenger_ck_detail"]) == 1, "单地址明细数=1")
ck("个地址联合锁仓到该 hotkey" not in rep1, "单地址不显示联合块")
ck("挑战方 coldkey：" in rep1, "单地址保持旧格式")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
if FAIL:
    raise SystemExit(1)
