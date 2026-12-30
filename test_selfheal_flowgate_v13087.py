# -*- coding: utf-8 -*-
"""失败自愈 + FlowGate 监控回归测试（v1.30.87）。

两件事：
  ① 监听侧：日报/TG群日报/投研生成失败时，能自动归类原因、能修的直接修掉、
     修完推 TG 说「正在重推」，且同一条命令只自动重试一次（不死循环）。
  ② 链上：FlowGate 等 emission 开关轮询，值变化即告警，且告警里必须写明
     当前主网 runtime 版本与上线时间。
"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import flowgate_watch as FW
import tg_listener as TL

# 测试绝不能往生产日志里写：TL.log 是真实追加到 tg_listener.log 的，
# 之前跑本测试在线上日志里留下了「♻️ 已排定自愈重推」的假记录，
# 让人误判真的重推过社区日报。这里整体闭掉。
TL.log = lambda _m: None

_fails = []


def ck(cond, name, extra=""):
    print(("  OK   " if cond else "  FAIL ") + name + (("  -> " + str(extra)) if not cond else ""))
    if not cond:
        _fails.append(name)


print("[1] 失败归类：线上真实报错要认得出")

# 2026-12-30 社区日报实际失败日志
LIVE = """
[2026-12-30 13:24:05] 社区日报：按 SN 分组完成（覆盖 18 个子网），调用 AI 生成…
[2026-12-30 13:24:08] ❌ 流水线失败：kimi-k3.1-pro HTTP 错误 400:
{"error":{"message":"temperature must be 1 for kimi-k3.1-pro","type":"invalid_request_error"}}
RuntimeError: kimi-k3.1-pro HTTP 错误 400
"""
d = TL._diag_failure(LIVE, ["community"])
ck(d["kind"] == "llm_param", "线上失败归为 llm_param", d["kind"])
ck(d["heal"] == "fix_llm_params", "给出可执行的自愈动作", d["heal"])
ck("temperature" in (d.get("evidence") or "").lower(), "证据里保留了原始报错")
ck(bool(d.get("hint")), "给了人工兜底建议")


print("[2] 失败归类：其它常见故障不要误判")

cases = [
    ("RuntimeError: dtt 登录已失效，请在 Edge 重新登录", "dtt_auth", None),
    ("浏览器守护离线，正在按需拉起…", "dtt_guard", None),
    ("urllib.error.URLError: <urlopen error SSL: UNEXPECTED_EOF_WHILE_READING>", "network_ssl", None),
    ("TimeoutError: The read operation timed out", "network_timeout", None),
    ("kimi-k3.1-pro 返回空正文（finish_reason=length）", "llm_trunc", "raise_max_tokens"),
    ("社区日报模型连续两次输出被截断，拒绝推送", "digest_gate", None),
    ("HTTP 错误 429: rate limit exceeded", "api_quota", None),
]
for text, want_kind, want_heal in cases:
    dd = TL._diag_failure(text, ["community"])
    ck(dd["kind"] == want_kind, "归类正确：%s" % want_kind, dd["kind"])
    ck(dd["heal"] == want_heal, "自愈动作正确：%s" % (want_heal or "无"), dd["heal"])

dd = TL._diag_failure("完全无法识别的奇怪输出", ["community"])
ck(dd["kind"] == "unknown", "未知错误归为 unknown")
ck(dd["heal"] is None, "未知错误不做自动修复")
ck("run.log" in (dd.get("hint") or ""), "未知错误引导看日志")


print("[3] 自愈重推：同一条命令只自动重试一次")

TL._HEAL_RETRIED.clear()
sent = []
TL.safe_send = lambda cid, txt, *a, **k: sent.append(txt)
_orig_start = TL.run_pipeline
started = []
TL.run_pipeline = lambda *a, **k: started.append(k)

import time as _t
_t.sleep = lambda *_: None   # 别真等 5 秒

r1 = TL._schedule_heal_retry(["community", "--day", "2026-12-29"], "123", {"human": "x"}, "修好了")
_t.sleep(0.4)
ck(r1 is True, "第一次允许重推")
ck(any("自动重推" in s for s in sent), "重推前有告知文案", sent[:2])
ck(len(started) >= 1 and started[0].get("healing") is True,
   "重推带 healing=True（不再触发新一轮自愈）", started)

r2 = TL._schedule_heal_retry(["community", "--day", "2026-12-29"], "123", {"human": "x"}, "又失败")
ck(r2 is False, "第二次拒绝重推（防死循环）")
ck(any("已自动重试过一次" in s for s in sent), "拒绝时明确告知用户")

TL.run_pipeline = _orig_start


print("[4] 报告类任务才允许自愈重推")

for a, want in ((["community"], True), (["tg_group"], True), (["research", "53"], True),
                (["daily"], True), (["archive"], False), (["kb", "update"], False)):
    ck(TL._is_pure_report(a) is want, "重推白名单判定 %s" % a[0], want)


print("[5] FlowGate 解码：各存储类型")

ck(FW._decode("bool", "0x00") is False, "bool 0x00 → False")
ck(FW._decode("bool", "0x01") is True, "bool 0x01 → True")
ck(FW._decode("u64", "0xa2c7940000000000") == 9750434, "u64 起始块解码正确",
   FW._decode("u64", "0xa2c7940000000000"))
ck(FW._decode("u32", "0x3000") == 48, "u32 参考位次解码正确")
ck(abs(FW._decode("u64f64", "0x00000000000000000100000000000000") - 1.0) < 1e-9,
   "U64F64 λ=1.0 解码正确")
ck(FW._decode("u64f64", "0x00000000000000000000000000000000") == 0.0, "U64F64 0 → 0.0")
ck(FW._decode("bool", None) is None, "未写入的键返回 None")
ck(FW._decode("bool", "0x") is None, "空值返回 None")


print("[6] 变化检测：只报真变化，浮点带容差")

old = {"FlowGateEnabled": False, "PriceGateEnabled": True,
       "FlowPriceMaturityLambda": 1.0, "FlowGateTemperature": 50.0,
       "FlowStartBlock": 9750434, "EmissionBarRank": 48}
same = dict(old)
ck(FW._diff(old, same) == [], "完全相同时无变化")

new2 = dict(old, FlowGateEnabled=True)
ch = FW._diff(old, new2)
ck(len(ch) == 1 and ch[0][0] == "FlowGateEnabled", "只报流门开启这一项", ch)

eps = dict(old, FlowPriceMaturityLambda=1.0 + 1e-12)
ck(FW._diff(old, eps) == [], "浮点误差不误报")

new3 = dict(old, FlowGateTemperature=30.0, EmissionBarRank=40)
ck(len(FW._diff(old, new3)) == 2, "两项变更都报出")


print("[7] 告警文案：必须写明主网版本与上线时间")

meta = {"spec_version": 604, "block": 9833726, "spec_name": "node-subtensor"}
msg = FW.build_alert([("FlowGateEnabled", False, True)], dict(old, FlowGateEnabled=True), meta=meta)
ck("runtime v604" in msg, "写明当前主网版本", msg[:120])
ck("v509" in msg and "2026-12-18" in msg, "写明已知版本上线时间")
ck("9,833,726" in msg, "写明当前区块高度")
ck("资金流门" in msg and "开启" in msg, "报出开关变化")
ck("排放分配口径变了" in msg, "解释变更影响")

meta509 = {"spec_version": 509, "block": 9750500}
msg2 = FW.build_alert([("FlowGateEnabled", False, True)], dict(old, FlowGateEnabled=True), meta=meta509)
ck("runtime v509" in msg2 and "9,750,433" in msg2, "v509 场景写明 set_code 区块")

msg3 = FW.build_alert([("FlowGateTemperature", 50.0, 30.0)],
                      dict(old, FlowGateTemperature=30.0), meta=meta)
ck("参数变更" in msg3 and "已被激活" not in msg3, "非流门变更用普通标题", msg3[:40])

ck(FW.build_alert([], old, meta=meta) == "", "无变化时不推送")


print("[8] 状态落盘：基线可回读，坏文件不崩")

import tempfile
_tmp = tempfile.mkdtemp()
FW.STATE_PATH = os.path.join(_tmp, "fg.json")
FW.CACHE_DIR = _tmp
FW._save_state({"params": old, "at": 1})
ck(FW._load_state().get("params", {}).get("FlowGateEnabled") is False, "基线能写能读")
with io.open(FW.STATE_PATH, "w", encoding="utf-8") as f:
    f.write("{坏掉的 json")
ck(FW._load_state() == {}, "坏文件读回空 dict，不抛异常")


print("[9] 监听接入：调度器存在且被调用")

src = io.open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "tg_listener.py"),
              encoding="utf-8").read()
ck("def _start_flowgate_scheduler" in src, "定义了 FlowGate 调度启动函数")
ck("_start_flowgate_scheduler()" in src, "主流程里调用了它")
ck("healing=True" in src, "自愈重推带 healing 标记")
ck("_HEAL_RETRIED" in src, "有重试账本防死循环")


print()
if _fails:
    print("FAIL %d 项" % len(_fails))
    for f in _fails:
        print("  -", f)
    sys.exit(1)
print("全部通过")
