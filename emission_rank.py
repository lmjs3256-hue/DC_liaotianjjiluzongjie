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

import gamma_intel as G
import pipeline as P

_TZ8 = datetime.timezone(datetime.timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
SUBNETS_JSON = os.path.join(HERE, "subnets.json")
TOP_N = 10
_PAGE_LIMIT = 200          # 一页取完全网 141 行，严禁翻页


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
    """单页取数（不翻页）；失败抛异常，由调用方转成明确失败文案。"""
    obj = G._api_get(cfg, path, {"page": 1, "limit": _PAGE_LIMIT}, log)
    if not isinstance(obj, dict):
        raise RuntimeError("%s 返回格式异常" % path)
    data = obj.get("data") or []
    if not data:
        raise RuntimeError("%s 未返回数据（可能限流）" % path)
    return data


def _emission_val(r):
    """emission 是 str raw 数值；缺失/非法返回 None（绝不臆造 0）。"""
    v = r.get("emission")
    if v in (None, ""):
        return None
    try:
        return float(v)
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
    return {"ok": True, "rows": rows, "total_emission": total,
            "total_subnets": len(rows), "names": load_names(), "flags": flags,
            "flags_ok": flags_ok, "flags_err": flags_err, "err": ""}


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
    now = now or datetime.datetime.now(_TZ8)
    sn = int(sn)
    title = "📊 SN%d 排放 · %s" % (sn, now.strftime("%Y-%m-%d %H:%M"))
    L = [
        title,
        "数据源：taostats /v1/subnets/metrics（emission 份额）｜ /v1/subnets/pools（排放开关）｜ 名称取本地子网库",
        "",
    ]
    if not res.get("ok"):
        L.append("⚠️ SN%d 排放取数失败（%s）；查询失败 ≠ 没有排放，不编造数据。" % (sn, res.get("err") or "未知原因"))
        return "\n".join(L)

    x = res["one"]
    names = res.get("names") or {}
    name = names.get(sn) or "未知"
    L.append(f"子网：SN{sn} {name}")
    L.append(f"排放比例：{x['pct']:.2f}%（占全网 emission 份额）")
    L.append(f"全网排名：第 {x['rank']} / {res['total_subnets']} 个有效子网")
    L.append(f"排放：{_flag_word(x.get('flag'))}")
    if x.get("flag") is False:
        L.append("- 排放关的含义：链上把 alpha_in/tao_in/excess_tao 的买入视为 0，pool 侧 emission 不计入")
    if x.get("flag") is None:
        if res.get("flags_ok") is False:
            L.append("- 排放开关端点限流未获取，此处显示「未记录」；不等于关闭")
        else:
            L.append("- 排放「未记录」：该区块未存此开关，不等于关闭")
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
