# -*- coding: utf-8 -*-
"""Gamma 情报汇总（v1.29.0）

数据源：taostats 官方 Gamma API（/v1/gamma/subnets|activity|deposits）。
功能：开通子网列表、当前收支总览、自然周/月统计、单子网明细（机制 1）；
      跨子网支付总览与周/月统计（机制 2，源子网 emission → 目标子网 Gamma）。
口径：机制 1 = 客户钱包 → 子网；机制 2 = 源子网 → 目标子网（emission_mint）。
      两套机制各自成表，绝不混算。

单位（实测校验）：gamma/alpha/tao/tao_value/alpha_sold 均为 rao(1e-9)，展示前 ÷1e9；
      usd_value 已是美元（四舍五入到分）；emission share 是 u64 比例 ÷(2^64-1)。

输出：数据表为主 + 一段只引用表内数字的解读（代码模板生成，不调大模型、不编造）。
"""
import datetime
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import pipeline as P
import taostats_keys as TK

API_BASE = "https://api.taostats.io"
_TZ8 = datetime.timezone(datetime.timedelta(hours=8))
_PAGE = 200          # taostats 单页上限
_MAX_PAGES = 20      # 防失控：单个端点最多翻 20 页（4000 行）
# v1.0.8：activity 流水端点实测 36,762 行，旧上限 20 页只能取 4,000 行（覆盖 10.9%），
# 统计口径长期残缺。改为按 pagination.total_items 动态算页数，并给硬上限兜底。
_MAX_PAGES_HARD = 300   # 硬上限（60,000 行），防接口异常时无限翻页
_PAGE_DYNAMIC = True    # 允许按 total_items 扩页；False 时退回旧 _MAX_PAGES 行为
_RECENT_MAX_PAGES = 2   # 「最近 N 条」展示型取数的翻页上限（v1.0.9，防全量 184 页必 429）
_API_RETRIES = 4     # taostats 429 限流重试次数（v1.30.60）
# v1.30.76：_fast 模式的「密集试探」参数。taostats 是滑动窗口限流，
# 实测成功窗口只持续几秒（12-19 06:44 每 5 秒探一次，通过率约 20%）。
# 指数退避 4 次（2/4/8/16s）容易全部错过窗口，改为 8 次 × 1.5 秒。
_API_RETRIES_FAST = 8
_FAST_WAIT_SEC = 1.5
_U64MAX = 18446744073709551615
# runtime 493（2026-11-20）把 Gamma 付费从 spender 扣款改为客户 hotkey 自签；
# 只用于报告里标注数据截止时间，不做跨机制字段混算。
_V493_BLOCK = 9549577


def _log(fn, msg):
    if fn:
        try:
            fn(msg)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------------
def _api_get(cfg, path, params=None, log=None, _fast=False, attempts=None):
    """GET 一个 taostats 端点。必带 User-Agent（实测无 UA 返回 403）；复用 pipeline 代理。

    v1.30.60：429 限速自动等待重试（discord _api_fetch 同款退避）。
    taostats 免费/共享 key 的 429 很常见，旧版直接抛 HTTPError，
    被 challenge_intel._rows 吞成空列表 → 门槛分母缺失 → 误报「0 个挑战」。

    v1.30.76：新增 `_fast` 开关（默认 False，行为完全不变）。taostats 是**滑动
    窗口**限流，实测成功窗口只持续几秒（06:44 每 5 秒探一次通过率约 20%），
    指数退避 2/4/8/16s 的 4 次机会很容易全部错开窗口。emission_rank 这类
    「一次要取完整页」的调用传 `_fast=True`，改为 8 次 × 1.5 秒的密集试探，
    更容易踩中窗口。SN74 监控等要快速失败的场景不要传此参数。

    v1.0.8（2026-12-21）：多 key 轮换。taostats 限流是**按 key** 计的，
    撞 429 后换下一把 key 立刻可用（实测单 key 连翻 10 页成功率约 50%，
    多 key 轮换基本不掉）。配置 `taostats_api_keys` 列表即可启用，
    只配 `taostats_api_key` 时行为与旧版完全一致。401/403 视为该 key 失效，
    若还有别的 key 就切走继续，全部失效才抛错。

    v1.0.9（2026-12-23）：接入进程级节流（`TK.throttle`）。此前所有模块都是
    fire-and-forget，1 把 key 十几秒就能打满窗口，随后整段全 429——/锁仓 4
    卡三分钟、比例覆盖率仅 55% 就是这么来的。现在请求匀速消耗而非突发。
    """
    keys = TK.key_list(cfg)
    if not keys:
        raise RuntimeError("未配置 taostats_api_key，无法查询 Gamma 情报")
    qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
    url = API_BASE + path + ("?" + qs if qs else "")
    P._CFG = cfg                      # net_open 的代理策略读这个全局
    # v1.30.85：`attempts` 显式指定总尝试次数，供**批量低优先级**取数用。
    # 批量场景（如全网 120 个子网的排名）里单个子网失败无所谓，但若每个都原地
    # 重试 4~8 次，重试本身就吃掉后面的额度，把偶发失败放大成整段雪崩。
    # 传 attempts=1 表示「只试一次，失败立刻交给上层跳过」。
    if attempts is not None:
        attempts = max(1, int(attempts))
    else:
        attempts = _API_RETRIES_FAST if _fast else _API_RETRIES
    key = keys[0]
    last = None
    for i in range(attempts):
        # 已判定限流窗口打满：立刻失败，把决策权交回上层（它有自己的退避/熔断），
        # 否则每种调用都在底层硬撑 8 次，同一段限流被反复等待几十遍。
        if TK.cooling():
            raise RuntimeError("taostats %s 被限流（冷却期内，未发起请求）：%s"
                               % (path, last or "HTTP 429"))
        # 每次真实发起前都过一遍节流：重试也算请求，不能只限首轮。
        TK.throttle()
        req = urllib.request.Request(url, headers={
            "Authorization": key,
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
        })
        try:
            raw = P.net_open(req, timeout=30, url=url)
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict):
                raise RuntimeError("taostats 接口返回格式异常")
            TK.note_ok()
            return obj
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                TK.note_fail()
            if e.code in (401, 403):
                # 该 key 失效：还有别的 key 就换一把继续，全挂了才抛错
                nxt = TK.next_key(cfg, key)
                if nxt and nxt != key:
                    _log(log, "taostats %s HTTP %s：key 尾号 …%s 失效，切下一把 key"
                         % (path, e.code, key[-4:]))
                    key = nxt
                    continue
                raise RuntimeError("taostats API 拒绝访问（HTTP %s）：taostats_api_key 无效或额度不足" % e.code)
            if e.code != 429:
                raise
            # 429：优先换 key（换 key 通常立即可用），没得换再退避等待
            nxt = TK.next_key(cfg, key)
            if nxt and nxt != key:
                _log(log, "taostats %s HTTP 429：key 尾号 …%s 被限，切下一把 key（第 %d/%d 次）"
                     % (path, key[-4:], i + 1, attempts))
                key = nxt
                if _fast:
                    time.sleep(_FAST_WAIT_SEC)
                continue
            if _fast:
                wait = _FAST_WAIT_SEC     # 密集试探：固定短间隔，便于踩中滑动窗口
            else:
                wait = 2.0 * (2 ** i)     # 2s / 4s / 8s / 16s
                try:
                    body = e.read().decode("utf-8", "replace")
                    obj = json.loads(body)
                    if isinstance(obj, dict) and obj.get("retry_after"):
                        wait = float(obj["retry_after"])
                except Exception:
                    pass
                wait = min(max(wait, 1.0), 30.0)
            _log(log, "taostats %s HTTP 429 限流，等待 %.1fs 重试（第 %d/%d 次）"
                 % (path, wait, i + 1, attempts))
            time.sleep(wait)
        except Exception as e:
            last = e
            if i + 1 < attempts:
                time.sleep(1.5)
    raise RuntimeError("taostats %s 连续 %d 次请求失败：%s" % (path, attempts, last))


def _api_all(cfg, path, params=None, log=None):
    """翻页取全部行。返回 (rows, total_items)。

    v1.0.8：页上限改为按 `pagination.total_items` 动态计算（旧版固定 20 页，
    遇到 36,762 行的 activity 只能取 4,000 行、覆盖率 10.9%，统计口径残缺）。
    仍保留 `_MAX_PAGES_HARD` 硬上限防失控；`_PAGE_DYNAMIC=False` 可退回旧行为。
    取不全时写一条告警日志（含覆盖率），避免"静默截断"再次发生。
    """
    rows = []
    page = 1
    total = 0
    limit_pages = _MAX_PAGES
    while page <= limit_pages:
        p = dict(params or {})
        p["page"] = page
        p["limit"] = _PAGE
        # v1.0.10：翻页途中失败重试 1 次；仍失败则**抛错**，由调用方决定降级。
        # v1.0.11：受限流熔断时不再白等 1.5s 重试——冷却期内再试必然还是 429。
        obj = None
        for _try in range(2):
            try:
                obj = _api_get(cfg, path, p, log)
                break
            except Exception as e:
                if _try == 0:
                    if TK.cooling():
                        raise RuntimeError("taostats %s 第 %d 页取数失败（限流冷却中）：%s"
                                           % (path, page, str(e)[:160]))
                    _log(log, "taostats %s 第 %d 页失败，1.5s 后重试：%s"
                         % (path, page, str(e)[:100]))
                    time.sleep(1.5)
                else:
                    _log(log, "taostats %s 第 %d 页放弃（已取 %d 行）：%s"
                         % (path, page, len(rows), str(e)[:100]))
                    # v1.0.10：翻页途中失败**不再静默 break 后当成功返回**。
                    # 旧行为会返回残缺行集但调用方无从得知，等于把「限流」伪装成
                    # 「数据就这么点」；抛出后由调用方显式决定降级（缓存/标注）。
                    raise RuntimeError("taostats %s 第 %d 页取数失败：%s"
                                       % (path, page, str(e)[:160]))
        if obj is None:
            break
        data = obj.get("data") or []
        rows.extend(data)
        pag = obj.get("pagination") or {}
        try:
            total = int(pag.get("total_items") or len(rows))
        except (TypeError, ValueError):
            total = len(rows)
        # 首轮拿到 total 后按需扩容（dynamic 关闭时保持旧上限不变）
        if _PAGE_DYNAMIC and total > 0:
            need = (total + _PAGE - 1) // _PAGE
            limit_pages = min(max(need, _MAX_PAGES), _MAX_PAGES_HARD)
        nxt = pag.get("next_page")
        if not nxt or not data:
            break
        try:
            page = int(nxt)
        except (TypeError, ValueError):
            break
    if total and len(rows) < total:
        _log(log, "⚠️ taostats %s 取数不全：%d/%d 行（覆盖 %.1f%%），已翻 %d 页，"
                  "如需完整数据请配多把 key（taostats_api_keys）"
             % (path, len(rows), total, len(rows) * 100.0 / total, page - 1 if page else 0))
    return rows, total


def recent_activity(cfg, kind=None, need=15, ts_start=None, log=None):
    """只取「最近 need 条」流水，不翻全量（v1.0.9）。

    背景：activity 端点实测 36,768 行，全量翻页要 184 次请求，单 key 在
    taostats 滑动窗口限流下必然 429（00:40 / 00:52 两次 /gamma 就是这样挂的）。
    而展示「最近 N 条付款流水」只需第 1 页（200 条，按时间倒序）。

    策略：从第 1 页顺序翻，累计够 need 行就停；最多翻 _RECENT_MAX_PAGES 页兜底。
    翻页期间偶发 429 由 _api_get 的低次数重试兜住；仍失败但有部分数据就返回部分，
    一条都没取到才返回空列表（报告降级为空流水，不影响累计数字——累计来自 subnets）。

    注意：本函数**不参与任何累计求和**，累计口径一律用 subnets 端点的预聚合字段。
    """
    params = {}
    if kind:
        params["type"] = kind
    if ts_start is not None:
        params["timestamp_start"] = int(ts_start)
    rows = []
    page = 1
    while page <= _RECENT_MAX_PAGES:
        p = dict(params)
        p["page"] = page
        p["limit"] = _PAGE
        try:
            obj = _api_get(cfg, "/v1/gamma/activity", p, log)
        except Exception as e:
            _log(log, "Gamma 最近流水第 %d 页取数失败（已有 %d 行，继续用已有数据）：%s"
                 % (page, len(rows), str(e)[:120]))
            break
        data = obj.get("data") or []
        rows.extend(data)
        if len(rows) >= need or not data:
            break
        pag = obj.get("pagination") or {}
        nxt = pag.get("next_page")
        if not nxt:
            break
        try:
            page = int(nxt)
        except (TypeError, ValueError):
            break
    _log(log, "Gamma 最近流水：取 %d 行（需求 %d，翻了 %d 页）"
         % (len(rows), need, min(page, _RECENT_MAX_PAGES)))
    return rows


def fetch_subnets(cfg, log=None):
    """全部子网的 Gamma 总览（含开通标志、收支、emission 分配字段）。"""
    rows, total = _api_all(cfg, "/v1/gamma/subnets", log=log)
    _log(log, "Gamma 取数：子网 %d 行（总 %d）" % (len(rows), total))
    return rows


def fetch_activity(cfg, kind=None, ts_start=None, ts_end=None, log=None, netuid=None):
    """支付流水。kind=mint/spend；ts 为 Unix 秒（北京时间自然周期由调用方算）。

    netuid：指定子网时服务端过滤（v1.0.10）。实测 /v1/gamma/activity 支持
    netuid 参数：SN53 spend=95 行、mint=43 行、全部=1,276 行，而全网全部
    流水 36,768 行。**不传 netuid 就退化成翻全网**，42 页请求必然撞 429
    ——这正是 /gamma SN53 统计出全网数据、且频繁超时的根因。
    """
    params = {}
    if kind:
        params["type"] = kind
    if netuid is not None:
        params["netuid"] = int(netuid)
    if ts_start is not None:
        params["timestamp_start"] = int(ts_start)
    if ts_end is not None:
        params["timestamp_end"] = int(ts_end)
    rows, total = _api_all(cfg, "/v1/gamma/activity", params, log)
    _log(log, "Gamma 取数：流水 %s%s %d 行（总 %d）" % (
        kind or "全部", (" SN%d" % int(netuid)) if netuid is not None else "", len(rows), total))
    return rows


def fetch_emission_mint(cfg, ts_start=None, ts_end=None, log=None):
    """机制2 跨子网支付流水：源子网 emission → 目标子网 Gamma（type=emission_mint）。"""
    rows = fetch_activity(cfg, "emission_mint", ts_start, ts_end, log)
    _log(log, "Gamma 取数：跨子网 emission_mint %d 行" % len(rows))
    return rows


def fetch_deposits(cfg, log=None):
    rows, total = _api_all(cfg, "/v1/gamma/deposits", log=log)
    _log(log, "Gamma 取数：deposit %d 行（总 %d）" % (len(rows), total))
    return rows


# ---------------------------------------------------------------------------
# 换算与格式化
# ---------------------------------------------------------------------------
def _num(x):
    try:
        return float(x) if x is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def g_rao(x):
    """rao → Gamma。"""
    return _num(x) / 1e9


def fmt_g(x, dec=2):
    return format(g_rao(x), ",.%df" % dec)


def fmt_usd(x):
    return "%.2f" % _num(x)


def share_pct(share):
    return _num(share) / float(_U64MAX) * 100.0


def short_addr(a):
    a = str(a or "")
    if not a:
        return "未知"
    return (a[:8] + "…" + a[-6:]) if len(a) > 16 else a


def _kb():
    try:
        return P._subnet_kb()
    except Exception:
        return {}


def sn_name(sn, kb=None):
    kb = kb if kb is not None else _kb()
    subs = (kb or {}).get("subnets") or {}
    d = subs.get(str(sn)) or {}
    name = str(d.get("name") or "").strip()
    return ("SN%d %s" % (sn, name)) if name else ("SN%d" % sn)


def sn_name_link(sn, kb=None):
    """SN编号 + 蓝色链接名称：SN%d [名称](taostats详情页)。

    只把名称包成链接、编号留普通字，飞书 lark_md 与 TG 旧版 Markdown
    都把 [文字](url) 渲染成蓝色可点链接——与 lium.io/everyframe.studio
    这类域名自动变蓝的效果一致。链接用项目既有惯例 /subnets/<编号>。
    URL 无下划线，不会被 TG _tg_md 的 '_' 转义破坏。
    """
    kb = kb if kb is not None else _kb()
    subs = (kb or {}).get("subnets") or {}
    d = subs.get(str(sn)) or {}
    name = str(d.get("name") or "").strip()
    url = "https://taostats.io/subnets/%d" % int(sn)
    return ("SN%d [%s](%s)" % (int(sn), name, url)) if name else ("SN%d" % int(sn))


def enabled_subnets(rows):
    """按 gamma_enabled 过滤并按花费降序。"""
    out = [d for d in rows if d.get("gamma_enabled")]
    out.sort(key=lambda d: g_rao(d.get("gamma_spent")), reverse=True)
    return out


def emission_share_config(rows):
    """从 /gamma/subnets 提取跨子网 emission 配置比例。

    返回 [(源SN, 目标SN, 百分比)]，按百分比降序。
    """
    out = []
    for d in rows:
        try:
            src = int(d.get("netuid"))
        except (TypeError, ValueError):
            continue
        for s in (d.get("gamma_emission_shares") or []):
            try:
                tgt = int(s.get("target_netuid"))
            except (TypeError, ValueError):
                continue
            out.append((src, tgt, share_pct(s.get("share"))))
    out.sort(key=lambda x: x[2], reverse=True)
    return out


def agg_emission(acts):
    """按 (源SN→目标SN) 聚合 emission_mint 流水。

    返回 {(src, tgt): {"gamma":Γ, "usd":美元, "alpha":卖出alpha, "cnt":笔数, "last":时间}}。
    """
    from collections import defaultdict
    out = defaultdict(lambda: {"gamma": 0.0, "usd": 0.0, "alpha": 0.0, "cnt": 0, "last": ""})
    for d in acts:
        try:
            src, tgt = int(d.get("source_netuid")), int(d.get("netuid"))
        except (TypeError, ValueError):
            continue
        c = out[(src, tgt)]
        c["gamma"] += g_rao(d.get("gamma"))
        c["usd"] += _num(d.get("usd_value"))
        c["alpha"] += g_rao(d.get("alpha_sold"))
        c["cnt"] += 1
        ts = str(d.get("timestamp") or "")
        if ts > c["last"]:
            c["last"] = ts
    return dict(out)


def period_bounds(scope, now=None):
    """返回 (ts_start, ts_end, 中文标签)。now 为北京时间 datetime。"""
    now = now or datetime.datetime.now(_TZ8)
    if scope == "week":
        start = (now - datetime.timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0)
        label = "本周（%s 周一 00:00 → 现在）" % start.strftime("%Y-%m-%d")
    elif scope == "month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        label = "本月（%s 00:00 → 现在）" % start.strftime("%Y-%m-%d")
    else:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        label = "今日（%s 00:00 → 现在）" % start.strftime("%Y-%m-%d")
    return int(start.timestamp()), int(now.timestamp()), label


# ---------------------------------------------------------------------------
# 报告生成
# ---------------------------------------------------------------------------
def _table_header():
    return "子网 | 铸造Γ | 花费Γ | 未花Γ | 烧alpha | 笔数(铸/花)"


def _table_row(sn, minted, spent, outstanding, burned, mc, sc, kb=None):
    return "%s | %s | %s | %s | %s | %d/%d" % (
        sn_name(sn, kb), fmt_g(minted), fmt_g(spent), fmt_g(outstanding),
        fmt_g(burned), int(mc or 0), int(sc or 0))


def report_list(cfg, log=None, now=None):
    """开通 Gamma 支付的子网列表（用户要的专门入口）。"""
    rows = fetch_subnets(cfg, log)
    # 开通列表按子网编号从小到大排（收支总览仍按花费降序，两处口径不同）
    enabled = sorted(enabled_subnets(rows), key=lambda d: int(d["netuid"]))
    now = now or datetime.datetime.now(_TZ8)
    lines = ["📋 已开通 Gamma 支付的子网（共 %d 个，SN编号+名称）" % len(enabled), ""]
    lines.append("截至：%s（北京时间，链上最新区块数据）" % now.strftime("%Y-%m-%d %H:%M"))
    lines.append("")
    if not enabled:
        lines.append("当前未查到开通 Gamma 的子网。")
    else:
        for i, d in enumerate(enabled, 1):
            shares = d.get("gamma_emission_shares") or []
            extra = ""
            if shares:
                parts = ["SN%s %s" % (s.get("target_netuid"), format(share_pct(s.get("share")), ".1f") + "%")
                         for s in shares]
                extra = "；emission 分配→ " + "、".join(parts)
            lines.append("%d. %s ｜ 花费 %s Γ ｜ 未花 %s%s" % (
                i, sn_name_link(int(d["netuid"])), fmt_g(d.get("gamma_spent")),
                fmt_g(d.get("gamma_outstanding")), extra))
    lines.append("")
    lines.append("说明：开通=子网已打开 Gamma 开关；「花费」是客户用掉的服务信用（1Γ≈1美元），")
    lines.append("      不是子网收入，也不代表外部客户真实付费（可能含内部测试）。")
    title = "📋 Gamma 开通子网列表 · %s" % now.strftime("%Y-%m-%d %H:%M")
    return {"ok": True, "title": title, "digest": "\n".join(lines),
            "kind": "list", "count": len(enabled)}


def _agg_by_sn(acts):
    """按 netuid 聚合 gamma(rao) 与笔数，返回 {sn: [sum, count]}。"""
    out = {}
    for d in acts:
        try:
            sn = int(d.get("netuid"))
        except (TypeError, ValueError):
            continue
        cell = out.setdefault(sn, [0.0, 0])
        cell[0] += g_rao(d.get("gamma"))
        cell[1] += 1
    return out


def _top_payers(acts, limit=5):
    """按付款方聚合 spend，返回 [(地址, 金额Γ, 主要子网)]。"""
    from collections import defaultdict
    by = defaultdict(lambda: [0.0, 0, {}])
    for d in acts:
        who = d.get("hotkey") or d.get("coldkey") or d.get("service") or ""
        if not who:
            continue
        try:
            sn = int(d.get("netuid"))
        except (TypeError, ValueError):
            sn = 0
        cell = by[who]
        cell[0] += g_rao(d.get("gamma"))
        cell[1] += 1
        cell[2][sn] = cell[2].get(sn, 0.0) + g_rao(d.get("gamma"))
    out = sorted(by.items(), key=lambda kv: kv[1][0], reverse=True)
    res = []
    for who, cell in out[:limit]:
        main_sn = max(cell[2].items(), key=lambda kv: kv[1])[0] if cell[2] else 0
        res.append((who, cell[0], main_sn, cell[1]))
    return res


def report_snapshot(cfg, log=None, now=None):
    """当前收支总览（累计，全网关+开通子网表 + 最近支付）。

    v1.0.9（2026-12-21）：修复 activity 全量翻页导致必然 429 的缺陷。
    本报告的累计口径（铸造/花费/未花/烧 alpha）全部来自 `subnets` 端点
    （142 行、1 页即可），activity 只用来展示「最近 5 条付款流水」——
    旧版却拉全量 36,768 行（184 页），单 key 滑动窗口限流下必挂。
    改为 `recent_activity()` 只取前几页，拿到够展示的量就停，不再翻全量。
    """
    rows = fetch_subnets(cfg, log)
    enabled = enabled_subnets(rows)
    acts = recent_activity(cfg, "spend", need=15, log=log)
    now = now or datetime.datetime.now(_TZ8)
    tot_mint = sum(g_rao(d.get("gamma_minted")) for d in enabled)
    tot_spent = sum(g_rao(d.get("gamma_spent")) for d in enabled)
    tot_out = sum(g_rao(d.get("gamma_outstanding")) for d in enabled)
    tot_burn = sum(g_rao(d.get("alpha_burned_for_gamma")) for d in enabled)

    lines = ["💰 Gamma 收支总览（累计，链上数据）", ""]
    lines.append("截至：%s（北京时间）｜口径：客户烧 alpha 铸造 Gamma 买子网服务（机制1）" %
                 now.strftime("%Y-%m-%d %H:%M"))
    lines.append("")
    lines.append("全网汇总：铸造 %s Γ ｜ 花费 %s Γ ｜ 未花 %s Γ ｜ 累计烧 alpha %s" % (
        format(tot_mint, ",.2f"), format(tot_spent, ",.2f"),
        format(tot_out, ",.2f"), format(tot_burn, ",.2f")))
    if tot_mint > 0:
        lines.append("整体花费/铸造 = %.1f%%（花费掉的信用占比）" % (tot_spent / tot_mint * 100))
    lines.append("")
    lines.append("【已开通子网收支表】（按花费降序，最多列 15 个）")
    lines.append(_table_header())
    for d in enabled[:15]:
        lines.append(_table_row(int(d["netuid"]), d.get("gamma_minted"), d.get("gamma_spent"),
                                d.get("gamma_outstanding"), d.get("alpha_burned_for_gamma"),
                                d.get("mint_count"), d.get("spend_count")))
    lines.append("")
    lines.append("【最近付款流水】（钱包 → 子网，最多 5 条）")
    for d in acts[:5]:
        try:
            sn = int(d.get("netuid"))
        except (TypeError, ValueError):
            sn = 0
        lines.append("- %s → %s：%s Γ（%s）" % (
            short_addr(d.get("hotkey") or d.get("coldkey")), sn_name(sn),
            fmt_g(d.get("gamma")), (d.get("timestamp") or "")[:16].replace("T", " ")))
    lines.append("")
    lines.append("📝 解读：Gamma 是子网的美元计价服务信用，铸造=烧 alpha 换来的额度、花费=客户实际用掉、")
    lines.append("      未花=还挂在账户里的余额；三者分开看，不能相加抵消。花费最高的子网是 %s。" %
                 (sn_name(int(enabled[0]["netuid"])) if enabled else "无"))
    lines.append("      钱包是链上地址，不等于公司或子网；本报告不推断客户身份。")
    title = "💰 Gamma 收支总览 · %s" % now.strftime("%Y-%m-%d")
    return {"ok": True, "title": title, "digest": "\n".join(lines),
            "kind": "snapshot", "count": len(enabled)}


def report_period(cfg, scope, log=None, now=None):
    """自然周/月统计：时间段内铸造、花费、按子网聚合、主要付款方。"""
    now = now or datetime.datetime.now(_TZ8)
    ts0, ts1, label = period_bounds(scope, now)
    mints = fetch_activity(cfg, "mint", ts0, ts1, log)
    spends = fetch_activity(cfg, "spend", ts0, ts1, log)
    mint_by = _agg_by_sn(mints)
    spend_by = _agg_by_sn(spends)
    sns = sorted(set(mint_by) | set(spend_by),
                 key=lambda s: spend_by.get(s, [0])[0], reverse=True)
    tot_mint = sum(v[0] for v in mint_by.values())
    tot_spend = sum(v[0] for v in spend_by.values())
    title_scope = "周" if scope == "week" else "月"

    lines = ["📅 Gamma %s统计：%s" % (title_scope, label), ""]
    lines.append("统计口径：北京时间自然%s｜铸造 %d 笔、花费 %d 笔" %
                 ("周" if scope == "week" else "月", len(mints), len(spends)))
    lines.append("区间铸造 %s Γ ｜ 花费 %s Γ" % (format(tot_mint, ",.2f"), format(tot_spend, ",.2f")))
    lines.append("")
    lines.append("子网 | 本%s铸造Γ | 本%s花费Γ | 笔数(铸/花)" % (title_scope, title_scope))
    for sn in sns[:15]:
        m = mint_by.get(sn, [0.0, 0])
        s = spend_by.get(sn, [0.0, 0])
        lines.append("%s | %s | %s | %d/%d" % (
            sn_name(sn), format(m[0], ",.2f"), format(s[0], ",.2f"), m[1], s[1]))
    if not sns:
        lines.append("（本%s无 Gamma 铸造或花费记录）" % title_scope)
    lines.append("")
    payers = _top_payers(spends, 5)
    if payers:
        lines.append("【主要付款方】（钱包 → 主要子网，本%s花费降序）" % title_scope)
        for who, amt, sn, cnt in payers:
            lines.append("- %s → %s：%s Γ（%d 笔）" % (
                short_addr(who), sn_name(sn), format(amt, ",.2f"), cnt))
    lines.append("")
    lines.append("📝 解读：本期铸造 %s Γ、花费 %s Γ；花费集中在 %s。" % (
        format(tot_mint, ",.2f"), format(tot_spend, ",.2f"),
        sn_name(sns[0]) if sns else "无"))
    lines.append("      数字取自链上本期流水；付款方为链上地址，不推断真实身份。")
    title = "📅 Gamma %s统计 · %s" % (title_scope, now.strftime("%Y-%m-%d"))
    return {"ok": True, "title": title, "digest": "\n".join(lines),
            "kind": scope, "mint": tot_mint, "spend": tot_spend}


# ---------------------------------------------------------------------------
# 单子网收支明细：全量累计 + 每日收支 + 日环比（v1.0.10）
# ---------------------------------------------------------------------------
# 链上流水 event_type 语义（实测 /v1/gamma/activity 字段）：
#   mint           本子网铸造 Γ（客户往本子网充值信用，是本子网的「收入」）
#   spend          本子网花费 Γ（消耗信用换取服务，是本子网的「支出」）
#   emission_mint  由某个 source_netuid 的 emission 折算成 Γ 打进本子网
#                  （机制 2：别的子网付费买本子网服务 → 对本子网是收入）
#   burn / deposit 等其它类型按出现情况归类，不臆造含义。
_INCOME_TYPES = ("mint", "emission_mint", "deposit_credit")
_SPEND_TYPES = ("spend",)

# 单子网流水本地缓存（v1.0.10）：taostats 单 key 滑动窗口限流很紧，SN53 全量
# 1,276 行要翻 7 页，连续翻必挂。成功取到后落盘，TTL 内直接复用，
# 既不重复耗额度，也保证用户重复查询时能出报告。
_ACT_CACHE_DIR = None
_ACT_CACHE_TTL = 3600      # 1 小时


def _act_cache_path(cfg):
    import os
    global _ACT_CACHE_DIR
    if _ACT_CACHE_DIR is None:
        base = str((cfg or {}).get("cache_dir") or "exports")
        _ACT_CACHE_DIR = os.path.join(base if os.path.isabs(base)
                                      else os.path.join(os.getcwd(), base), "gamma_act")
        try:
            os.makedirs(_ACT_CACHE_DIR, exist_ok=True)
        except OSError:
            _ACT_CACHE_DIR = os.getcwd()
    return _ACT_CACHE_DIR


def _act_cache_get(cfg, sn, ttl=None):
    """读缓存；过期或不存在返回 None。"""
    import os
    ttl = _ACT_CACHE_TTL if ttl is None else ttl
    if ttl <= 0:
        return None
    p = os.path.join(_act_cache_path(cfg), "sn%d.json" % int(sn))
    try:
        if not os.path.exists(p):
            return None
        if time.time() - os.path.getmtime(p) > ttl:
            return None
        with open(p, "r", encoding="utf-8") as f:
            obj = json.load(f)
        rows = obj.get("rows")
        return rows if isinstance(rows, list) and rows else None
    except (OSError, ValueError):
        return None


def _act_cache_put(cfg, sn, rows):
    import os
    if not rows:
        return
    p = os.path.join(_act_cache_path(cfg), "sn%d.json" % int(sn))
    try:
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"sn": int(sn), "ts": time.time(), "rows": rows}, f,
                      ensure_ascii=False)
    except OSError:
        pass


def _ev_type(d):
    """取事件类型。字段名实测为 event_type，兼容旧代码里的 type。"""
    return str(d.get("event_type") or d.get("type") or "").strip().lower()


def _day_key(d):
    """把 timestamp 换成北京时间日期字符串 YYYY-MM-DD。"""
    ts = d.get("timestamp")
    if not ts:
        return None
    s = str(ts)
    try:
        dt = datetime.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        return (dt + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")
    except ValueError:
        return s[:10]


def sn_activity(cfg, sn, ts_start=None, log=None, use_cache=True, ttl=None):
    """取指定子网的全部流水（服务端 netuid 过滤，量级 1 页~10 页）。

    与 fetch_activity(cfg, kind) 的区别：这里**必须**传 netuid，否则会退化成
    翻全网 36,768 行（42 页），既拿错数据也必然撞 429。

    带本地缓存：取数成功即落盘，TTL（默认 1 小时）内重复查询直接复用；
    取数失败时若有旧缓存则降级用旧缓存（并在日志说明），保证出得来报告。
    """
    if use_cache:
        cached = _act_cache_get(cfg, sn, ttl)
        if cached is not None:
            _log(log, "SN%d 流水命中本地缓存 %d 行（%.0f 分钟内）" % (
                int(sn), len(cached), _ACT_CACHE_TTL / 60.0))
            return cached
    try:
        rows = fetch_activity(cfg, None, ts_start=ts_start, log=log, netuid=int(sn))
    except Exception as e:
        stale = _act_cache_get(cfg, sn, ttl=0)
        if stale:
            _log(log, "SN%d 流水取数失败（%s），改用本地过期缓存 %d 行"
                 % (int(sn), str(e)[:80], len(stale)))
            return stale
        raise
    if rows:
        _act_cache_put(cfg, sn, rows)
    return rows


def agg_daily(acts, sn=None, big_g=1000.0):
    """按北京时间自然日聚合收支。

    返回 {日期: {"income": Γ, "spend": Γ, "net": Γ,
                 "income_n": 笔数, "spend_n": 笔数,
                 "em": Γ, "mint": Γ, "mint_n": n, "em_n": n,
                 "big": [(Γ, 类型, 地址), ...]}}   # big=单笔 ≥ big_g 的异常大额
    按日期倒序（最新在前）。

    口径说明（v1.0.10）：
      income = mint（客户充值）+ emission_mint（其它子网 emission 折算付费）
      两者分开保留在 mint / em 字段，报告里分列展示——否则单笔巨额 mint
      会把「每日收入」的形态完全盖住（实测 SN53 12-19 有一笔 115,307 Γ）。
    """
    from collections import defaultdict
    days = defaultdict(lambda: {"income": 0.0, "spend": 0.0, "net": 0.0,
                                "income_n": 0, "spend_n": 0,
                                "em": 0.0, "mint": 0.0, "mint_n": 0, "em_n": 0,
                                "big": []})
    for a in acts:
        if sn is not None:
            try:
                if int(a.get("netuid")) != int(sn):
                    continue
            except (TypeError, ValueError):
                continue
        day = _day_key(a)
        if not day:
            continue
        cell = days[day]
        et = _ev_type(a)
        g = g_rao(a.get("gamma"))
        if et in _INCOME_TYPES:
            cell["income"] += g
            cell["income_n"] += 1
            if et == "emission_mint":
                cell["em"] += g
                cell["em_n"] += 1
            elif et == "mint":
                cell["mint"] += g
                cell["mint_n"] += 1
        elif et in _SPEND_TYPES:
            cell["spend"] += g
            cell["spend_n"] += 1
        # 其它类型（burn 等）不计入收支，但保留在流水展示里
        if g >= big_g:
            cell["big"].append((g, et or "未知",
                                short_addr(a.get("hotkey") or a.get("coldkey")
                                           or a.get("spender"))))
    for cell in days.values():
        cell["net"] = cell["income"] - cell["spend"]
        cell["big"].sort(key=lambda x: x[0], reverse=True)
    return dict(sorted(days.items(), reverse=True))


def _pct_change(cur, prev):
    """环比涨跌幅百分比。prev<=0 时无法计算，返回 None（不臆造 0% 或 100%）。"""
    if prev is None or cur is None:
        return None
    if prev <= 0:
        return None
    return (cur - prev) / prev * 100.0


def _chg_str(v):
    """涨跌幅渲染：正数加 +，None 显示「—」。"""
    if v is None:
        return "—（上期为 0，无法计算）"
    return "%+.1f%%" % v


def _chg_short(v):
    """表格里的紧凑涨跌幅：+12.3% / -5.4% / —。"""
    if v is None:
        return "—"
    return "%+.1f%%" % v


def _ntile(pos, n):
    """把排名位次翻译成人话分位描述。pos 从 1 开始。"""
    if n <= 0:
        return "—"
    frac = pos / float(n)
    if pos == 1:
        return "第 1 名（榜首）"
    if frac <= 0.05:
        return "前 5%"
    if frac <= 0.10:
        return "前 10%"
    if frac <= 0.25:
        return "前 25%（靠前）"
    if frac <= 0.50:
        return "前 50%（中上）"
    if frac <= 0.75:
        return "中下（50%~75%）"
    return "后 25%"


def _rank_of(rows, sn, key):
    """在已开通子网里按 key（rao 数值）降序求该子网的排名，返回 (pos, n, val, sorted_list)。

    只统计 gamma_enabled 的子网——未开通的花费恒为 0，混进来会把排名虚高。
    """
    items = []
    for d in rows:
        if not d.get("gamma_enabled"):
            continue
        try:
            nid = int(d.get("netuid"))
        except (TypeError, ValueError):
            continue
        items.append((nid, g_rao(d.get(key))))
    items.sort(key=lambda x: x[1], reverse=True)
    n = len(items)
    pos = None
    val = 0.0
    for i, (nid, v) in enumerate(items, 1):
        if nid == int(sn):
            pos, val = i, v
            break
    return pos, n, val, items


def cross_section_block(sub_rows, sn, daily=None):
    """单子网横向对比：排名 + 分位 + 与头部/中位数/近邻的倍数关系。

    数据全部来自已取到的 `subnets` 端点（143 行 1 页），**不额外发请求**，
    因此不受 taostats 限流影响。返回可直接拼进报告的文本行列表。
    """
    sn = int(sn)
    enabled = [d for d in sub_rows if d.get("gamma_enabled")]
    if not enabled:
        return ["【四、全网横向对比】", "（当前无已开通 Gamma 的子网，无法对比）", ""]
    L = ["【四、全网横向对比】（口径：已开通 Gamma 的 %d 个子网，按各项降序）" % len(enabled)]

    def line_for(label, key, fmtfn, unit):
        pos, n, val, items = _rank_of(sub_rows, sn, key)
        if not pos:
            return "· %s：该子网未开通 Gamma，不参与排名" % label
        s = "· %s：%s %s ｜ 第 %d / %d 名（%s）" % (
            label, fmtfn(val), unit, pos, n, _ntile(pos, n))
        # 与榜首 / 中位数对比（只在自身 >0 时有意义）
        top = items[0][1] if items else 0.0
        mid = items[n // 2][1] if n else 0.0
        if val > 0 and top > 0:
            s += "\n    占榜首（SN%d %s）的 %.1f%%" % (
                items[0][0], fmtfn(top), val / top * 100.0)
        elif val <= 0:
            s += "\n    该子网此项为 0，无法与头部比较"
        if val > 0 and mid > 0:
            s += "；是全网中位数（%s）的 %.1f 倍" % (fmtfn(mid), val / mid)
        # 近邻：排在前一名与后一名的差距
        if pos > 1 and pos - 2 < n:
            prev_v = items[pos - 2][1]
            if prev_v > 0:
                s += "\n    距前一名 SN%d（%s）差 %s" % (
                    items[pos - 2][0], fmtfn(prev_v), fmtfn(prev_v - val))
        if pos < n:
            nxt_v = items[pos][1]
            s += "；领先后一名 SN%d（%s）%s" % (items[pos][0], fmtfn(nxt_v), fmtfn(val - nxt_v))
        return s

    L.append(line_for("累计花费", "gamma_spent", lambda v: "%.2f" % v, "Γ"))
    L.append(line_for("累计铸造", "gamma_minted", lambda v: "%.2f" % v, "Γ"))
    L.append(line_for("未花余额", "gamma_outstanding", lambda v: "%.2f" % v, "Γ"))

    # 花费强度：花费/铸造，衡量信用被用掉的程度（不是规模）
    pos, n, val, items = _rank_of(sub_rows, sn, "gamma_spent")
    me = next((d for d in enabled if int(d.get("netuid")) == sn), None)
    if me:
        mi = g_rao(me.get("gamma_minted"))
        sp = g_rao(me.get("gamma_spent"))
        if mi > 0:
            ratio = sp / mi * 100.0
            # 全网同样算一遍用于对比
            ratios = []
            for d in enabled:
                m2 = g_rao(d.get("gamma_minted"))
                if m2 > 0:
                    ratios.append((int(d.get("netuid")), g_rao(d.get("gamma_spent")) / m2 * 100.0))
            ratios.sort(key=lambda x: x[1], reverse=True)
            rpos = next((i for i, (nid, _) in enumerate(ratios, 1) if nid == sn), None)
            med = ratios[len(ratios) // 2][1] if ratios else 0.0
            s = "· 资金使用率（花费/铸造）：%.1f%%" % ratio
            if rpos:
                s += " ｜ 第 %d / %d 名（%s）" % (rpos, len(ratios), _ntile(rpos, len(ratios)))
            if med > 0:
                s += "\n    全网中位数 %.1f%%；本子网%s中位水平" % (
                    med, "高于" if ratio > med else "低于")
            L.append(s)

    # 收入结构分位（有每日数据时才有意义，此处只给规模参照）
    if daily:
        ks = sorted(daily.keys(), reverse=True)
        recent = ks[:7]
        if recent:
            tot = sum(daily[k]["income"] for k in recent)
            # 剔除单笔大额，否则批量结算会把日均拉到失真（SN53 12-19 有 115,286 Γ）
            norm_tot = 0.0
            for k in recent:
                c = daily[k]
                bm = sum(b[0] for b in c.get("big") or [] if b[1] in _INCOME_TYPES)
                norm_tot += max(c["income"] - bm, 0.0)
            s = "· 近 %d 日收入合计：%.2f Γ（日均 %.2f Γ）" % (
                len(recent), tot, tot / len(recent))
            if abs(tot - norm_tot) > 0.01:
                s += "\n    剔除单笔 ≥1,000 Γ 大额后：%.2f Γ（日均 %.2f Γ）——这才是日常业务量" % (
                    norm_tot, norm_tot / len(recent))
                s += "\n    受单笔 %.2f Γ 批量结算影响，含大额口径会严重高估（见第二节告警）" % (tot - norm_tot)
            s += "\n    此为本子网流水实算，非全网分位数据"
            L.append(s)

    # 余额沉淀：挖了但没花掉的钱，反映「开通了却没人用」
    me2 = next((d for d in enabled if int(d.get("netuid")) == sn), None)
    if me2:
        mi2 = g_rao(me2.get("gamma_minted"))
        sp2 = g_rao(me2.get("gamma_spent"))
        if mi2 > 0 and sp2 <= 0:
            L.append("· ⚠️ 余额沉淀：本子网铸造了 %.2f Γ 但**一笔都没花过**——开通了 Gamma "
                     "却没有实际服务消费，属于纯挂账状态" % mi2)

    n_names = len(enabled)
    L.append("")
    L.append("说明：排名仅在有收入/支出的 %d 个已开通子网内比较，未开通子网（花费恒 0）不计入，"
             "否则排名会虚高。天数不同、开通时间不同都会影响累计值，横向对比只看量级位置，"
             "不能直接等同于经营能力。" % n_names)
    L.append("")
    return L


def report_detail(cfg, sn, log=None, now=None, days=7):
    """单子网 Gamma 收支明细：累计 + 每日收支 + 日环比。

    v1.0.10（2026-12-22）：用户指定子网却统计出全网数据的问题修复。
    旧版 `fetch_activity(cfg, "spend")` 没传 netuid，拉的是**全网** spend
    流水（8,217 行 / 42 页），再在本地 `if netuid == sn` 过滤——既慢又必然
    429，而且累计字段本来就来自全网 subnets 行，容易让人误以为是子网数。
    现在改为服务端 netuid 过滤，并补齐「每日收支 + 较前一日涨跌幅」。
    """
    now = now or datetime.datetime.now(_TZ8)
    sn = int(sn)
    rows = fetch_subnets(cfg, log)
    d = next((x for x in rows if int(x.get("netuid") or -1) == sn), None)

    acts = []
    acts_err = ""
    try:
        acts = sn_activity(cfg, sn, log=log)
    except Exception as e:
        acts_err = str(e)[:140]
        _log(log, "SN%d 流水取数失败（累计部分仍展示）：%s" % (sn, acts_err))

    daily = agg_daily(acts, sn)
    days_sorted = sorted(daily.keys(), reverse=True)
    kb = _kb()
    lines = ["🔍 %s · Gamma 收支明细" % sn_name(sn, kb), ""]
    lines.append("统计范围：**仅 SN%d**（服务端 netuid=%d 过滤，不含其它子网）" % (sn, sn))
    lines.append("截至：%s（北京时间）" % now.strftime("%Y-%m-%d %H:%M"))
    lines.append("")

    # ---------- 一、累计收支（来自 subnets 端点预聚合字段）----------
    lines.append("【一、累计收支（自开通至今）】")
    if not d:
        lines.append("⚠️ 未查到该子网的 Gamma 链上状态（可能未开通）。")
    else:
        minted = g_rao(d.get("gamma_minted"))
        spent = g_rao(d.get("gamma_spent"))
        outstanding = g_rao(d.get("gamma_outstanding"))
        burned = g_rao(d.get("alpha_burned_for_gamma"))
        lines.append("开通状态：%s ｜ Gamma 价格：%s" % (
            "✅ 已开通" if d.get("gamma_enabled") else "未开通",
            d.get("gamma_price")))
        lines.append("铸造（收入）：%s Γ" % fmt_g(d.get("gamma_minted")))
        lines.append("花费（支出）：%s Γ" % fmt_g(d.get("gamma_spent")))
        lines.append("未花余额　：%s Γ" % fmt_g(d.get("gamma_outstanding")))
        lines.append("烧 alpha　：%s α" % fmt_g(d.get("alpha_burned_for_gamma")))
        if minted > 0:
            lines.append("资金使用率：%.1f%%（已花 / 已铸造）" % (spent / minted * 100.0))
        lines.append("笔数：铸造 %s ｜ 花费 %s ｜ deposit %s" % (
            d.get("mint_count"), d.get("spend_count"), d.get("deposit_count")))
        shares = d.get("gamma_emission_shares") or []
        if shares:
            lines.append("emission 对外分配：")
            for s in shares:
                lines.append("- → SN%s %s（机制 2，另算）" % (
                    s.get("target_netuid"), format(share_pct(s.get("share")), ".1f") + "%"))
    lines.append("")

    # ---------- 二、每日收支 + 日环比 ----------
    lines.append("【二、每日收支与环比（北京时间自然日，近 %d 天）】" % days)
    lines.append("口径：收入 = 客户充值 mint + 跨网 emission；支出 = 花费 spend")
    if acts_err:
        lines.append("⚠️ 流水取数失败，本节无法生成：%s" % acts_err)
        lines.append("   （累计数据仍有效，来自 subnets 端点；稍后重发即可）")
    elif not daily:
        lines.append("（该子网近期无流水记录）")
    else:
        lines.append("")
        lines.append("日期　　　｜收入Γ ｜支出Γ ｜净额Γ ｜收入环比｜支出环比")
        for i, day in enumerate(days_sorted[:days]):
            c = daily[day]
            prev = daily[days_sorted[i + 1]] if i + 1 < len(days_sorted) else None
            inc_chg = _pct_change(c["income"], prev["income"]) if prev else None
            sp_chg = _pct_change(c["spend"], prev["spend"]) if prev else None
            lines.append("%s｜%7.2f｜%7.2f｜%+7.2f｜%7s｜%7s" % (
                day, c["income"], c["spend"], c["net"],
                _chg_short(inc_chg) if prev else "—",
                _chg_short(sp_chg) if prev else "—"))
        # 收入构成拆分：mint（客户真金白银）vs emission（跨网折算）
        lines.append("")
        lines.append("收入构成拆分（避免单笔大额盖住日常形态）：")
        for day in days_sorted[:days]:
            c = daily[day]
            lines.append("- %s：客户充值 %.2f Γ（%d 笔）｜ 跨网 emission %.2f Γ（%d 笔）" % (
                day, c["mint"], c["mint_n"], c["em"], c["em_n"]))
        # 异常大额单笔提示
        bigs = [(day, b) for day in days_sorted[:days] for b in daily[day]["big"]]
        if bigs:
            lines.append("")
            lines.append("⚠️ 期间存在单笔 ≥1,000 Γ 的大额流水（会主导当日数字）：")
            for day, (g, et, who) in bigs[:5]:
                lines.append("- %s：%s %.2f Γ（%s）" % (day, et, g, who))
            lines.append("  这类单笔多为批量铸造/结算，看不代表日常业务量。")
        # 今日 vs 昨日单独点明（用户最关心这一句）
        if days_sorted:
            today_k = days_sorted[0]
            c0 = daily[today_k]
            if len(days_sorted) >= 2:
                y_k = days_sorted[1]
                c1 = daily[y_k]
                lines.append("")
                lines.append("📈 最新一日（%s）对比前一日（%s）：" % (today_k, y_k))
                lines.append("  收入 %.2f Γ（%s）｜ 支出 %.2f Γ（%s）｜ 净额 %+.2f Γ（%+.2f）" % (
                    c0["income"], _chg_str(_pct_change(c0["income"], c1["income"])),
                    c0["spend"], _chg_str(_pct_change(c0["spend"], c1["spend"])),
                    c0["net"], c0["net"] - c1["net"]))
                lines.append("  客户充值：本日 %.2f Γ（%s）｜ 前日 %.2f Γ" % (
                    c0["mint"], _chg_str(_pct_change(c0["mint"], c1["mint"])), c1["mint"]))
                lines.append("  跨网emission：本日 %.2f Γ（%s）｜ 前日 %.2f Γ" % (
                    c0["em"], _chg_str(_pct_change(c0["em"], c1["em"])), c1["em"]))
            else:
                lines.append("")
                lines.append("📈 最新一日（%s）：收入 %.2f Γ ｜ 支出 %.2f Γ ｜ 净额 %+.2f Γ" % (
                    today_k, c0["income"], c0["spend"], c0["net"]))
                lines.append("  （前一日无流水，无法计算环比）")

            # 常态（剔除 ≥big_g 大额单笔）环比：把批量结算剔掉，才看得清日常趋势
            if bigs:
                norm = {}
                for day in days_sorted[:days]:
                    c = daily[day]
                    # 大额 mint/spend 按类型从对应口径里扣掉
                    bm = sum(b[0] for b in c["big"] if b[1] in _INCOME_TYPES)
                    bs = sum(b[0] for b in c["big"] if b[1] in _SPEND_TYPES)
                    ni = max(c["income"] - bm, 0.0)
                    ns = max(c["spend"] - bs, 0.0)
                    norm[day] = (ni, ns)
                nk = [d for d in days_sorted[:days] if d in norm]
                if len(nk) >= 2:
                    ni0, ns0 = norm[nk[0]]
                    ni1, ns1 = norm[nk[1]]
                    lines.append("")
                    lines.append("🔍 剔除单笔大额后（常态业务量）%s vs %s：" % (nk[0], nk[1]))
                    lines.append("  收入 %.2f Γ（%s）｜ 支出 %.2f Γ（%s）" % (
                        ni0, _chg_str(_pct_change(ni0, ni1)),
                        ns0, _chg_str(_pct_change(ns0, ns1))))
                    lines.append("  说明：大额单笔多为同地址批量铸造+消费（内部结算），")
                    lines.append("        它会把环比百分比放大到失真，常态口径更能反映真实趋势。")
    lines.append("")

    # ---------- 四、全网横向对比 ----------
    lines.extend(cross_section_block(rows, sn, daily=daily))

    # ---------- 三、最近流水 ----------
    mine = [a for a in acts if str(a.get("netuid")) == str(sn)]
    mine.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    lines.append("【五、最近流水（本子网，最多 10 条）】")
    if not mine:
        lines.append("（近期无流水记录）")
    for a in mine[:10]:
        et = _ev_type(a)
        tag = {"mint": "充值", "spend": "花费", "emission_mint": "跨网emission",
               "burn": "销毁"}.get(et, et or "未知")
        src = a.get("source_netuid")
        extra = (" ← SN%s" % src) if src not in (None, "", sn) else ""
        lines.append("- %s ｜ %s %s Γ%s ｜ %s" % (
            (a.get("timestamp") or "")[:16].replace("T", " "),
            tag, fmt_g(a.get("gamma")), extra,
            short_addr(a.get("hotkey") or a.get("coldkey") or a.get("spender"))))
    lines.append("")

    lines.append("📝 口径说明：")
    lines.append("· 收入 = mint（客户充值）+ emission_mint（其它子网 emission 买本子网服务）")
    lines.append("· 支出 = spend（消耗 Γ 调用本子网服务）；净额 = 收入 − 支出")
    lines.append("· 累计四字段取自 subnets 端点预聚合值；每日流水按北京时间自然日归集")
    lines.append("· 取数失败 ≠ 没有流水，失败时本节标注原因而不填 0")

    title = "🔍 SN%d Gamma 收支 · %s" % (sn, now.strftime("%Y-%m-%d"))
    return {"ok": True, "title": title, "digest": "\n".join(lines),
            "kind": "detail", "sn": sn, "daily": daily}


# ---------------------------------------------------------------------------
# 机制 2：跨子网支付（源子网 emission → 目标子网 Gamma）
# ---------------------------------------------------------------------------
def _cross_header(label):
    return ["🔁 Gamma 跨子网支付 · %s" % label, "",
            "机制：子网 owner 把本子网 emission 换成目标子网的 Gamma 买服务（runtime v490），"
            "不是子网间转账、也不是子网收入。", ""]


def _cross_config_block(cfg_rows, sn=None):
    """配置比例表（承诺上限）。sn 非 None 时只看该源子网。"""
    lines = ["【配置比例】（gamma_emission_shares，承诺上限，非实际付款）",
             "源子网 → 目标子网 | 配置比例"]
    cfgs = emission_share_config(cfg_rows)
    if sn is not None:
        cfgs = [c for c in cfgs if c[0] == int(sn)]
    if not cfgs:
        lines.append("（当前无跨子网 emission 配置）")
    for src, tgt, pct in cfgs[:20]:
        lines.append("%s → %s | %.1f%%" % (sn_name(src), sn_name(tgt), pct))
    lines.append("")
    return lines


def _cross_flow_block(agg, sn=None, sn_as=None):
    """实际流水表。sn_as='src' 按源筛，'tgt' 按目标筛，None 全量。

    返回 (表格行列表, items)，调用方需把表格行并入报告 lines。
    """
    lines = ["【实际支付流水】（emission_mint，源子网 emission 换目标子网 Γ）",
             "源子网 → 目标子网 | 铸造Γ | 美元 | 卖出α | 笔数 | 最近"]
    items = sorted(agg.items(), key=lambda kv: kv[1]["usd"], reverse=True)
    if sn_as in ("src", "tgt"):
        idx = 0 if sn_as == "src" else 1
        items = [kv for kv in items if kv[0][idx] == int(sn)]
    if not items:
        lines.append("（区间内无跨子网支付流水）")
    for (src, tgt), c in items[:20]:
        last = c["last"][:16].replace("T", " ") if c["last"] else "—"
        lines.append("%s → %s | %s | $%s | %s | %d | %s" % (
            sn_name(src), sn_name(tgt), format(c["gamma"], ",.2f"),
            format(c["usd"], ",.2f"), format(c["alpha"], ",.2f"), c["cnt"], last))
    lines.append("")
    return lines, items


def report_cross(cfg, log=None, now=None):
    """跨子网支付总览：配置表 + 实际流水 + 解读（累计口径）。"""
    now = now or datetime.datetime.now(_TZ8)
    cfg_rows = fetch_subnets(cfg, log)
    flows = fetch_emission_mint(cfg, log=log)
    agg = agg_emission(flows)
    lines = _cross_header("累计总览 · %s（北京时间，链上数据）" % now.strftime("%Y-%m-%d %H:%M"))
    lines += _cross_config_block(cfg_rows)
    flow_lines, items = _cross_flow_block(agg)
    lines += flow_lines

    tot_usd = sum(c["usd"] for c in agg.values())
    tot_gamma = sum(c["gamma"] for c in agg.values())
    tot_alpha = sum(c["alpha"] for c in agg.values())
    tot_cnt = sum(c["cnt"] for c in agg.values())
    lines.append("全网合计：跨子网支付 %d 笔 ｜ 铸造 %s Γ ｜ 美元 $%s ｜ 卖出源子网 α %s" % (
        tot_cnt, format(tot_gamma, ",.2f"), format(tot_usd, ",.2f"), format(tot_alpha, ",.2f")))
    lines.append("")
    lines.append("📝 解读：共 %d 条子网间支付流，累计 $%s；%s。" % (
        len(agg), format(tot_usd, ",.2f"),
        ("付款最多的是 %s → %s（$%s）" % (
            sn_name(items[0][0][0]), sn_name(items[0][0][1]),
            format(items[0][1]["usd"], ",.2f"))) if items else "本期无实际付款"))
    lines.append("      「配置比例」是承诺上限、「实际流水」是真金白银兑换额，两者分开看；")
    lines.append("      方向是源子网花钱买目标子网的服务信用，不推断子网动机、不给投资建议。")
    title = "🔁 Gamma 跨子网支付总览 · %s" % now.strftime("%Y-%m-%d")
    return {"ok": True, "title": title, "digest": "\n".join(lines),
            "kind": "cross", "count": len(agg), "pairs": [list(k) for k in agg]}


def report_cross_period(cfg, scope, log=None, now=None, sn=None):
    """跨子网周/月统计。sn 非 None 时只统计该源子网。"""
    now = now or datetime.datetime.now(_TZ8)
    ts0, ts1, label = period_bounds(scope, now)
    flows = fetch_emission_mint(cfg, ts0, ts1, log)
    agg = agg_emission(flows)
    cfg_rows = fetch_subnets(cfg, log)
    title_scope = "周" if scope == "week" else "月"
    scope_txt = ("源子网 %s" % sn_name(int(sn))) if sn is not None else "全网"
    lines = _cross_header("%s统计 · %s · %s" % (title_scope, label, scope_txt))
    lines += _cross_config_block(cfg_rows, sn=sn)
    flow_lines, items = _cross_flow_block(agg, sn=sn, sn_as="src" if sn is not None else None)
    lines += flow_lines

    tot_usd = sum(c["usd"] for _, c in items)      # 按筛选后的 items 算，指定源子网时与表格一致
    tot_gamma = sum(c["gamma"] for _, c in items)
    tot_cnt = sum(c["cnt"] for _, c in items)
    lines.append("本期合计（%s）：跨子网支付 %d 笔 ｜ 铸造 %s Γ ｜ 美元 $%s" % (
        scope_txt, tot_cnt, format(tot_gamma, ",.2f"), format(tot_usd, ",.2f")))
    lines.append("")
    lines.append("📝 解读：本期跨子网支付 $%s，%s。" % (
        format(tot_usd, ",.2f"),
        ("最大流向 %s → %s（$%s）" % (
            sn_name(items[0][0][0]), sn_name(items[0][0][1]),
            format(items[0][1]["usd"], ",.2f"))) if items else "本期无跨子网支付"))
    lines.append("      数字取自本期链上流水（北京时间自然%s），付款方为源子网、不推断动机。" % title_scope)
    title = "🔁 Gamma 跨子网%s统计 · %s" % (title_scope, now.strftime("%Y-%m-%d"))
    return {"ok": True, "title": title, "digest": "\n".join(lines),
            "kind": "cross" + title_scope, "usd": tot_usd, "count": len(agg)}


def report_cross_detail(cfg, sn, log=None, now=None):
    """指定源子网的跨子网支付明细（累计流水 + 配置）。"""
    now = now or datetime.datetime.now(_TZ8)
    cfg_rows = fetch_subnets(cfg, log)
    flows = fetch_emission_mint(cfg, log=log)
    agg = agg_emission(flows)
    lines = _cross_header("源子网 %s 明细 · %s" % (sn_name(int(sn)), now.strftime("%Y-%m-%d %H:%M")))
    lines += _cross_config_block(cfg_rows, sn=sn)
    flow_lines, items = _cross_flow_block(agg, sn=sn, sn_as="src")
    lines += flow_lines

    tot_usd = sum(c["usd"] for _, c in items)
    tot_gamma = sum(c["gamma"] for _, c in items)
    lines.append("该源子网合计：向 %d 个目标子网支付 ｜ 铸造 %s Γ ｜ 美元 $%s" % (
        len(items), format(tot_gamma, ",.2f"), format(tot_usd, ",.2f")))
    lines.append("")
    lines.append("📝 解读：%s 累计用 emission 换得 $%s 目标子网服务信用；"
                 "不推断动机、不给投资建议。" % (sn_name(int(sn)), format(tot_usd, ",.2f")))
    title = "🔁 Gamma 跨子网明细 · 源 %s · %s" % (sn_name(int(sn)), now.strftime("%Y-%m-%d"))
    return {"ok": True, "title": title, "digest": "\n".join(lines),
            "kind": "crossdetail", "sn": int(sn), "usd": tot_usd}


def run_gamma(cfg, action="list", sn=None, log=None, push=True, now=None):
    """主入口。action: list/snapshot/week/month/detail/cross/crossweek/crossmonth/
    crossdetail。返回报告 dict。"""
    P._CFG = cfg
    action = (action or "list").lower()
    try:
        if action == "list":
            res = report_list(cfg, log, now)
        elif action == "snapshot":
            res = report_snapshot(cfg, log, now)
        elif action in ("week", "month"):
            res = report_period(cfg, action, log, now)
        elif action == "detail":
            if sn is None:
                raise RuntimeError("单子网明细需要指定 SN 编号")
            res = report_detail(cfg, sn, log, now)
        elif action == "cross":
            # 指定源子网时给该子网的跨子网明细，否则给全网总览
            res = report_cross_detail(cfg, sn, log, now) if sn is not None else report_cross(cfg, log, now)
        elif action in ("crossweek", "crossmonth"):
            res = report_cross_period(cfg, "week" if action == "crossweek" else "month",
                                      log, now, sn=sn)
        elif action == "crossdetail":
            if sn is None:
                raise RuntimeError("跨子网源子网明细需要指定 SN 编号")
            res = report_cross_detail(cfg, sn, log, now)
        else:
            raise RuntimeError("未知 Gamma 查询类型：%s" % action)
    except Exception as e:
        _log(log, "Gamma 情报查询失败：%s" % e)
        return {"ok": False, "error": str(e), "title": "⚠️ Gamma 情报查询失败",
                "digest": "Gamma 情报查询失败：%s\n请检查 taostats_api_key 与网络代理后重试。" % e,
                "kind": action}

    if push:
        try:
            P.push_feishu(cfg, res["title"], res["digest"])
        except Exception as e:
            _log(log, "Gamma 飞书推送失败（不影响 TG）：%s" % e)
        try:
            P.push_telegram(cfg, res["title"], res["digest"])
        except Exception as e:
            _log(log, "Gamma TG 推送失败：%s" % e)
    return res
