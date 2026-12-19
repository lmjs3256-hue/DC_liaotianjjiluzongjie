# -*- coding: utf-8 -*-
"""指定子网锁仓明细查询 v1.30.77（TG /锁仓 子网编号，pipeline mode lock_report）。

与 /挑战 的区别（用户 12-19 要求）
----------------------------------
  /挑战 <SN>  只展示「挑战进度」：过滤掉 owner 自锁、过滤掉锁仓总量未达门槛的，
              目标是回答「这个子网会不会被抢走」。
  /锁仓 <SN>  展示**该子网 conviction 表里的每一行锁仓**，不做任何过滤：
              owner 自锁也列、锁仓远小于门槛也列，并标注锁仓「发起时间」。
              目标是回答「谁在往这个子网锁 α、锁了多少、什么时候锁的」。

为什么需要它
------------
  12-19 SN43 案例：第三方锁了 50.8 万 α（远超门槛），但 conviction 只有 5,001 α
  （占门槛 1.81%），被 /挑战 的第二道过滤器挡掉，用户完全看不到。
  这类「锁仓量够但治理权重低」的观察仓需要一个独立出口。

数据口径
--------
  * 锁仓行：/v1/subnets/conviction 中 netuid 匹配的全部行（cost：1 个端点）。
  * 门槛：/v1/subnets/pools 的 max(0, alpha_out − subnet_protocol_alpha) × 18%。
  * owner 判定：/v1/subnets/metrics 的 owner / owner_hotkey；缺失时回退
    conviction 行的 is_owner_* 标志。
  * 发起时间：永续锁由 conviction/amount_locked 的成熟度反解
    t = −τ·ln(1 − conv/mass)（τ = MaturityRate×12/86400 ≈ 43.28 天），
    再用快照区块时间倒减得绝对时刻。**这是反推值，非链上事件时间**，
    误差约小时级（受 τ 取值与快照时间影响），文案必须标明「约」并说明口径。
    衰减锁 conviction 非单调成熟，不做反推，如实写「无法反推（衰减锁）」。
  * 429 / 取数失败：返回明确失败，绝不臆造「无锁仓」。

文案全部 f-string 拼接，规避 %-格式化下百分号未转义抛 ValueError 的坑（规则 v1.77）。
"""

import datetime
import json
import math
import os

import challenge_intel as C
import gamma_intel as G
import pipeline as P

_TZ8 = datetime.timezone(datetime.timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
SUBNETS_JSON = os.path.join(HERE, "subnets.json")

_TAU_DAYS = C._TAU_DAYS          # ≈43.28 天
_GATE = C._GATE                  # 0.18
_BLOCK_SECONDS = C._BLOCK_SECONDS
_MAX_ROWS = 40                   # 单子网最多列多少行锁仓（防报告过长被 TG 截断）


def _name(sn):
    """本地 subnets.json 取名称，缺失返回空串（不编造）。"""
    try:
        with open(SUBNETS_JSON, encoding="utf-8") as f:
            d = json.load(f)
        s = (d.get("subnets") or {}).get(str(sn)) or {}
        return s.get("name") or ""
    except Exception:
        return ""


def _mask(a):
    a = (a or "").strip()
    return f"{a[:6]}…{a[-6:]}" if len(a) > 14 else (a or "未获取")


def _link(a):
    a = (a or "").strip()
    return f"[{_mask(a)}](https://taostats.io/account/{a})" if a else "未获取"


def _fmt_time(dt):
    """统一按北京时间显示（datetime 已 astimezone 到 _TZ8）。"""
    return dt.strftime("%Y-%m-%d %H:%M") if dt else "未知"


def _fmt_init(dt):
    """发起时间展示：已知给北京时间，未知如实写未知。"""
    return (dt.strftime("%Y-%m-%d %H:%M（北京）") if dt else "未知")


def _init_time(mass, conv, snap_dt, perpetual):
    """反推锁仓发起时间，返回 (dt_or_None, 说明文案)。

    永续锁：conviction = mass × (1 − e^(−t/τ))；衰减锁不做反推。
    成熟度极低（<0.1%）时对数不稳，只给「不到 X 小时」的粗估。
    """
    if not perpetual:
        return None, "无法反推（衰减锁 conviction 会先升后降）"
    if not mass or mass <= 0 or conv <= 0:
        return None, "无锁仓量，无法反推"
    ratio = conv / mass
    if ratio >= 0.9999:
        return None, "成熟度接近 100%，仅知已锁很久（> 1 年），无法精确到日"
    t_days = -_TAU_DAYS * math.log(1.0 - ratio)
    hours = t_days * 24
    est = snap_dt - datetime.timedelta(days=t_days) if snap_dt else None
    if hours < 1:
        return est, f"锁入不足 1 小时（成熟度 {ratio * 100:.2f}%）"
    if hours < 72:
        return est, f"锁入约 {hours:.1f} 小时（成熟度 {ratio * 100:.2f}%）"
    return est, f"锁入约 {t_days:.1f} 天（成熟度 {ratio * 100:.2f}%）"


def collect(cfg, sn, log=None):
    """取该子网全部锁仓行 + 门槛，返回 dict；取数失败抛 RuntimeError（不臆测）。"""
    log = log or (lambda s: None)
    P._CFG = cfg

    locks = C._rows(cfg, "/v1/subnets/conviction",
                    {"order_by": "conviction", "order_dir": "desc"}, log, required=True)
    pools = C._rows(cfg, "/v1/subnets/pools", {}, log, required=True)
    metrics = C._rows(cfg, "/v1/subnets/metrics", {}, log) or []

    if locks is None:
        raise RuntimeError("conviction 取数失败")
    pool = next((r for r in pools if int(r.get("netuid") or -1) == sn), None)
    if not pool:
        raise RuntimeError(f"pools 中没有 SN{sn} 的数据，无法计算门槛")
    met = next((r for r in metrics if int(r.get("netuid") or -1) == sn), None) or {}

    rows = [r for r in locks if int(r.get("netuid") or -1) == sn]

    alpha_out = C._alpha(pool.get("alpha_out"))
    protocol = C._alpha(pool.get("subnet_protocol_alpha"))
    eligible = max(0.0, alpha_out - protocol)
    threshold = eligible * _GATE
    price = float(pool.get("price") or 0)

    owner_hk = (met.get("owner_hotkey") or "").strip()
    owner_ck = (met.get("owner") or "").strip()
    if not owner_hk:
        for r in rows:
            if r.get("is_owner_hotkey") and (r.get("hotkey") or "").strip():
                owner_hk = r["hotkey"].strip()
                break
    if not owner_ck:
        for r in rows:
            if r.get("is_owner_coldkey") and (r.get("coldkey") or "").strip():
                owner_ck = r["coldkey"].strip()
                break

    # 快照区块时间：pools 行的 timestamp 即该区块时间
    snap_dt = None
    ts = pool.get("timestamp")
    if ts:
        try:
            snap_dt = datetime.datetime.fromisoformat(
                str(ts).replace("Z", "+00:00")).astimezone(_TZ8)
        except Exception:
            snap_dt = None

    out_rows = []
    for r in rows:
        mass = C._alpha(r.get("amount_locked"))
        conv = C._alpha(r.get("conviction"))
        tao = C._alpha(r.get("amount_tao"))
        ck = (r.get("coldkey") or "").strip()
        hk = (r.get("hotkey") or "").strip()
        perp = bool(r.get("perpetual"))
        owner_side = bool(
            r.get("is_owner_hotkey") or r.get("is_owner_coldkey")
            or (owner_ck and ck == owner_ck) or (owner_hk and hk == owner_hk)
        )
        est_dt, hint = _init_time(mass, conv, snap_dt, perp)
        out_rows.append({
            "coldkey": ck, "hotkey": hk, "mass": mass, "conv": conv, "tao": tao,
            "perpetual": perp, "owner_side": owner_side,
            "init_at": est_dt, "init_hint": hint,
            "mass_ratio": (mass / threshold) if threshold else 0.0,
            "conv_ratio": (conv / threshold) if threshold else 0.0,
        })
    out_rows.sort(key=lambda x: -x["mass"])

    third = [r for r in out_rows if not r["owner_side"]]
    owner_rows = [r for r in out_rows if r["owner_side"]]
    return {
        "netuid": sn,
        "name": _name(sn),
        "alpha_out": alpha_out,
        "protocol": protocol,
        "eligible": eligible,
        "threshold": threshold,
        "price": price,
        "owner_hotkey": owner_hk,
        "owner_coldkey": owner_ck,
        "registration": (met.get("registration_timestamp") or "")[:10],
        "block": pool.get("block_number"),
        "snap_at": snap_dt,
        "rows": out_rows,
        "third": third,
        "owner_rows": owner_rows,
        "third_mass": sum(r["mass"] for r in third),
        "third_conv": sum(r["conv"] for r in third),
        "owner_mass": sum(r["mass"] for r in owner_rows),
        "owner_conv": sum(r["conv"] for r in owner_rows),
    }


def format_report(d):
    """渲染纯模板文案（不调模型、不编造）。"""
    sn = d["netuid"]
    nm = f" {d['name']}" if d["name"] else ""
    thr = d["threshold"]
    third, owner_rows = d["third"], d["owner_rows"]
    lines = []
    lines.append(f"🔒 SN{sn}{nm} 锁仓明细 · {_fmt_time(d['snap_at'])}（区块 {d['block']}）")
    lines.append("")
    lines.append(f"锁定行数：{len(d['rows'])} 行（第三方 {len(third)} 行 / owner 侧 {len(owner_rows)} 行）")

    if not d["rows"]:
        lines.append("")
        lines.append("该子网 conviction 表内**没有任何锁仓行**（含 owner 自锁也没有）。")
        lines.append(f"易主门槛：{thr:,.0f} α（eligible {d['eligible']:,.0f} α × 18%）")
        lines.append("")
        lines.append("⚠️ 无锁仓即无挑战；owner 也没自锁，属完全裸奔状态，任何人都可低成本发起。")
        lines.append(f"核实：https://taostats.io/subnets/{sn}")
        return "\n".join(lines)

    lines.append(f"易主门槛：{thr:,.0f} α（eligible {d['eligible']:,.0f} α × 18%）")
    if d["owner_coldkey"]:
        lines.append(f"当前 owner：{_link(d['owner_coldkey'])}")
    else:
        lines.append("当前 owner：未获取（metrics/owners 取数失败，仅能从锁仓行反推 hotkey）")
    if d["owner_hotkey"]:
        lines.append(f"owner hotkey：{_link(d['owner_hotkey'])}")
    if d["registration"]:
        lines.append(f"登记时间：{d['registration']}")
    lines.append("")

    if third:
        lines.append(f"【第三方锁仓 {len(third)} 行｜合计 {d['third_mass']:,.0f} α / conviction {d['third_conv']:,.0f} α】")
        for i, r in enumerate(third[:_MAX_ROWS], 1):
            lines.append(f"{i}. {_link(r['coldkey'])}")
            lines.append(f"   锁仓 {r['mass']:,.0f} α（约 {r['tao']:,.1f} TAO）｜ conviction {r['conv']:,.0f} α")
            lines.append(f"   锁仓占门槛 {r['mass_ratio'] * 100:.1f}% ｜ conviction 占门槛 {r['conv_ratio'] * 100:.2f}% ｜ {'永续锁' if r['perpetual'] else '衰减锁'}")
            lines.append(f"   发起时间：{_fmt_init(r['init_at'])}（{r['init_hint']}）")
            if r["hotkey"]:
                lines.append(f"   锁入 hotkey：{_link(r['hotkey'])}")
        if len(third) > _MAX_ROWS:
            lines.append(f"（其余 {len(third) - _MAX_ROWS} 行省略）")
        lines.append("")
        ok = d["third_mass"] >= thr
        lines.append(f"小结：第三方锁仓总量{'已达' if ok else '未达'}门槛（{d['third_mass']:,.0f} / {thr:,.0f} α），"
                     f"但 conviction 仅占门槛 {d['third_conv'] / thr * 100:.2f}%。" if thr else "小结：门槛数据缺失。")
        if ok and d["third_conv"] < thr:
            lines.append("→ 锁仓量够、治理权重不够：conviction 需时间成熟才能过线，这类子网 /挑战 榜不会显示。")
        elif not ok:
            need = thr - d["third_mass"]
            lines.append(f"→ 锁仓量本身就不够门槛，还需追加约 {need:,.0f} α 锁仓才有可能成立。")
        lines.append("")
    else:
        lines.append("【第三方锁仓：无】")
        lines.append("该子网目前没有任何非 owner 的锁仓，不存在治理权挑战方。")
        lines.append("")

    if owner_rows:
        lines.append(f"【owner 侧自锁 {len(owner_rows)} 行｜合计 {d['owner_mass']:,.0f} α】")
        for i, r in enumerate(owner_rows[:_MAX_ROWS], 1):
            if d["owner_coldkey"] and r["coldkey"] == d["owner_coldkey"]:
                tag = "owner 冷钱包"
            elif r["coldkey"] == d["owner_hotkey"]:
                tag = "owner hotkey 自身"
            else:
                tag = "绑在 owner hotkey"
            lines.append(f"{i}. {_link(r['coldkey'])} ｜ 锁仓 {r['mass']:,.0f} α ｜ conviction {r['conv']:,.0f} α ｜ {tag}")
            lines.append(f"   发起时间：{_fmt_init(r['init_at'])}（{r['init_hint']}）")
        lines.append("（owner 自锁不计入挑战，作用是抬高他人接管的成本）")
        lines.append("")

    lines.append("【说明】")
    lines.append("发起时间为按 conviction 成熟度反推的估算值，非链上事件时间，误差约小时级。")
    lines.append("永续锁 conviction = 锁仓量 × (1−e^(−t/43.28天))，据此解出锁入时长后倒减快照时间。")
    lines.append("⚠️ 仅陈述链上锁仓结构，不构成投资建议。")
    lines.append(f"核实：https://taostats.io/subnets/{sn}")
    return "\n".join(lines)


def run_lock_report(cfg, sn, push=True, log=None):
    """主入口。sn 必填。取数失败返回 ok=False，绝不当成「无锁仓」。"""
    log = log or (lambda s: None)
    P._CFG = cfg
    try:
        d = collect(cfg, sn, log)
        digest = format_report(d)
        title = f"🔒 SN{sn} 锁仓明细"
        log(f"锁仓明细查询完成：SN{sn} 共 {len(d['rows'])} 行（第三方 {len(d['third'])} 行）")
        if push:
            try:
                P.push_telegram(cfg, title, digest)
            except Exception as e:
                log(f"锁仓明细 TG 推送失败：{e}")
        return {"ok": True, "title": title, "digest": digest, "data": d, "kind": "lock_report"}
    except Exception as e:
        log(f"锁仓明细查询失败：{e}")
        return {
            "ok": False, "error": str(e), "kind": "lock_report",
            "title": f"⚠️ SN{sn} 锁仓明细查询失败",
            "digest": (f"SN{sn} 锁仓明细查询失败：{e}\n"
                       "数据源 taostats 可能正在限流（HTTP 429）、key 额度不足或网络异常，请稍后重试。\n"
                       "⚠️ 查询失败 ≠ 没有锁仓，本次结果不可用，勿按「0 行锁仓」解读。"),
        }
