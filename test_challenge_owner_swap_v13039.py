# -*- coding: utf-8 -*-
"""治理权挑战 owner 冷钱包 swap 回归测试（v1.30.39）。

SN74 于 2025-10-21 发生 coldkey swap：owner 从 5HdKJJ… 换成 5D1VX…。
taostats /owners 返回的是「变更历史」（新→旧两条），旧版用 dict 覆盖
取到最后一条历史，把已换掉的旧 owner 当成当前 owner 显示在报告里。
本测试锁定三层来源优先级：metrics.owner > owners 最新 block > conviction 反推。
不依赖真实 key 与网络。
"""
import challenge_intel as C
import gamma_intel as G

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


def alpha(x):
    return str(int(x * 1e9))


CUR_OWNER = "5D1VXeeSdrfyrBdMe4SNwKnRsmzrjXES9dhx6kQkCHhJUPvS"   # 当前 owner（swap 后）
OLD_OWNER = "5HdKJJHNG2Zh2rkSrHjPoRa8xQ9Mq8NgQwfREDCpTawLa1aQ"   # 旧 owner（被换掉）
OWNER_HOT = "5Dnffftud49iScqvvymjuvS4D1MP4ApenAQG2R5wg4bXGH7L"
CHAL_HOT = "5FxbnWf1rjbE869u7gAmJH4wjU4qCeDMx8cYBrnW3yBpBPuh"


def make_locks():
    return [
        *[{"netuid": 74, "hotkey": CHAL_HOT, "coldkey": "5Csupporter%d" % i,
           "conviction": alpha(68000), "amount_locked": alpha(125000),
           "is_owner_hotkey": False, "is_owner_coldkey": False, "perpetual": True}
          for i in range(8)],
        # 旧 owner 的自锁行（swap 前留下的），应被排除，不能算作挑战方
        {"netuid": 74, "hotkey": OWNER_HOT, "coldkey": OLD_OWNER,
         "conviction": alpha(900000), "amount_locked": alpha(900000),
         "is_owner_hotkey": True, "is_owner_coldkey": False, "perpetual": True},
    ]


def api_meta_owner(met_owner):
    """构造 fake api_all：metrics 带/不带 owner 字段，owners 返回历史两条。"""
    def fake(cfg, path, params=None, log=None):
        if path == "/v1/subnets/conviction":
            x = make_locks(); return x, len(x)
        if path == "/v1/subnets/owners":
            # API 返回顺序：新→旧（第一条是当前，后面是历史）
            x = [
                {"netuid": 74, "block_number": 6704265, "owner": CUR_OWNER,
                 "previous_owner": OLD_OWNER, "is_coldkey_swap": True},
                {"netuid": 74, "block_number": 5086205, "owner": OLD_OWNER,
                 "previous_owner": None, "is_coldkey_swap": False},
            ]
            return x, len(x)
        if path == "/v1/subnets/pools":
            x = [{"netuid": 74, "alpha_out": alpha(3562285), "subnet_protocol_alpha": alpha(94292)}]
            return x, len(x)
        if path == "/v1/subnets/metrics":
            m = {"netuid": 74, "owner_hotkey": OWNER_HOT,
                 "registration_timestamp": "2025-03-08T22:34:36.000Z"}
            if met_owner:
                m["owner"] = met_owner
            return [m], 1
        return [], 0
    return fake


def collect_with(fake):
    orig = G._api_all
    G._api_all = fake
    try:
        return C.collect({})
    finally:
        G._api_all = orig


# 1) metrics.owner 优先（权威当前快照）——旧 owner 不再被误显示
items = collect_with(api_meta_owner(CUR_OWNER))
s = next((x for x in items if x["netuid"] == 74), None)
ck(s is not None, "SN74 有实质挑战")
ck(s and s["owner_coldkey"] == CUR_OWNER, "metrics.owner 优先：显示当前 owner 5D1VX…")
ck(s and s["owner_coldkey"] != OLD_OWNER, "不再显示被换掉的旧 owner 5HdKJJ…")
ck(s and s["owner_hotkey"] == OWNER_HOT, "owner hotkey 正确")
ck(s and s["challenger_hotkey"] == CHAL_HOT, "挑战 hotkey 未被 owner 自锁行混淆")
ck(s and s["challenger_supporters"] == 8, "8 个联合锁仓地址")

# 2) metrics 无 owner 时，owners 历史表按 block_number 取最新（不是 dict 覆盖取最旧）
items2 = collect_with(api_meta_owner(None))
s2 = next((x for x in items2 if x["netuid"] == 74), None)
ck(s2 and s2["owner_coldkey"] == CUR_OWNER, "兜底：owners 历史表按最新 block 取当前 owner")
ck(s2 and s2["owner_coldkey"] != OLD_OWNER, "兜底：不被历史旧记录覆盖")

# 3) 报告正文显示当前 owner，旧 owner 不出现在掩码标签里
rep = C.format_report(items)
cur_mask = C._mask_addr(CUR_OWNER)
old_mask = C._mask_addr(OLD_OWNER)
ck(cur_mask in rep, "报告含当前 owner 掩码 %s" % cur_mask)
ck(old_mask not in rep.split("链上快照")[0] or "%s…" % old_mask[:4] not in rep,
   "报告不把旧 owner 当被挑战方")
ck("被挑战 owner" in rep, "报告含被挑战 owner 字段")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
if FAIL:
    raise SystemExit(1)
