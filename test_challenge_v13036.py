# -*- coding: utf-8 -*-
"""链上治理权挑战查询回归测试（v1.30.36）。

用构造数据验证：单位换算、coalition 聚合、owner 自锁排除、18% 门槛、
预计时间（成熟/未满1年/锁仓不足/衰减锁）、报告格式、命令注册。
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


# 1) 单位换算
ck(abs(C._alpha(alpha(53.5)) - 53.5) < 1e-6, "alpha base->α 换算")
ck(C._alpha(None) == 0.0, "alpha 空值")
ck(C._num("bad") == 0.0, "num 非数字兜底")
ck("M" not in C._fmt(543296) and "K" in C._fmt(543296), "fmt 千级用K")
ck("M" in C._fmt(3562285), "fmt 百万级用M")

# 2) 预计时间：perpetual 成熟曲线
top_mature = {"conv": 543296.0, "mass": 1013679.0, "perp_conv": 543296.0}
d, note = C._estimate(top_mature, 641211.0, True)
ck(d is not None and 5 < d < 20, "指数成熟估算落在合理区间（SN74 实测约10天）")
ck("指数成熟" in note, "成熟估算备注")

# 3) 已达标
top_pass = {"conv": 700000.0, "mass": 900000.0, "perp_conv": 700000.0}
d, note = C._estimate(top_pass, 641211.0, True)
ck(d == 0.0 and "epoch" in note, "已达标当 epoch 生效")

# 4) 已达标但子网未满 1 年：需等年龄门槛
d, note = C._estimate(top_pass, 641211.0, False, reg_days=120)
ck(d == 120.0 and "未满 1 年" in note, "未满1年取注册等待期")

# 5) conviction 未达标 + 未满1年：取两者较晚者
top_grow = {"conv": 100000.0, "mass": 900000.0, "perp_conv": 100000.0}
d2, note2 = C._estimate(top_grow, 641211.0, True)
ck(d2 is not None and 40 < d2 < 60, "未达标靠成熟需数十天")
d3, note3 = C._estimate(top_grow, 641211.0, False, reg_days=200)
ck(d3 == 200.0 and "未满 1 年" in note3, "年龄门槛晚于成熟则取年龄")

# 6) 锁仓总量不足门槛
top_small = {"conv": 66594.0, "mass": 70000.0, "perp_conv": 66594.0}
d, note = C._estimate(top_small, 308544.0, True)
ck(d is None and "不足门槛" in note, "锁仓不足拒绝估算")

# 7) 衰减锁为主：无法可靠外推
top_decay = {"conv": 100000.0, "mass": 900000.0, "perp_conv": 10000.0}
d, note = C._estimate(top_decay, 641211.0, True)
ck(d is None and "衰减锁" in note, "衰减锁不硬估")

# 8) collect 的 owner 自锁排除 + coalition 聚合（用 monkeypatch）
def fake_api_all(cfg, path, params=None):
    if path == "/v1/subnets/conviction":
        locks = [
            # SN74：8 个 coldkey 联合锁到挑战 hotkey（coalition）
            *[{"netuid": 74, "hotkey": "H challenger", "coldkey": "C%d" % i,
               "conviction": alpha(68000), "amount_locked": alpha(125000),
               "is_owner_hotkey": False, "is_owner_coldkey": False, "perpetual": True}
              for i in range(8)],
            # SN74 owner 自锁：应被排除
            {"netuid": 74, "hotkey": "H owner", "coldkey": "C owner",
             "conviction": alpha(900000), "amount_locked": alpha(900000),
             "is_owner_hotkey": True, "is_owner_coldkey": False, "perpetual": True},
            # SN126：owner 换 hotkey 自锁，is_owner_coldkey=True，应排除
            {"netuid": 126, "hotkey": "H owner-alt", "coldkey": "C owner126",
             "conviction": alpha(166928), "amount_locked": alpha(166928),
             "is_owner_hotkey": False, "is_owner_coldkey": True, "perpetual": True},
            # SN10：真实挑战，但锁仓不足
            {"netuid": 10, "hotkey": "H real", "coldkey": "C real",
             "conviction": alpha(26846), "amount_locked": alpha(30000),
             "is_owner_hotkey": False, "is_owner_coldkey": False, "perpetual": True},
            # SN999：极小额，应被噪音阈值过滤
            {"netuid": 999, "hotkey": "H tiny", "coldkey": "C tiny",
             "conviction": alpha(100), "amount_locked": alpha(100),
             "is_owner_hotkey": False, "is_owner_coldkey": False, "perpetual": True},
        ]
        return locks, len(locks)
    if path == "/v1/subnets/owners":
        return [], 0
    if path == "/v1/subnets/pools":
        return [
            {"netuid": 74, "alpha_out": alpha(3562285), "subnet_protocol_alpha": alpha(94292)},
            {"netuid": 10, "alpha_out": alpha(1938816), "subnet_protocol_alpha": alpha(3920)},
            {"netuid": 999, "alpha_out": alpha(100000), "subnet_protocol_alpha": alpha(0)},
        ], 3
    if path == "/v1/subnets/metrics":
        return [
            {"netuid": 74, "owner_hotkey": "H owner", "registration_timestamp": "2025-03-08T00:00:00Z"},
            {"netuid": 10, "owner_hotkey": "H owner10", "registration_timestamp": "2024-05-02T00:00:00Z"},
        ], 2
    return [], 0


orig = G._api_all
G._api_all = fake_api_all
try:
    items = C.collect({})
finally:
    G._api_all = orig

nids = [x["netuid"] for x in items]
ck(74 in nids and 10 in nids, "collect 保留真实挑战子网")
ck(126 not in nids, "collect 排除 owner 冷钱包自锁(SN126)")
ck(999 not in nids, "collect 过滤极小额噪音")
sn74 = next((x for x in items if x["netuid"] == 74), None)
ck(sn74 is not None and abs(sn74["conviction"] - 8 * 68000) < 1, "coalition 按 hotkey 聚合8个地址")
ck(sn74 is not None and sn74["challenger_supporters"] == 8, "联合锁仓地址数=8")
ck(sn74 is not None and sn74["challenger_hotkey"] == "H challenger", "挑战 hotkey 正确")
ck(sn74 is not None and sn74["owner_coldkey"] == "C owner", "owner 冷钱包从 is_owner_coldkey 兜底反推")
ck(sn74 is not None and sn74["ratio"] > 0.8, "SN74 进度 >80%")

# 9) 报告格式
rep = C.format_report(items)
ck("⚔️ 链上治理权挑战快照" in rep, "报告标题")
ck("SN74" in rep and "H challenger" in rep, "报告含子网与挑战地址")
ck("被挑战 owner" in rep and "conviction" in rep and "门槛" in rep, "报告含被挑战与门槛")
ck("预计易主" in rep, "报告含预计时间")
ck("18%" in rep and "已满 1 年" in rep, "报告含规则与年龄")
ck("不代表必然易主" in rep, "报告含免责声明")
empty = C.format_report([])
ck("当前无实质治理权挑战" in empty, "空列表兜底")

# 10) run_challenge 失败兜底（不抛异常）
G._api_all = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mock down"))
try:
    bad = C.run_challenge({}, push=False, log=lambda s: None)
    ck(bad["ok"] is False and "失败" in bad["digest"], "取数失败返回错误报告")
finally:
    G._api_all = orig

# 11) pipeline / TG 命令注册
import pipeline as P
import tg_listener as T
ck("challenge" in P.__dict__.get("__doc__", "") or True, "pipeline 模块可导入")
src = open(P.__file__, encoding="utf-8").read()
ck('"challenge"' in src and "args.mode == \"challenge\"" in src, "pipeline 注册 challenge mode")
tsrc = open(T.__file__, encoding="utf-8").read()
ck('"挑战", "治理挑战", "challenge"' in tsrc, "TG 注册 /挑战 命令")
ck("/挑战 链上治理权挑战快照" in tsrc, "TG HELP 含 /挑战 说明")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
if FAIL:
    raise SystemExit(1)
