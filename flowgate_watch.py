# -*- coding: utf-8 -*-
"""FlowGate / PriceGate 链上开关监控（v1.30.87）。

背景（2026-12-30 用户要求「增加 flowgate 开启监控，第一时间推送到 tg」）：
Runtime V509 引入三阶段 emission 加权 —— 成熟价格折扣 → 价格门（v508 的 Hill gate）
→ 资金流门（flow gate）。链上启用时 FlowGateEnabled = false、PriceGateEnabled = true、
FlowPriceMaturityLambda = 0，所以排放规则与 v508 完全一致。只要 root 调
AdminUtils.sudo_enable_flow_gate（call index 143）把 FlowGateEnabled 置 true，
全网的排放分配逻辑就会**第一次**改按「资金流排名」加权，这是所有子网持有者都要
重新定价的事件。

为什么必须轮询而不是订阅事件：
  sudo_enable_flow_gate 被明确记录为「emits no event」（admin-utils lib.rs L3018-L3029），
  链上不会抛任何 event 可供订阅。唯一可靠的发现方式是周期性读存储项本身。
  好在这些都是 plain value（无 key 的普通存储），一次 JSON-RPC batch 全读完，
  开销只有一次 HTTP 请求。

监控范围（都是 emission 分配的关键开关，缺一个就无法还原当日排放口径）：
  FlowGateEnabled        0/1  flow gate 是否生效          ← 主目标
  PriceGateEnabled       0/1  价格门是否生效
  FlowPriceMaturityLambda U64F64  成熟价格折扣强度 λ
  FlowGateTemperature    U64F64  流排名 sigmoid 的温度 T（越小越陡）
  FlowStartBlock         u64   资金流记账起始块
  EmissionBarRank        u32   价格门参考位次（v509 记录为 48）

设计约束：
  ① 状态落盘 cache/flowgate_state.json，重启不重复告警——只在值**变化**时推 TG；
  ② 首次运行只建基线、不推送（否则一启动就发一条无意义的「当前未开启」）；
  ③ 任一链上读取失败都不影响主循环，也不覆盖已有基线（避免抖动造成假告警）；
  ④ 推送文案给出「变化前后 + 影响解释 + 区块高度」，让人一眼知道要不要动手。
"""
import json
import os
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(HERE, "cache")
STATE_PATH = os.path.join(CACHE_DIR, "flowgate_state.json")

# 轮询间隔（秒）。这不是高频事件：sudo 调用要 root 多签，一天最多几次。
# 10 分钟一次意味着一小时内必能发现，而一天只有 144 次链上读，配额压力可忽略。
POLL_SEC = 600

# 需要读的存储项 → (解析方式, 中文名, 默认值)
_ITEMS = {
    "FlowGateEnabled":          ("bool",   "资金流门（Flow Gate）", False),
    "PriceGateEnabled":         ("bool",   "价格门（Price Gate）", True),
    "FlowPriceMaturityLambda":  ("u64f64", "成熟价格折扣 λ", 0.0),
    "FlowGateTemperature":      ("u64f64", "流排名温度 T", 50.0),
    "FlowStartBlock":           ("u64",    "资金流记账起始块", None),
    "EmissionBarRank":          ("u64",    "价格门参考位次", None),
}

# 已知的 runtime 上线节点（区块 → 说明），用于在推送里写明「何时上线、现跑哪版」。
# 只记录能核实的：v509 的 set_code 区块与执行块来自 Subtensor 官方 runtime 参考页。
_RUNTIME_NOTES = {
    509: ("2026-12-18 16:00:54 UTC", 9750433,
          "引入三阶段 emission 加权（成熟价格折扣 → 价格门 → 资金流门）；"
          "上线时 FlowGate=false、PriceGate=true、λ=0，排放与 v508 完全一致，"
          "等 root 单独激活流门"),
}
# v509 之后到当前 604 之间的版本说明先留空——不猜未核实的变更内容，
# 推送只如实报「当前 specVersion」，需要细节时再查官方 runtime 参考页。


def _storage_key(name):
    """SubtensorModule 的 twox128 前缀 + 存储项名 twox128。"""
    import challenge_intel as CI
    return "0x" + CI._twox128(b"SubtensorModule").hex() + CI._twox128(name.encode()).hex()


def _decode(kind, hexval):
    """按类型解码 state_getStorage 返回的十六进制。None 表示该键未写入。"""
    if not hexval or not isinstance(hexval, str) or hexval == "0x":
        return None
    raw = bytes.fromhex(hexval[2:] if hexval.startswith("0x") else hexval)
    if kind == "bool":
        return bool(raw[0]) if raw else None
    if kind == "u32":
        return int.from_bytes(raw[:4], "little")
    if kind == "u64":
        return int.from_bytes(raw[:8], "little")
    if kind == "u64f64":
        # substrate fixed U64F64：u128 位模式，整数部分 = bits / 2^64
        bits = int.from_bytes(raw[:16], "little")
        return bits / float(1 << 64)
    if kind == "u128":
        return int.from_bytes(raw[:16], "little")
    return None


def read_state(cfg, log=None):
    """读全部开关。返回 {name: value}；任何一项读失败则整次失败（返回 None）。

    为什么整次失败而不是部分成功：这些参数是**一套**排放口径，只拿到一半
    容易得出错误结论（比如只看到 FlowGateEnabled=true 却不知道 λ 也变了）。
    整次失败时上层保留旧基线，下次轮询再试。
    """
    import challenge_intel as CI
    names = list(_ITEMS)
    payload = [{"jsonrpc": "2.0", "id": i, "method": "state_getStorage",
                "params": [_storage_key(n)]}
               for i, n in enumerate(names, 1)]
    try:
        replies = CI._rpc_post(cfg, payload, log)
    except Exception as e:
        if log:
            log("FlowGate 监控：链上读取失败（保留上次基线）：%s" % e)
        return None
    by_id = {r.get("id"): r for r in replies if isinstance(r, dict)}
    out = {}
    for i, n in enumerate(names, 1):
        kind, label, default = _ITEMS[n]
        v = _decode(kind, (by_id.get(i) or {}).get("result"))
        out[n] = default if v is None else v
    return out


def _load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _save_state(st):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_PATH)   # 原子替换，避免半截文件让下次启动读到脏数据
    except Exception:
        pass


def _fmt(v):
    if isinstance(v, bool):
        return "开启" if v else "关闭"
    if isinstance(v, float):
        return ("%.6g" % v)
    if isinstance(v, int):
        return "{:,}".format(v)
    return str(v)


def _diff(old, new):
    """返回真正变化的项 [(name, old, new)]，带浮点容差（U64F64 精度有限）。"""
    out = []
    for n in _ITEMS:
        a, b = old.get(n), new.get(n)
        if isinstance(a, float) or isinstance(b, float):
            try:
                if abs(float(a) - float(b)) < 1e-9:
                    continue
            except Exception:
                pass
        elif a == b:
            continue
        out.append((n, a, b))
    return out


def _impact_text(name, old, new):
    """针对关键变化给出「这意味着什么」，避免只报数字不说后果。"""
    if name == "FlowGateEnabled":
        if new and not old:
            return ("⚠️ **排放分配口径变了**：从「按价格门」改为「价格门 × 资金流排名」。"
                    "同样价格为各子网评分的时代结束，净流入 TAO 多的子网会拿到更多排放，"
                    "靠拉盘维持价格的子网会被降权。所有子网估值逻辑需要重新校准。")
        if old and not new:
            return "排放回到不含流门的口径（历史上没有关闭先例，出现即异常）。"
    if name == "PriceGateEnabled":
        if not new and old:
            return ("价格门被关闭：v508 的 Hill 价格门槛不再生效，价格份额不再受位次压缩，"
                    "排放会更平均地摊到各子网。")
        if new and not old:
            return "价格门重新启用，恢复 v508 的价格门槛。"
    if name == "FlowPriceMaturityLambda":
        try:
            if float(new) > float(old):
                return ("成熟价格折扣加强：池子里「刚买入尚未成熟」的 TAO 占比越高，"
                        "该子网用于排放的 EMA 价格被打折越多。λ=%s 时若全池都是未成熟买入，"
                        "排放价格归零。" % _fmt(new))
            return "成熟价格折扣减弱：新买入对排放价格的影响变小。"
        except Exception:
            pass
    if name == "FlowGateTemperature":
        try:
            if float(new) < float(old):
                return ("流排名温度降低：sigmoid 更陡，靠近参考位次的子网之间排放差距拉大"
                        "（排名靠前的优势更明显）。")
            return "流排名温度升高：门槛过渡更平缓，排名对排放的影响变小。"
        except Exception:
            pass
    return ""


def read_chain_meta(cfg, log=None):
    """读主网当前 runtime 版本与最新区块高度。

    为什么要一并读：只报「FlowGate 开关变了」而不说「现在跑的是哪版 runtime、
    这版什么时候上线的」，收到告警的人无法判断这是**新版本上的新功能刚被激活**
    还是**老版本里的参数微调**，处置方式完全不同。
    返回 {spec_version, block, spec_name}；失败项为 None，不抛异常。
    """
    import challenge_intel as CI
    out = {"spec_version": None, "block": None, "spec_name": None}
    try:
        reps = CI._rpc_post(cfg, [
            {"jsonrpc": "2.0", "id": 1, "method": "state_getRuntimeVersion", "params": []},
            {"jsonrpc": "2.0", "id": 2, "method": "chain_getHeader", "params": []},
        ], log=None)
    except Exception as e:
        if log:
            log("FlowGate 监控：读 runtime 版本失败（不影响开关监控）：%s" % e)
        return out
    by = {r.get("id"): (r.get("result") or {}) for r in reps if isinstance(r, dict)}
    rv = by.get(1) or {}
    out["spec_version"] = rv.get("specVersion")
    out["spec_name"] = rv.get("specName")
    hdr = by.get(2) or {}
    if hdr.get("number"):
        try:
            out["block"] = int(hdr["number"], 16)
        except Exception:
            out["block"] = None
    return out


def _runtime_line(meta):
    """拼一句「当前主网运行版本 + 何时上线」。"""
    sv = meta.get("spec_version")
    blk = meta.get("block")
    if sv is None:
        return "主网版本：读取失败（不影响开关判定）"
    note = _RUNTIME_NOTES.get(int(sv))
    if note:
        when, up_blk, what = note
        return ("主网版本：**runtime v%d**（上线 %s，set_code 区块 %s）\n"
                "　%s" % (int(sv), when, "{:,}".format(up_blk), what))
    # 没有该版本的登记信息时，如实说「未登记上线时间」，绝不编造
    newer = sorted(k for k in _RUNTIME_NOTES if k < int(sv))
    if newer:
        base = max(newer)
        when, up_blk, _w = _RUNTIME_NOTES[base]
        return ("主网版本：**runtime v%d**（未登记该版上线时间；"
                "已知 v%d 于 %s / 区块 %s 上线，之后又经过若干次升级）"
                % (int(sv), base, when, "{:,}".format(up_blk)))
    return "主网版本：**runtime v%d**（未登记上线时间）" % int(sv)


def build_alert(changes, new_state, block=None, meta=None):
    """把变化拼成 TG 消息。返回空串表示不值得推送。

    meta 来自 read_chain_meta：用于在开头交代「当前主网跑哪版、何时上线」，
    让人一眼判断这是新版功能被激活，还是同一版里的参数微调。
    """
    if not changes:
        return ""
    meta = meta or {}
    lines = []
    # 关键开关（流门）变化时用更醒目的标题；其余参数变更用普通标题
    _flow_flip = any(n == "FlowGateEnabled" for n, _o, _b in changes)
    lines.append("🚨 **Bittensor 资金流门（FlowGate）已被激活**" if _flow_flip
                 else "🔔 **Bittensor emission 参数变更**")
    lines.append("")
    lines.append(_runtime_line(meta))
    if meta.get("block"):
        lines.append("当前区块：**%s**" % "{:,}".format(meta["block"]))
    elif block:
        lines.append("当前区块：%s" % block)
    lines.append("")
    for name, old, new in changes:
        label = _ITEMS[name][1]
        lines.append("**%s**（`%s`）" % (label, name))
        lines.append("　%s → **%s**" % (_fmt(old), _fmt(new)))
        imp = _impact_text(name, old, new)
        if imp:
            lines.append("　%s" % imp)
        lines.append("")
    lines.append("—— 当前全套口径 ——")
    for n, (kind, label, _d) in _ITEMS.items():
        lines.append("· %s：%s" % (label, _fmt(new_state.get(n))))
    lines.append("")
    lines.append("数据源：Subtensor 链上存储（state_getStorage 逐项直读）；"
                 "sudo_enable_flow_gate 不上抛事件，故只能轮询存储发现。")
    return "\n".join(lines)



def _understand_text(name, value, state):
    """针对某一项的**当前值**解释含义（不是变更解释）。

    与 _impact_text 的区别：那个说「从 A 变到 B 意味着什么」，这里说
    「现在就是这个值，当下该怎么理解」。手动查询与主动播报只描述现状，
    绝不暗示发生过变化——这是用户明确要求的（不写模拟变更）。
    """
    if name == "FlowGateEnabled":
        if value:
            return ("资金流门已生效：排放 = 价格门 × 资金流排名加权，"
                    "净流入多的子网拿更多排放。")
        return ("资金流门未生效：排放分配里还没有资金流排名这一项，"
                "要等 root 调 sudo_enable_flow_gate 才会打开。")
    if name == "PriceGateEnabled":
        if value:
            return ("价格门生效：排放先按价格份额过 Hill 门，"
                    "参考位次 %s 是这条门的基准点。" % _fmt(state.get("EmissionBarRank")))
        return "价格门关闭：v508 的 Hill 价格门槛不生效，排放不再受位次压缩。"
    if name == "FlowPriceMaturityLambda":
        try:
            lam = float(value)
        except Exception:
            return ""
        if lam <= 0:
            return "λ=0：新买入与老持仓一视同仁，没有成熟价格折扣。"
        return ("λ=%s：池子里「刚买入未成熟」的 TAO 占比越高，该子网用于排放的"
                "EMA 价格被打折越多；λ=1 是最强档，全池都是未成熟买入时排放价格归零。"
                % _fmt(lam))
    if name == "FlowGateTemperature":
        try:
            t = float(value)
        except Exception:
            return ""
        return ("T=%s：资金流排名的 sigmoid 温度，越小过渡越陡、"
                "靠近参考位次的子网之间排放差距越大（只在流门开启后才起作用）。" % _fmt(t))
    if name == "FlowStartBlock":
        if value is None:
            return "链上未写入该项。"
        return "资金流统计从这个区块开始记账，之前的流向不计入排名。"
    if name == "EmissionBarRank":
        if value is None:
            return "链上未写入该项。"
        return "价格门以第 %s 名为基准位次，用来决定各子网的价格份额被压多少。" % _fmt(value)
    return ""


def build_snapshot(state, meta=None, last=None, now=None):
    """拼「当前状态」播报（手动查询 / /flowgate 命令用）。

    只报现状：主网版本、区块、六项开关的值、各自当下含义，以及监控本身的
    运转情况。**不出现任何「从 X 变到 Y」措辞**，避免被误读成刚发生过变更。
    """
    import time as _t
    meta = meta or {}
    last = last or {}
    lines = ["🔍 **Bittensor 排放门 · 当前状态**", ""]
    lines.append(_runtime_line(meta))
    if meta.get("block"):
        lines.append("当前区块：**%s**" % "{:,}".format(meta["block"]))
    elif last.get("block"):
        lines.append("当前区块：读取失败（上次轮询记录 %s）" % "{:,}".format(last["block"]))
    else:
        lines.append("当前区块：读取失败")
    lines.append("查询时间：%s" % _t.strftime("%Y-%m-%d %H:%M:%S",
                                           _t.localtime(now if now else _t.time())))
    lines.append("")
    lines.append("—— 六项开关 ——")
    for n, (kind, label, _d) in _ITEMS.items():
        lines.append("· **%s**：%s" % (label, _fmt(state.get(n))))
    lines.append("")
    lines.append("—— 当下怎么理解 ——")
    for n, (kind, label, _d) in _ITEMS.items():
        u = _understand_text(n, state.get(n), state)
        if u:
            lines.append("· %s" % u)
    lines.append("")
    if last.get("at"):
        try:
            lines.append("监控：每 %d 分钟直读一次链上存储；上次轮询 %s。"
                         % (max(60, int(POLL_SEC)) // 60,
                            _t.strftime("%m-%d %H:%M:%S", _t.localtime(int(last["at"])))))
        except Exception:
            lines.append("监控：每 %d 分钟直读一次链上存储。" % (max(60, int(POLL_SEC)) // 60))
    else:
        lines.append("监控：每 %d 分钟直读一次链上存储（尚无轮询记录）。"
                     % (max(60, int(POLL_SEC)) // 60))
    lines.append("数据源：Subtensor 链上存储 state_getStorage 直读；"
                 "sudo_enable_flow_gate 不上抛事件，故只能轮询存储发现。")
    return "\n".join(lines)


def check_once(cfg, notify=None, log=None, bootstrap_only=False):
    """轮询一次。返回 {ok, changed, alerted, state, meta}。

    bootstrap_only=True 时只写基线、不推送（用于首次建立基线）。
    """
    new = read_state(cfg, log=log)
    if new is None:
        return {"ok": False, "changed": 0, "alerted": False, "state": None, "meta": {}}
    st = _load_state()
    old = st.get("params") or {}
    first = not old
    changes = [] if (first or bootstrap_only) else _diff(old, new)
    # 版本/区块只在真要推送时才读：平时省一次请求（单 key 额度很紧）
    meta = read_chain_meta(cfg, log=log) if changes else {}
    block = meta.get("block")
    alerted = False
    if changes and notify:
        msg = build_alert(changes, new, block, meta=meta)
        if msg:
            try:
                notify(msg)
                alerted = True
            except Exception as e:
                if log:
                    log("FlowGate 告警推送失败（已记录本次基线，避免反复重推刷群）：%s" % e)
                # 推送失败仍然落基线：宁可少推一条，也不要因为反复重推把群刷爆
    _save_state({"params": new, "at": int(time.time()),
                 "block": block or st.get("block"),
                 "spec_version": meta.get("spec_version") or st.get("spec_version")})
    if log:
        if first:
            log("FlowGate 监控：已建立基线（FlowGate=%s / PriceGate=%s / λ=%s）"
                % (_fmt(new.get("FlowGateEnabled")), _fmt(new.get("PriceGateEnabled")),
                   _fmt(new.get("FlowPriceMaturityLambda"))))
        elif changes:
            log("🚨 FlowGate 监控：检测到 %d 项变更，已推 TG：%s"
                % (len(changes), "；".join("%s %s→%s" % (n, _fmt(a), _fmt(b))
                                          for n, a, b in changes)))
    return {"ok": True, "changed": len(changes), "alerted": alerted,
            "state": new, "meta": meta}


def start_thread(cfg, notify=None, log=print, poll_sec=POLL_SEC):
    """启动后台轮询线程（监听启动时调用一次）。返回线程对象。"""
    def _loop():
        time.sleep(8)   # 让监听先起来，别抢启动时的网络与配额
        while True:
            try:
                check_once(cfg, notify=notify, log=log)
            except Exception as e:
                log("FlowGate 监控异常（继续下一轮）：%s" % e)
            time.sleep(max(60, int(poll_sec)))

    t = threading.Thread(target=_loop, daemon=True, name="flowgate-watch")
    t.start()
    log("FlowGate 监控已启动（每 %d 分钟读一次链上开关）" % (max(60, int(poll_sec)) // 60))
    return t


def snapshot(cfg, log=None):
    """读一次链上 + 本地基线，返回当前状态文本。读取失败返回 (None, 原因)。

    与 check_once 的区别：**只读不写**，不更新基线文件，也不会触发推送。
    手动查询/命令播报走这里，避免一次手动查询把基线时间戳改掉。
    """
    new = read_state(cfg, log=log)
    if new is None:
        return None, "链上读取失败（保留原基线，请稍后重试）"
    meta = read_chain_meta(cfg, log=log)
    last = _load_state()
    return build_snapshot(new, meta=meta, last=last), ""


# ---------------- CLI ----------------
def _cli():
    import pipeline as P
    cfg = P.load_config()
    cmd = (os.environ.get("FG_CMD") or "").strip().lower()
    if cmd in ("show", "snapshot", "now", "status"):
        txt, err = snapshot(cfg, log=print)
        if not txt:
            print(err or "读取失败")
            return 1
        print(txt)
        return 0
    r = check_once(cfg, notify=None, log=print)
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
