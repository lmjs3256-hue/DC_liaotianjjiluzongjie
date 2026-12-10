# -*- coding: utf-8 -*-
"""治理权挑战：新 owner coldkey + 衰减锁标注回归测试（v1.30.47）。

需求：
  1) 挑战方 hotkey 对应的 coldkey（链上 SubtensorModule::Owner 反查，
     挑战成功后的新 owner coldkey）必须在报告中体现；
  2) 锁仓地址若为衰减锁（perpetual=false）要标注「衰减」，永续标「永续」。
不依赖真实 key 与网络：RPC/API 全部 mock。
"""
import json

import challenge_intel as C
import gamma_intel as G

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


def alpha(x):
    return str(int(x * 1e9))


HOT = "5FxbnWf1rjbE869u7gAmJH4wjU4qCeDMx8cYBrnW3yBpBPuh"
NEW_OWNER_CK = "5EvkUSMKGmfzsoiBbRk7qWre4CFrwDAfZnGDkthYdoFQkWns"
ADDRS = [
    "5HMtFEQ9Kw3j4mKyQKX17HutMSB5o1jLWbFMTGgVkzeS8CCx",
    "5GYPzfvLascq5WRcHEg6WH4hY44NgfAcp33XqeJXxCNv8rR9",
    "5EWDWVFhwDHW3FmC3NSv9X3xzQLqN6ymaA6bGGfkGaYN2Pxh",
]

# --- 1) SS58 编解码往返 + Owner storage key ---
pub = C._hotkey_pubkey(HOT)
ck(len(pub) == 32, "SS58 解码得 32 字节公钥")
ck(C._ss58_encode(pub) == HOT, "SS58 编码往返一致")
ck(C._owner_storage_key(HOT).startswith("0x") and len(C._owner_storage_key(HOT)) == 162,
   "Owner storage key 结构正确（0x + 16+32+32 字节）")
ck(C._owner_storage_key("bad") == "", "非法地址返回空 storage key")

# --- 2) xxhash64 与 Twox128 稳定（防实现漂移） ---
ck(C._twox128(b"SubtensorModule") == C._twox128(b"SubtensorModule"), "twox128 确定性")
ck(C._twox128(b"a") != C._twox128(b"b"), "twox128 不同输入不同结果")

# --- 3) RPC 批量解析（mock _rpc_post） ---
_owner_raw = "0x" + pub.hex()  # 用同一个公钥当 coldkey value，验证 SCALE 解码路径
rpc_calls = []


def fake_rpc(cfg, payload, log=None):
    rpc_calls.append(payload)
    out = []
    for req in payload:
        out.append({"jsonrpc": "2.0", "id": req["id"], "result": _owner_raw})
    return out


orig_rpc = C._rpc_post
C._rpc_post = fake_rpc
try:
    got = C.resolve_owner_coldkeys({"taostats_api_key": "x"}, [HOT, HOT])
    ck(len(got) == 1 and got.get(HOT) == HOT, "RPC batch 批量反查 owner coldkey（去重）")
    ck(len(rpc_calls) == 1 and len(rpc_calls[0]) == 1, "同 hotkey 只发一次 RPC")
    ck(C.resolve_owner_coldkeys({"taostats_api_key": "x"}, []) == {}, "空列表不发 RPC")
finally:
    C._rpc_post = orig_rpc

# RPC 抛异常时兜底为空，不影响主流程
def boom(cfg, payload, log=None):
    raise RuntimeError("rpc down")


C._rpc_post = boom
try:
    ck(C.resolve_owner_coldkeys({"taostats_api_key": "x"}, [HOT]) == {}, "RPC 失败兜底为空")
finally:
    C._rpc_post = orig_rpc


# --- 4) collect 批量填充 challenger_owner_coldkey + 衰减/永续明细 ---
def fake_api_all(cfg, path, params=None, log=None):
    if path == "/v1/subnets/conviction":
        locks = [
            # 前两个永续，第三个衰减
            {"netuid": 74, "hotkey": HOT, "coldkey": ADDRS[0],
             "conviction": alpha(200000), "amount_locked": alpha(378000),
             "is_owner_hotkey": False, "is_owner_coldkey": False, "perpetual": True},
            {"netuid": 74, "hotkey": HOT, "coldkey": ADDRS[1],
             "conviction": alpha(180000), "amount_locked": alpha(178000),
             "is_owner_hotkey": False, "is_owner_coldkey": False, "perpetual": True},
            {"netuid": 74, "hotkey": HOT, "coldkey": ADDRS[2],
             "conviction": alpha(100000), "amount_locked": alpha(162000),
             "is_owner_hotkey": False, "is_owner_coldkey": False, "perpetual": False},
        ]
        return locks, len(locks)
    if path == "/v1/subnets/owners":
        return [], 0
    if path == "/v1/subnets/pools":
        return [{"netuid": 74, "alpha_out": alpha(3562285), "subnet_protocol_alpha": alpha(94292)}], 1
    if path == "/v1/subnets/metrics":
        return [{"netuid": 74, "owner_hotkey": "5Dnffftud49iScqvvymjuvS4D1MP4ApenAQG2R5wg4bXGH7L",
                 "owner": "5D1VXeeSdrfyrBdMe4SNwKnRsmzrjXES9dhx6kQkCHhJUPvS",
                 "registration_timestamp": "2025-03-08T00:00:00Z"}], 1
    return [], 0


def fake_resolve(cfg, hotkeys, log=None):
    return {HOT: NEW_OWNER_CK}


orig_api, orig_resolve = G._api_all, C.resolve_owner_coldkeys
G._api_all, C.resolve_owner_coldkeys = fake_api_all, fake_resolve
try:
    items = C.collect({})
finally:
    G._api_all, C.resolve_owner_coldkeys = orig_api, orig_resolve

s = next((x for x in items if x["netuid"] == 74), None)
ck(s is not None, "SN74 保留（锁总量达门槛）")
ck(s and s["challenger_owner_coldkey"] == NEW_OWNER_CK, "collect 填充新 owner coldkey")
ck(s and len(s["challenger_ck_detail"]) == 3, "联合锁仓明细 3 个地址")
kinds = {d["coldkey"]: d["perpetual"] for d in s["challenger_ck_detail"]}
ck(kinds.get(ADDRS[0]) is True and kinds.get(ADDRS[1]) is True, "永续锁 perpetual=True")
ck(kinds.get(ADDRS[2]) is False, "衰减锁 perpetual=False")

# --- 5) 报告展示 ---
rep = C.format_report(items)
ck("挑战成功后新 owner coldkey" in rep, "报告含新 owner coldkey 字段")
ck("[%s](%s)" % (C._mask_addr(NEW_OWNER_CK), C._ACCOUNT_URL % NEW_OWNER_CK) in rep,
   "报告含新 owner coldkey 掩码链接（可点跳 taostats）")
ck(NEW_OWNER_CK not in "\n".join(
    [l.split("]")[0] for l in rep.splitlines() if "owner coldkey" in l]),
   "正文标签不暴露新 owner coldkey 完整地址")
ck("（衰减）" in rep, "报告标注衰减锁")
ck("（永续）" in rep, "报告标注永续锁")
detail_lines = [l for l in rep.splitlines() if l.strip()[:2] in ("1.", "2.", "3.")]
ck(len(detail_lines) == 3, "每个联合地址单独一行")
ck(sum("（衰减）" in l for l in detail_lines) == 1, "仅衰减锁那一行标注（衰减）")
# 完整地址只在 URL 里，不在正文标签里
labels = " ".join(
    __import__("re").findall(r"\[([^\]]+)\]", rep))
for a in ADDRS + [NEW_OWNER_CK, HOT]:
    ck(a not in labels, "正文不暴露完整地址 %s" % a[:8])

# --- 6) 单地址格式（老数据回退）仍正常 ---
def fake_single(cfg, path, params=None, log=None):
    if path == "/v1/subnets/conviction":
        # 锁总量 700K > 门槛 ~644K，单地址衰减锁
        return [{"netuid": 74, "hotkey": HOT, "coldkey": ADDRS[0],
                 "conviction": alpha(550000), "amount_locked": alpha(700000),
                 "is_owner_hotkey": False, "is_owner_coldkey": False, "perpetual": False}], 1
    return fake_api_all(cfg, path, params)


G._api_all = fake_single
try:
    items1 = C.collect({})
finally:
    G._api_all = orig_api
rep1 = C.format_report(items1)
ck("挑战方 coldkey：" in rep1, "单地址保留旧格式")
ck("（衰减）" in rep1, "单地址衰减锁也标注")
ck("个地址联合锁仓到该 hotkey" not in rep1, "单地址不显示联合块")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
if FAIL:
    raise SystemExit(1)
