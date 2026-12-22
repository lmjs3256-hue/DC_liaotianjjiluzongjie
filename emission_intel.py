"""子网排放比例分配查询 v1.30.49（/排放 SN）。

单独查询某个子网的每日 emission 在「所有者 / 矿工 / 验证人」三方的分配比例，
飞书 + TG 双推；也可末尾加 nopush 只生成不推送。

数据源：复用 subnet_research.src_income(sn) —— bittensor.ai 子网页的
「Daily distribution」段（三方 pct + 各自 alpha/TAO），以及该源的 chain_flags
（taostats API：排放开关 / gamma 开关 / 支付明细）。纯模板渲染，不调模型、不编造；
页面未列的行（如 owner cut=0 的 SN50 无 Owner 行）如实标注，不臆造 0%。

命令：/排放 50    → 查 SN50；/排放 118 nopush → 只生成不推。
"""

import datetime
import re

import pipeline as P
import subnet_research as R

_TZ8 = datetime.timezone(datetime.timedelta(hours=8))


def _pct(v):
    """比例：页面已给字符串（如 '33.00'），原样返回并带 %；缺失返回 None。"""
    if v in (None, "", 0, 0.0):
        return None
    return str(v)


def _num(v, nd=2):
    """数字格式化：带千分位，与 income_block 的展示保持一致。"""
    if v in (None, ""):
        return None
    try:
        return ("{:,.%df}" % nd).format(float(v))
    except Exception:
        return str(v)


def _flag_word(v):
    if v is True:
        return "开"
    if v is False:
        return "关"
    return "未记录"


def _fill_from_metrics(sn, inc, log=None):
    """网页解析失败时，用 taostats metrics 补齐三方比例（v1.0.9 兜底）。

    背景（2026-12-21）：`/排放 8` 报「页面可访问但未解析到收入/回购字段」——
    bittensor.ai 页面结构变了，SN8 的 RSC payload 不再含 ownerBuybacks/netEmission。
    但三方分配比例（owner_share/miner_share/validator_share）是 taostats metrics
    的稳定结构化字段，不依赖网页。

    策略：只在网页源失败（inc['ok'] 为假）时补齐，**不覆盖**网页已解析出的值；
    补齐成功后把 ok 置真并标注来源，让报告能正常出数据而不是整篇失败。
    取数失败静默忽略（保持原有失败行为，绝不编造）。
    """
    log = log or (lambda s: None)
    if not isinstance(inc, dict):
        return inc
    if inc.get("ok"):
        return inc          # 网页源成功，不动它
    try:
        import pipeline as P
        import gamma_intel as G
        cfg = getattr(P, "_CFG", None) or P.load_config()
        obj = G._api_get(cfg, "/v1/subnets/metrics",
                         {"page": 1, "limit": 200}, log, _fast=True)
        rows = obj.get("data") or []
        row = next((r for r in rows if int(r.get("netuid", -1)) == int(sn)), None)
        if not row:
            return inc
        def _p(v):
            if v in (None, ""):
                return None
            try:
                return round(float(v) * 100.0, 2)
            except (TypeError, ValueError):
                return None
        op, mp, vp = _p(row.get("owner_share")), _p(row.get("miner_share")), _p(row.get("validator_share"))
        if op is None and mp is None and vp is None:
            return inc      # 一个都没有就不算补齐
        inc = dict(inc)
        inc.update(ok=True, err="", fallback="metrics",
                   owner_pct=op, miner_pct=mp, validator_pct=vp,
                   chain_flags=inc.get("chain_flags") or {})
        log("排放比例：网页源失败，已用 taostats metrics 补齐三方比例（SN%d）" % int(sn))
        return inc
    except Exception as e:
        log("排放比例 metrics 兜底也失败（保持原失败）：%s" % str(e)[:120])
        return inc


def collect(sn, log=None):
    """取 SN 的收入/回购源（含三方排放比例 + chain_flags）。失败返回 ok=False 的结构。

    v1.0.9：网页源失败时用 taostats metrics 兜底补齐三方比例（见 _fill_from_metrics）。
    """
    log = log or (lambda s: None)
    try:
        inc = R.src_income(int(sn))
    except Exception as e:
        log("排放比例取数异常：%s" % e)
        return {"ok": False, "sn": int(sn), "err": str(e)[:160]}
    return _fill_from_metrics(int(sn), inc, log)


def format_report(sn, inc, now=None):
    """纯模板渲染中文报告（不调模型）。"""
    now = now or datetime.datetime.now(_TZ8)
    title = "📊 SN%d 排放比例分配 · %s" % (int(sn), now.strftime("%Y-%m-%d %H:%M"))
    L = [
        title,
        "数据源：bittensor.ai 子网页「Daily distribution」（每日排放三方分配，链上公开数据）",
        "口径：每日新发行的 alpha 分给矿工/验证人/所有者；所有者那份是协议补贴（Owner Cut），"
        "不等于项目卖产品赚的钱。",
        "",
    ]
    if not isinstance(inc, dict) or not inc.get("ok"):
        err = (inc or {}).get("err") or "页面未返回"
        L.append("⚠️ 未获取到 SN%d 的排放分配数据（%s）；不编造、不臆测。" % (int(sn), err))
        return "\n".join(L)

    daily_a = inc.get("daily_alpha")
    daily_t = inc.get("daily_tao")
    parts = []
    if daily_a:
        parts.append("%s α/日" % _num(daily_a, 0))
    if daily_t:
        parts.append("≈ %s τ/日" % _num(daily_t, 2))
    if parts:
        L.append("每日排放总量：%s（按当日池价折算） [bittensor.ai]" % " ".join(parts))

    L.append("")
    L.append("【三方排放比例分配】")
    if inc.get("fallback") == "metrics":
        L.append("ℹ️ 数据来源：bittensor.ai 页面结构变更未解析到收入/回购，")
        L.append("　　　三方比例改用 taostats 链上 metrics 补齐（owner/miner/validator_share）；")
        L.append("　　　每日 α/τ 金额需页面数据，本次未获取，故不列金额。")
    # 用户要求顺序：所有者 → 矿工 → 验证人；每行给出 pct + alpha/tau（页面原文照抄）。
    for label, key in (("所有者（Owner Cut）", "owner"),
                       ("矿工（Miners）", "miner"),
                       ("验证人（Validators）", "validator")):
        pct = _pct(inc.get(key + "_pct"))
        if pct is None:
            # 页面未列该行（如 owner cut=0 的 SN50）：如实标注，不臆造 0%
            L.append("- %s：页面未单列（该子网可能为 0%% 或未分配）[bittensor.ai]" % label)
            continue
        a = _num(inc.get(key + "_alpha"), 0)
        t = _num(inc.get(key + "_tao"), 2)
        seg = "- %s：%s%%" % (label, pct)
        if a:
            seg += "　%s α/日" % a
        if t:
            seg += "（≈ %s τ/日）" % t
        L.append(seg + " [bittensor.ai]")
    cut = _pct(inc.get("owner_cut_pct"))
    if cut:
        L.append("- 所有者抽成比例（Owner Cut）：%s%% [bittensor.ai]" % cut)

    cf = inc.get("chain_flags") or {}
    if cf.get("ok"):
        L.append("")
        L.append("【链上状态】排放：%s ｜ gamma支付：%s [taostats API]"
                 % (_flag_word(cf.get("emission_enabled")),
                    _flag_word(cf.get("gamma_enabled"))))
        if cf.get("emission_enabled") is False:
            L.append("- 排放关的含义：链上把 alpha_in/tao_in/excess_tao 的买入视为 0，pool 侧 emission 不计入")
        if cf.get("emission_enabled") is None:
            L.append("- 排放「未记录」：该区块未存此开关，不等于关闭")
    else:
        L.append("")
        L.append("【链上状态】排放：未获取 ｜ gamma支付：未获取（%s）[taostats API]"
                 % (cf.get("err") or "接口未返回"))

    L.append("")
    L.append("详见 https://bittensor.ai/subnets/%d" % int(sn))
    return "\n".join(L)


def run_emission(cfg, sn, push=True, log=None, now=None):
    """主入口。返回 {ok, title, digest, sn, kind, error}。"""
    P._CFG = cfg
    log = log or (lambda s: None)
    try:
        sn = int(sn)
        if not (1 <= sn <= 4096):
            raise RuntimeError("子网编号应在 1~4096 之间，收到：%s" % sn)
        inc = collect(sn, log)
        digest = format_report(sn, inc, now)
        title = "📊 SN%d 排放比例分配" % sn
        ok = bool(inc.get("ok"))
        log("排放比例查询完成：SN%d（%s）" % (sn, "成功" if ok else inc.get("err")))
        if push:
            try:
                P.push_feishu(cfg, title, digest)
            except Exception as e:
                log("排放比例 飞书推送失败（不影响 TG）：%s" % e)
            try:
                P.push_telegram(cfg, title, digest)
            except Exception as e:
                log("排放比例 TG 推送失败：%s" % e)
        return {"ok": ok, "title": title, "digest": digest, "sn": sn, "kind": "emission",
                "error": inc.get("err") if not ok else ""}
    except Exception as e:
        log("排放比例查询失败：%s" % e)
        return {"ok": False, "error": str(e), "title": "⚠️ 排放比例查询失败",
                "digest": "⚠️ 排放比例查询失败：%s" % e, "kind": "emission"}
