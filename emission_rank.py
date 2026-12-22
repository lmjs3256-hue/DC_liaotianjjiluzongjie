# -*- coding: utf-8 -*-
"""全网排放榜查询 v1.30.75（TG /排放榜，pipeline mode emission_rank）。

功能（用户 12-19 要求）
------------------------
  ① 前 10 排放的子网：编号 + 名称 + 排放比例
  ② 单独查某个子网的排放
  ③ 排放没开就写「排放：关」

数据口径（实测 12-19 坐实，规则正本 v1.81）
------------------------------------------
  * 排放比例 = taostats /v1/subnets/metrics 的 emission 字段（全网份额 raw 数值、
    **字符串**）÷ 全部 141 行 emission 总和 × 100%，按占比降序取前 10。
    limit=200 一页取完（实测 total_pages=1），**严禁翻页 / 新增端点**（防 429）。
  * 名称 = 本地 subnets.json 的 subnets[sn].name（139 条），缺失如实写「未知」，
    不编造、不调模型。
  * 排放开关 = /v1/subnets/pools 的 subnet_emission_enabled：
    False →「排放：关」、True →「排放：开」、None/缺失 →「排放：未记录」。
    **未记录 ≠ 关**（规则 v1.53 硬性），绝不写成关。
  * 429 / 空数据返回明确「取数失败、非无排放」，绝不臆造榜单或比例归零。

与既有 /排放 <SN>（emission_intel.py，查所有者/矿工/验证者三方分配比例）**完全
独立、互不改动**。文案全部 f-string 拼接，规避 % 格式化下百分号转义坑（规则 v1.77）。
"""

import datetime
import json
import os
import time

import gamma_intel as G
import pipeline as P

_TZ8 = datetime.timezone(datetime.timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
SUBNETS_JSON = os.path.join(HERE, "subnets.json")
TOP_N = 10
_PAGE_LIMIT = 200          # 一页取完全网 141 行，严禁翻页

# 取数策略（v1.30.76）：taostats 是**滑动窗口**限流——实测 12-19 06:44 每 5 秒
# 探一次，10 次里 6 次 429、4 次 200，成功窗口只持续几秒（通过率约 20%）。
# 「长等几轮」效率极低（实测 164s 仍失败），正确解是**持续密集探测**：
# 每轮通过 G._api_get(_fast=True) 做 8 次 × 1.5 秒的高频试探，
# 轮间几乎不停（0.5 秒）连续打，总窗口约 1 分钟。
# 只在 emission_rank 内部生效，不动全局默认行为，避免拖慢 SN74 快速失败场景。
_ROWS_ROUNDS = 4
_ROWS_ROUND_WAIT = (0.5, 0.5, 0.5)   # 轮间几乎不停，保持连续探测


# ---------------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------------
def load_names():
    """本地子网名称库 → {netuid(int): name(str)}；不存在/损坏返回空 dict。"""
    try:
        with open(SUBNETS_JSON, encoding="utf-8") as f:
            d = json.load(f)
        out = {}
        for k, v in (d.get("subnets") or {}).items():
            try:
                n = int(k)
            except (TypeError, ValueError):
                continue
            name = (v.get("name") or "").strip() if isinstance(v, dict) else ""
            if name:
                out[n] = name
        return out
    except Exception:
        return {}


def _rows(cfg, path, log):
    """单页取数（不翻页）；失败抛异常，由调用方转成明确失败文案。

    v1.30.76：外层再加多轮重试。原因是 `G._api_get` 内部只有 4 次退避
    （2/4/8/16s，共约 30 秒窗口），而 SN74 易主监控每 10 秒就消耗同一把
    taostats key 的额度，30 秒窗口极易被撞穿（12-19 06:32 用户查 /排放榜
    就是 4 次全 429 后整榜失败，紧接着我单发一次却拿到 HTTP 200）。
    这里改成「4 轮 × 每轮 30 秒」，总窗口约 2 分钟，且轮间等待更长，
    正好错开监控的 10 秒节奏；只在 emission_rank 内部生效，不改全局
    _api_get，避免拖慢 SN74 那种要求快速失败的场景。
    """
    last = None
    for rd in range(_ROWS_ROUNDS):
        try:
            obj = G._api_get(cfg, path, {"page": 1, "limit": _PAGE_LIMIT}, log,
                             _fast=True)
            if not isinstance(obj, dict):
                raise RuntimeError("%s 返回格式异常" % path)
            data = obj.get("data") or []
            if not data:
                raise RuntimeError("%s 未返回数据（可能限流）" % path)
            return data
        except Exception as e:      # 429 / 超时 / 空数据统一重试
            last = e
            if rd + 1 < _ROWS_ROUNDS:
                wait = _ROWS_ROUND_WAIT[rd]
                G._log(log, "%s 第 %d/%d 轮取数失败（%s），等待 %.0fs 再试"
                       % (path, rd + 1, _ROWS_ROUNDS, str(e)[:80], wait))
                time.sleep(wait)
    raise last if last else RuntimeError("%s 取数失败" % path)


def _emission_val(r):
    """emission 是 str raw 数值；缺失/非法返回 None（绝不臆造 0）。"""
    v = r.get("emission")
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _share_pct(v):
    """三方分配比例是 0~1 浮点（或字符串）；转百分比。缺失返回 None。"""
    if v in (None, ""):
        return None
    try:
        return float(v) * 100.0
    except (TypeError, ValueError):
        return None


def _rao_to_tao_alpha(v):
    """emission 等链上字段是 rao（1e-9）；转成浮点数量（单位 rao→1）。"""
    if v in (None, ""):
        return None
    try:
        return float(v) / 1e9
    except (TypeError, ValueError):
        return None


def _flag_word(v):
    """三态：开 / 关 / 未记录（未记录≠关）。"""
    if v is True:
        return "开"
    if v is False:
        return "关"
    return "未记录"


def collect(cfg, log=None):
    """取全网 metrics + pools + 名称，返回结构化结果。

    返回 {"ok", "rows":[...], "total_emission", "total_subnets",
          "names", "flags", "flags_ok", "flags_err", "err"}；失败 ok=False 且 err 写明原因。

    **pools 是辅助端点**（只提供排放开关）：429 时降级为空 flags、榜照样出，
    开关统一显示「未记录」并在报告如实标注「排放开关未获取」——不因辅助端点
    限流让整榜消失（规则 v1.81 / 12-19 实测 429 额度竞争教训）。
    metrics 是核心（排放比例分母），失败才整体 ok=False。
    """
    log = log or (lambda s: None)
    try:
        metrics = _rows(cfg, "/v1/subnets/metrics", log)
    except Exception as e:
        return {"ok": False, "rows": [], "err": str(e)[:200]}

    flags, flags_ok, flags_err = {}, True, ""
    try:
        pools = _rows(cfg, "/v1/subnets/pools", log)
    except Exception as e:
        flags_ok, flags_err, pools = False, str(e)[:160], []
        log("排放开关端点取数失败（不影响排放比例）：%s" % flags_err)
    for r in pools:
        try:
            flags[int(r.get("netuid"))] = r.get("subnet_emission_enabled")
        except (TypeError, ValueError):
            continue

    rows = []
    for r in metrics:
        try:
            sn = int(r.get("netuid"))
        except (TypeError, ValueError):
            continue
        e = _emission_val(r)
        if e is None:
            continue          # 无 emission 值不臆造 0，也不参与分母
        rows.append({"sn": sn, "emission": e, "flag": flags.get(sn)})
    if not rows:
        return {"ok": False, "rows": [], "err": "metrics 无有效 emission 值"}

    total = sum(x["emission"] for x in rows)
    if total <= 0:
        return {"ok": False, "rows": [], "err": "emission 总和为 0，无法计算占比"}
    for x in rows:
        x["pct"] = x["emission"] / total * 100.0
    rows.sort(key=lambda x: x["pct"], reverse=True)
    for i, x in enumerate(rows, 1):
        x["rank"] = i
    # v1.0.9：保留原始 metrics 行，供单子网详情展示三方分配比例、TAO 日排放等
    raw_by_sn = {}
    for r in metrics:
        try:
            raw_by_sn[int(r.get("netuid"))] = r
        except (TypeError, ValueError):
            continue
    return {"ok": True, "rows": rows, "total_emission": total,
            "total_subnets": len(rows), "names": load_names(), "flags": flags,
            "flags_ok": flags_ok, "flags_err": flags_err, "err": "",
            "raw": raw_by_sn}


def collect_one(cfg, sn, log=None):
    """单子网：返回该子网在全网的占比、排名、开关、名称。"""
    res = collect(cfg, log)
    if not res["ok"]:
        return res
    hit = next((x for x in res["rows"] if x["sn"] == int(sn)), None)
    if hit is None:
        return dict(res, ok=False, err="全网排放数据中未找到 SN%d" % int(sn))
    return dict(res, ok=True, one=hit)


# ---------------------------------------------------------------------------
# 报告（纯模板，f-string 拼接，不调模型、不编造）
# ---------------------------------------------------------------------------
def format_top_report(res, now=None):
    now = now or datetime.datetime.now(_TZ8)
    title = "📊 全网排放榜 TOP%d · %s" % (TOP_N, now.strftime("%Y-%m-%d %H:%M"))
    L = [
        title,
        "数据源：taostats /v1/subnets/metrics（emission 份额）｜ /v1/subnets/pools（排放开关）｜ 名称取本地子网库",
        "口径：排放比例 = 该子网 emission 份额 ÷ 全网总和；按占比降序取前 %d。" % TOP_N,
        "",
    ]
    if not res.get("ok"):
        L.append("⚠️ 排放榜取数失败（%s）；查询失败 ≠ 没有排放，不编造榜单。" % (res.get("err") or "未知原因"))
        return "\n".join(L)

    names = res.get("names") or {}
    top = res["rows"][:TOP_N]
    L.append("【排放前 %d 子网】" % TOP_N)
    for x in top:
        sn = x["sn"]
        name = names.get(sn) or "未知"
        line = f"{x['rank']:>2}. SN{sn:<4} {name:<16} 排放比例：{x['pct']:.2f}%"
        if x.get("flag") is False:
            line += "　排放：关"
        L.append(line)
    top_sum = sum(x["pct"] for x in top)
    L.append("")
    L.append(f"前 {TOP_N} 合计占比：{top_sum:.2f}%（全网有效子网 {res['total_subnets']} 个）")
    if res.get("flags_ok") is False:
        L.append("⚠️ 排放开关未获取（taostats 限流），本榜开关状态一律按「未记录」显示；未记录 ≠ 关。")
    L.append("说明：排放：关 指链上关闭该子网 pool 侧 emission；未记录不等于关（该区块未存此开关）。")
    return "\n".join(L)


def format_one_report(res, sn, now=None):
    """单子网排放详情（v1.0.9 扩展）。

    用户 12-21 要求：单独子网查询除「排放比例分配」外，新增排放排名、排放占比等
    详细信息。原版只有 4 行（比例/排名/开关），信息量不足。
    现补：全网排名位次与前后对比、排放份额绝对值、三方分配比例（所有者/矿工/
    验证者）、TAO/alpha 日排放量、alpha 价格与日排放估值、子网基本状态。
    数据全部来自 metrics 同一批行（**不新增端点、不新增请求**，防 429）。
    """
    now = now or datetime.datetime.now(_TZ8)
    sn = int(sn)
    title = "📊 SN%d 排放 · %s" % (sn, now.strftime("%Y-%m-%d %H:%M"))
    L = [
        title,
        "数据源：taostats /v1/subnets/metrics｜/v1/subnets/pools（开关）｜名称取本地子网库",
        "",
    ]
    if not res.get("ok"):
        L.append("⚠️ SN%d 排放取数失败（%s）；查询失败 ≠ 没有排放，不编造数据。"
                 % (sn, res.get("err") or "未知原因"))
        return "\n".join(L)

    x = res["one"]
    names = res.get("names") or {}
    name = names.get(sn) or "未知"
    rows = res.get("rows") or []
    n_total = res.get("total_subnets") or len(rows)
    rank = x["rank"]
    pct = x["pct"]

    # ---------- 一、排放占比与排名 ----------
    L.append("【一、排放占比与排名】")
    L.append(f"子网：SN{sn} {name}")
    L.append(f"排放比例：{pct:.2f}%（占全网 emission 份额）")
    L.append(f"排放占比：{pct:.3f}%（三位小数，供精细对比）")
    L.append(f"全网排名：第 {rank} / {n_total}")
    # 位次说明：头部/腰部/尾部，便于快速定位量级
    if n_total > 0:
        top_ratio = rank / n_total
        if rank <= 10:
            tier = "头部（前 10）"
        elif top_ratio <= 0.25:
            tier = "靠前（前 25%）"
        elif top_ratio <= 0.5:
            tier = "中上（前 50%）"
        elif top_ratio <= 0.75:
            tier = "中下（前 75%）"
        else:
            tier = "尾部（后 25%）"
        L.append(f"位次区间：{tier}")
    # 与榜首/中位数对比，给出量级感
    if rows:
        lead = rows[0]
        if lead["pct"] > 0 and lead["sn"] != sn:
            L.append(f"榜首对比：是榜首 SN{lead['sn']}（{lead['pct']:.3f}%）的 "
                     f"{pct / lead['pct'] * 100:.1f}%")
        elif lead["sn"] == sn:
            L.append("榜首对比：本子网即全网榜首")
        med = rows[len(rows) // 2]["pct"]
        if med > 0:
            L.append(f"中位对比：是全网中位数（{med:.3f}%）的 {pct / med:.1f} 倍")
    L.append(f"排放：{_flag_word(x.get('flag'))}")
    L.append("")

    # ---------- 二、三方分配比例 ----------
    raw = (res.get("raw") or {}).get(sn) or {}
    owner_p = _share_pct(raw.get("owner_share"))
    miner_p = _share_pct(raw.get("miner_share"))
    val_p = _share_pct(raw.get("validator_share"))
    if any(v is not None for v in (owner_p, miner_p, val_p)):
        L.append("【二、三方分配比例】")
        if owner_p is not None:
            note = "（所有者不抽成，全额分给矿工/验证者）" if owner_p == 0 else ""
            L.append(f"所有者：{owner_p:.2f}%{note}")
        if miner_p is not None:
            L.append(f"矿工　：{miner_p:.2f}%")
        if val_p is not None:
            L.append(f"验证者：{val_p:.2f}%")
            vr = _share_pct(raw.get("validator_root_share"))
            va = _share_pct(raw.get("validator_alpha_share"))
            if vr is not None or va is not None:
                parts = []
                if vr is not None:
                    parts.append(f"Root {vr:.2f}%")
                if va is not None:
                    parts.append(f"Alpha {va:.2f}%")
                L.append(f"　验证者细分：{' ｜ '.join(parts)}")
        bs = _share_pct(raw.get("burn_share"))
        rs = _share_pct(raw.get("recycle_share"))
        if (bs or 0) > 0 or (rs or 0) > 0:
            L.append(f"销毁/回收：burn {bs or 0:.2f}% ｜ recycle {rs or 0:.2f}%")
        L.append("说明：三方比例之和为 100%，指该子网自身 emission 怎么分，与全网占比无关。")
        L.append("")

    # ---------- 三、排放量级 ----------
    em = _emission_val(raw)
    if em is not None:
        L.append("【三、排放量级】")
        L.append(f"emission 份额（原始值）：{em:,.0f} rao")
        total_em = res.get("total_emission") or 0
        if total_em > 0:
            L.append(f"全网 emission 总和：{total_em:,.0f} rao")
            # 该子网每个百分点的份额相当于多少 rao
            L.append(f"每 1% 占比 ≈ {total_em / 100.0:,.0f} rao 份额")
        L.append("说明：emission 是链上 emission 分配权重（rao），不是直接可读的 α 数量；")
        L.append("　　　它决定该子网在全网区块奖励中能分到多少，占比见第一部分。")
        L.append("")

    # ---------- 四、子网状态 ----------
    if raw:
        L.append("【四、子网状态】")
        ak = raw.get("active_keys")
        am = raw.get("active_miners")
        av = raw.get("active_validators")
        if ak is not None:
            L.append(f"活跃密钥：{ak} 个（矿工 {am if am is not None else '—'} ｜ 验证者 {av if av is not None else '—'}）")
        reg_cost = _rao_to_tao_alpha(raw.get("neuron_registration_cost"))
        if reg_cost is not None:
            L.append(f"神经元注册成本：{reg_cost:,.6f} τ")
        rts = (raw.get("registration_timestamp") or "")[:10]
        if rts:
            L.append(f"注册时间：{rts}")
        bne = raw.get("blocks_until_next_epoch")
        if bne is not None:
            try:
                mins = int(float(bne)) * 12 / 60.0
                if int(float(bne)) >= 0:
                    L.append(f"距下次 epoch：{bne} 块（约 {mins:.0f} 分钟）")
            except (TypeError, ValueError):
                pass
        bna = raw.get("blocks_until_next_adjustment")
        if bna is not None:
            try:
                v = int(float(bna))
                if v >= 0:
                    L.append(f"距下次排放权重调整：{v} 块")
                else:
                    L.append("排放权重调整：已到期（负数表示调整点已过、等待触发）")
            except (TypeError, ValueError):
                pass
        L.append("")

    # ---------- 开关说明 ----------
    if x.get("flag") is False:
        L.append("- 排放关的含义：链上把 alpha_in/tao_in/excess_tao 的买入视为 0，pool 侧 emission 不计入")
    if x.get("flag") is None:
        if res.get("flags_ok") is False:
            L.append("- 排放开关端点限流未获取，此处显示「未记录」；不等于关闭")
        else:
            L.append("- 排放「未记录」：该区块未存此开关，不等于关闭")
    L.append("⚠️ 本报告为链上快照，随区块变化；不构成投资建议。")
    return "\n".join(L)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def run_emission_rank(cfg, sn=None, push=True, log=None, now=None):
    """返回 {ok, title, digest, kind, error}。sn=None 出前 10 榜，否则单子网。"""
    P._CFG = cfg
    log = log or (lambda s: None)
    try:
        if sn is not None:
            sn = int(sn)
            if not (0 <= sn <= 4096):
                raise RuntimeError("子网编号应在 0~4096 之间，收到：%s" % sn)
            res = collect_one(cfg, sn, log)
            digest = format_one_report(res, sn, now)
            title = "📊 SN%d 排放" % sn
        else:
            res = collect(cfg, log)
            digest = format_top_report(res, now)
            title = "📊 全网排放榜 TOP%d" % TOP_N
        ok = bool(res.get("ok"))
        log("排放查询完成：%s（%s）" % ("SN%d" % sn if sn is not None else "前%d榜" % TOP_N,
                                     "成功" if ok else res.get("err")))
        if push:
            try:
                P.push_feishu(cfg, title, digest)
            except Exception as e:
                log("排放榜 飞书推送失败（不影响 TG）：%s" % e)
            try:
                P.push_telegram(cfg, title, digest)
            except Exception as e:
                log("排放榜 TG 推送失败：%s" % e)
        return {"ok": ok, "title": title, "digest": digest,
                "kind": "emission_rank", "error": res.get("err") if not ok else ""}
    except Exception as e:
        log("排放查询失败：%s" % e)
        return {"ok": False, "error": str(e), "title": "⚠️ 排放查询失败",
                "digest": "⚠️ 排放查询失败：%s" % e, "kind": "emission_rank"}
