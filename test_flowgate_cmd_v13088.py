# -*- coding: utf-8 -*-
"""排放门查询命令回归测试（v1.30.88）。

用户要求：
  「需要增加（/flowgate）。然后推送一次当前价格门和资金门以及主网版本的当前状态，
    不要写什么模拟变更。」

因此本测试要卡死三件事：
  ① /flowgate 命令存在、别名认得出、分发走 _fg_snapshot；
  ② 播报文案含主网版本 + 区块 + 价格门 + 资金门 + 其余四项，一个都不能少；
  ③ 文案里**绝不能出现「从 A 变到 B」这种变更措辞**（用户明确不要模拟变更），
     也不出现「已被激活」「变更」等暗示刚发生事件的词。
  ④ snapshot() 只读不写：不得改动本地基线文件，不得触发推送。
全部用假数据，不发任何网络请求。
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import flowgate_watch as FW
import tg_listener as TL

_fails = []
_n_ok = 0


def ck(cond, name, extra=""):
    global _n_ok
    print(("  OK   " if cond else "  FAIL ") + name + (("  -> " + str(extra)) if not cond else ""))
    if not cond:
        _fails.append(name)
    else:
        _n_ok += 1


STATE = {
    "FlowGateEnabled": False,
    "PriceGateEnabled": True,
    "FlowPriceMaturityLambda": 1.0,
    "FlowGateTemperature": 50.0,
    "FlowStartBlock": 9750434,
    "EmissionBarRank": 48,
}
META = {"spec_version": 604, "block": 9833804, "spec_name": "node-subtensor"}

print("[1] 播报必须交代主网版本与区块")

txt = FW.build_snapshot(STATE, meta=META, last={"at": 1798609675, "block": 9833700}, now=1798610000)
ck("runtime v604" in txt, "写明当前主网 runtime 版本")
ck("9,833,804" in txt, "写明当前区块高度（带千分位）")
ck("v509" in txt, "未登记 604 时给出已知的 v509 上线参照")
ck("未登记该版上线时间" in txt, "查不到的版本如实标注未登记，不编造上线时间")

print("[2] 价格门与资金门的当前值都要在")

ck("资金流门（Flow Gate）**：关闭" in txt, "资金门当前值：关闭")
ck("价格门（Price Gate）**：开启" in txt, "价格门当前值：开启")
ck("成熟价格折扣 λ**：1" in txt, "λ=1")
ck("流排名温度 T**：50" in txt, "T=50")
ck("资金流记账起始块**：9,750,434" in txt, "起始块（带千分位，不出现裸数字）")
ck("价格门参考位次**：48" in txt, "参考位次 48")

print("[3] 六项都要有一句「当下怎么理解」")

for n in FW._ITEMS:
    u = FW._understand_text(n, STATE.get(n), STATE)
    ck(bool(u), "有现状解读：%s" % n)
    ck(u in txt, "解读已渲染进正文：%s" % n)

print("[4] 绝不能出现「变更」措辞（用户明确不要模拟变更）")

banned = ["→", "->", "已被激活", "参数变更", "从「", "改为", "变成", "变更前", "原「", "🔄"]
for b in banned:
    ck(b not in txt, "正文不含变更措辞：%s" % b, [l for l in txt.split("\n") if b in l][:2])

print("[5] 读取失败时如实说失败，不拿旧值冒充")

txt2 = FW.build_snapshot(STATE, meta={}, last={"at": 1798609675, "block": 9833700}, now=1798610000)
ck("读取失败" in txt2, "区块读取失败时明确写「读取失败」")
ck("runtime v" not in txt2, "版本读取失败时不编造版本号")

print("[6] snapshot() 只读：不改基线、不推送")

_orig_read = FW.read_state
_orig_meta = FW.read_chain_meta
_orig_save = FW._save_state
_saved = []
FW.read_state = lambda cfg, log=None: dict(STATE)
FW.read_chain_meta = lambda cfg, log=None: dict(META)
FW._save_state = lambda st: _saved.append(st)
try:
    body, err = FW.snapshot({"x": 1})
finally:
    FW.read_state = _orig_read
    FW.read_chain_meta = _orig_meta
    FW._save_state = _orig_save
ck(err == "", "snapshot 成功时无错误")
ck(bool(body) and "runtime v604" in body, "snapshot 返回完整正文")
ck(_saved == [], "snapshot 未写基线文件（只读语义）", _saved)

print("[7] 读链失败时 snapshot 返回空 + 原因")

_orig_read = FW.read_state
FW.read_state = lambda cfg, log=None: None
try:
    b2, e2 = FW.snapshot({"x": 1})
finally:
    FW.read_state = _orig_read
ck(b2 is None, "读链失败返回 None")
ck("读取失败" in (e2 or ""), "读链失败给出原因，不改用旧值", e2)

print("[8] TG 命令已接线且别名齐全")

_sent = []
_orig_send = TL.safe_send


def _fake_send(chat_id, text, markup=None, retries=1):
    _sent.append((str(chat_id), text))
    return True


TL.safe_send = _fake_send
TL.send_async = lambda chat_id, text, markup=None: _sent.append((str(chat_id), text))
_orig_snap = FW.snapshot
FW.snapshot = lambda cfg, log=None: (FW.build_snapshot(STATE, meta=META), "")
try:
    for alias in ("flowgate", "资金门", "流门", "价格门", "fg", "emission_gate"):
        _sent.clear()
        TL.handle("/" + alias, "123")
        ck(any("排放门" in t for _c, t in _sent), "别名可用：/%s" % alias,
           [t[:30] for _c, t in _sent])
    # push 模式：正文发到配置的 chat
    _sent.clear()
    _orig_cfg = TL.P._CFG
    TL.P._CFG = {"telegram_chat_id": "999"}
    TL.handle("/flowgate push", "123")
    ck(any("runtime v604" in t for c, t in _sent if c == "999"), "push 播报到配置的 chat_id",
       [c for c, _t in _sent])
finally:
    TL.safe_send = _orig_send
    FW.snapshot = _orig_snap
    TL.P._CFG = _orig_cfg

print("[9] 帮助文本与 BotFather 命令表已收录")


def _src(fn):
    with open(fn, encoding="utf-8") as f:
        return f.read()


_help = _src("tg_listener.py")
ck("/flowgate 排放门当前状态" in _help, "HELP 里有 /flowgate 说明")
ck("/flowgate push" in _help, "HELP 说明 push 用法")
_bf = _src("botfather_commands.txt")
ck(re.search(r"^flowgate - ", _bf, re.M) is not None, "BotFather 命令表已登记 flowgate")

print()
if _fails:
    print("FAILED %d 项：" % len(_fails))
    for f in _fails:
        print("  - " + f)
    raise SystemExit(1)
print("全部通过（%d 项断言）" % _n_ok)
