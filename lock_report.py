# -*- coding: utf-8 -*-
"""指定子网锁仓明细查询 v1.30.80（TG /锁仓 子网编号，pipeline mode lock_report）。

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

owner 锁仓比例（v1.30.80，用户 12-23 要求）
------------------------------------------
  新增口径：owner 锁仓占 owner 在该子网**全部 alpha 持仓**的比例，用来回答
  「owner 到底把多少家底押在这条子网上、还剩多少弹药」。

  两个数据源必须同时看，各自都不是「总持仓」：
    A) conviction 表里的锁仓行 amount_locked —— 只覆盖「治理权锁仓」这一种锁。
       实测 SN53 owner 锁了 19.26 万 α，但 alpha/leaderboard 给的 locked_alpha
       是 0：taostats 的 locked_alpha 不含治理锁，两者是**不同口径**，不能互相替代。
    B) /v1/alpha/leaderboard 的 balance（该 coldkey 在该子网全部 alpha）与
       locked_alpha（其中被协议锁住的部分，如借贷抵押）。

  故：owner 在该子网的 alpha 总量 = max(治理锁仓合计, balance)；
  总锁仓 = 治理锁仓合计 + max(0, locked_alpha − 治理锁仓合计)（防重复计算）。
  balance < 治理锁仓合计时，取锁仓合计并在报告里注明「两源不一致」。

  取数（cost 控制）：entry = leaderboard?coldkey=<owner>&netuid=<SN>（单行，精确）；
  总量 = 按 subnet_rank 升序翻页，命中 owner 后按 (coldkey, hotkey) 去重累加。
  实测单页上限 200 行、同一快照区块内翻页稳定（无跨页重复/遗漏），
  并发 3 + 轻微 jitter，9/10 页首轮成功，剩余靠 _api_get 自带重试兜底。
  背面成本（一次 SN53 约 19 页）只在 /锁仓 这种点对点查询里付，不进定时任务。

文案全部 f-string 拼接，规避 %-格式化下百分号未转义抛 ValueError 的坑（规则 v1.77）。
"""

import datetime
import json
import math
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor

import challenge_intel as C
import gamma_intel as G
import pipeline as P
import taostats_keys as TK

_TZ8 = datetime.timezone(datetime.timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
SUBNETS_JSON = os.path.join(HERE, "subnets.json")

_TAU_DAYS = C._TAU_DAYS          # ≈43.28 天
_GATE = C._GATE                  # 0.18
_BLOCK_SECONDS = C._BLOCK_SECONDS
_MAX_ROWS = 40                   # 单子网最多列多少行锁仓（防报告过长被 TG 截断）

# ---- owner 锁仓比例（v1.30.80）----
_LB_PATH = "/v1/alpha/leaderboard"
_LB_PAGE = 200                   # 实测单页上限 200（传 500 也只回 200）
_LB_WORKERS = 3                  # 并发翻页数；实测 3 路下 9/10 页首轮成功
_LB_MAX_PAGES = 250              # 硬上限（200×250=5 万行），防失控
_LB_PAGE_GAP_SEC = 0.5           # 同一批内每页随机错开 0~0.5s，降低撞限流概率
_LB_SCAN_FAIL_RATIO = 0.4        # 连续失败页占比超此值即熔断（v1.30.81，见 _lb_scan）
_LB_SCAN_FAIL_MIN = 4            # 熔断最少要连续失败多少页，避免偶发两页就放弃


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


def _rao(v):
    """leaderboard 的 balance/locked_alpha 是 RAO 整数串（1 α = 1e9 RAO）。"""
    try:
        return float(v) / 1e9
    except (TypeError, ValueError):
        return 0.0


def _lb_page(cfg, sn, page, log=None):
    """取 leaderboard 单页；失败返回 None（不抛，交给上层标记不完整）。

    这里传 `_fast=True`：翻页场景要的是「撞中限流窗口」，而非长退避。
    默认退避是 2/4/8/16s 共 4 次（单页最坏 30s），整表十几页时会让一次
    限流把 /锁仓 拖到一两分钟；快速模式 8 次 × 1.5s 更贴合滑动窗口。
    """
    time.sleep(random.uniform(0, _LB_PAGE_GAP_SEC))   # jitter：并发时错开请求相位
    try:
        obj = G._api_get(cfg, _LB_PATH, {"netuid": sn, "limit": _LB_PAGE, "page": page},
                         log, _fast=True)
    except Exception as e:
        if log:
            log("锁仓比例：alpha/leaderboard 第 %s 页取数失败（%s）" % (page, str(e)[:120]))
        return None
    return obj


def _lb_holder(cfg, sn, coldkey, log=None):
    """直达查询「该 coldkey 在该子网」的持仓行（服务端精确过滤，1 次请求）。

    v1.30.81：这里改用**耐性重试**（默认 2/4/8/16s 退避，最多 4 次）。
    旧版用 `_fast=True`（8×1.5s），一旦撞上限流窗口 12 秒就放弃，然后退化
    成整表扫描——SN4 实测退化成 37 页扫描、17 页失败，比例根本不可用。
    直达只要 1 次成功即可，值得等；整表扫描才需要快进快出。
    """
    if not coldkey:
        return None
    try:
        obj = G._api_get(cfg, _LB_PATH,
                         {"coldkey": coldkey, "netuid": sn, "limit": _LB_PAGE, "page": 1},
                         log)
    except Exception as e:
        if log:
            log("锁仓比例：直达查询持仓失败（%s）" % str(e)[:120])
        return None
    # 服务端过滤实测生效（SN53 单查只回 1 行匹配该 coldkey）；
    # 但仍按字段二次核对，防接口忽略参数时误把榜首当 owner。
    for r in (obj.get("data") or []):
        if (r.get("coldkey") or "").strip() == coldkey and C._num(r.get("netuid")) == sn:
            return r
    return None


def _lb_scan(cfg, sn, target, total_items=0, log=None):
    """从榜首往下翻页，累加 target coldkey 在该子网的全部持仓行。

    返回 dict：
      ok       是否完整扫完（翻页中途失败 → False，比例只能当参考）
      bal      该 coldkey 全部 alpha 持仓合计
      locked   locked_alpha 合计（taostats 口径的协议锁，不含治理锁）
      rows     命中的持仓行数
      pages    实际翻了多少页
      scanned  实际扫到的行数 / 总行数（覆盖率）
    """
    target = (target or "").strip()
    res = {"ok": False, "bal": 0.0, "locked": 0.0, "rows": 0, "pages": 0,
           "scanned": 0, "total": int(total_items or 0), "err": ""}
    if not target:
        res["err"] = "没有 owner 地址，无法扫描"
        return res

    pages = int(math.ceil(res["total"] / float(_LB_PAGE))) if res["total"] else 1
    pages = max(1, min(pages, _LB_MAX_PAGES))
    seen = set()

    def _accum(rows):
        for r in rows:
            if (r.get("coldkey") or "").strip() != target:
                continue
            k = (r.get("coldkey"), r.get("hotkey"), r.get("netuid"))
            if k in seen:
                continue
            seen.add(k)
            res["bal"] += _rao(r.get("balance"))
            res["locked"] += _rao(r.get("locked_alpha"))
            res["rows"] += 1

    failed = 0
    streak = 0                       # 连续失败页数（保留用于日志/诊断）
    broken = ""                      # 熔断原因
    chunk = _LB_WORKERS * 2
    # 必须用 while 而不是 range：total 是在第一页回来后才确定的，
    # range 在进入循环时就把终点固化了，会导致只扫 1 页（静默漏算）。
    start = 1
    while start <= pages:
        # 限流窗口已打满：继续翻只会把同一段 429 再等几十遍，直接收手。
        if TK.cooling():
            broken = "taostats 限流（冷却中，已提前停止）"
            if log:
                log("锁仓比例：taostats 限流中，停止扫描（已翻 %d 页，后续 %d 页未取）"
                    % (res["pages"], max(0, pages - res["pages"])))
            break
        batch = list(range(start, min(start + chunk, pages + 1)))
        start = batch[-1] + 1
        try:
            with ThreadPoolExecutor(max_workers=_LB_WORKERS) as ex:
                # 并发 N 路时把节流间隔放大 N 倍：总吞吐仍等于单 key 的匀速上限，
                # 否则三路同时排队后再同时发送，等于把间隔压缩成 1/3。
                objs = list(ex.map(lambda p: (TK.throttle(_LB_WORKERS),
                                             _lb_page(cfg, sn, p, log))[1], batch))
        except Exception as e:                      # 线程池本身异常也不能拖垮整份报告
            if log:
                log("锁仓比例：翻页线程异常（%s）" % str(e)[:120])
            objs = [None] * len(batch)
        for p, obj in zip(batch, objs):
            res["pages"] += 1
            if obj is None:
                failed += 1
                streak += 1
                continue
            rows = obj.get("data") or []
            res["scanned"] += len(rows)
            _accum(rows)
            streak = 0
            # 首轮从响应里补 total：调用方没传 total 时，若不补就只会翻 1 页，
            # 静默漏掉后面十几万行（分子偏小、比例偏低），比报错更危险。
            if not res["total"]:
                try:
                    res["total"] = int((obj.get("pagination") or {}).get("total_items") or 0)
                except (TypeError, ValueError):
                    res["total"] = 0
                if res["total"]:
                    pages = min(max(1, int(math.ceil(res["total"] / float(_LB_PAGE)))),
                                _LB_MAX_PAGES)
            if not rows:                            # 空页 = 已到末尾
                pages = min(pages, p)
                break
        # 熔断（v1.30.81 引入，v1.30.82 修正判据）：失败过多就尽早收手，
        # 别把 37 页全翻完再交出覆盖率 55% 的假数字。
        # ⚠️ 判据必须是**累计失败占比**，不能是「连续失败」：并发 3 路时成功页
        # 会夹在失败页中间把 streak 归零，实测 37 页里 17 页失败却一次都没熔断，
        # 白跑 3 分多钟。累计占比对交错的失败是稳的。
        if failed >= _LB_SCAN_FAIL_MIN and failed / float(res["pages"]) >= _LB_SCAN_FAIL_RATIO:
            broken = "失败占比 %d/%d 页超阈值" % (failed, res["pages"])
            if log:
                log("锁仓比例：已翻 %d 页其中 %d 页失败，超出阈值，停止扫描（剩余 %d 页未取）"
                    % (res["pages"], failed, max(0, pages - res["pages"])))
            break
    res["ok"] = (failed == 0)
    if failed:
        res["err"] = ("%s（共 %d 页失败）" % (broken, failed)) if broken else "%d 页取数失败" % failed
    elif broken:
        res["err"] = broken
    if log:
        log("锁仓比例：扫描 %s 页 / 命中 %s 行 / 覆盖 %s/%s 行%s"
            % (res["pages"], res["rows"], res["scanned"], res["total"] or "?",
               "" if res["ok"] else "（不完整：%s）" % res["err"]))
    return res


def owner_lock_ratio(cfg, sn, owner_ck, gov_locked, log=None, scan=True):
    """算 owner 锁仓占 owner 在该子网全部 alpha 的比例（v1.30.80）。

    取数顺序（先便宜后昂贵，任一环足够即停）：
      ① 直达 leaderboard?coldkey=&netuid=（1 次）→ 命中即得该地址全部持仓行，
         不必整表扫描。实测 SN53 此路返回的就是 owner 唯一的持仓行。
      ② ①失败/未命中且 scan=True → 整表按 subnet_rank 逐页扫，
         按 (coldkey,hotkey) 去重累加（应对同一 coldkey 持多 hotkey 的情况）。
      ③ 全失败 → ratio=None，报告写「未获取」，不用锁仓量冒充持仓。

    gov_locked = conviction 表里 owner 侧治理锁仓合计（α）。
    返回 dict（ratio 为 None 表示数据不足、不估算）：
      ratio            锁仓 / 全部持仓（0~1）
      total            该 coldkey 在该子网的 alpha 总量
      locked           锁仓合计（治理锁 + 协议锁，已去重）
      gov              治理锁仓（来自 conviction 表）
      proto            taostats 口径 locked_alpha（不含治理锁）
      balance          该 coldkey 全部 alpha 持仓
      free             未锁部分
      src_ok           取数完整（否则 ratio 仅参考）
      note             口径/异常说明（空串=正常）
    """
    out = {"ratio": None, "total": 0.0, "locked": float(gov_locked or 0.0),
           "gov": float(gov_locked or 0.0), "proto": 0.0, "balance": 0.0,
           "free": 0.0, "rows": 0, "scanned": 0, "total_items": 0,
           "src_ok": False, "note": ""}
    if not owner_ck:
        out["note"] = "未取到 owner 冷钱包地址"
        return out

    hit = _lb_holder(cfg, sn, owner_ck, log)
    if hit is not None:
        out["balance"] = _rao(hit.get("balance"))
        out["proto"] = _rao(hit.get("locked_alpha"))
        out["rows"] = 1
        out["src_ok"] = True
        if log:
            log("锁仓比例：直达查询命中 owner 持仓行（balance %.0f α）" % out["balance"])
    elif not scan:
        out["note"] = "该 coldkey 在 alpha/leaderboard 无持仓记录"
        return out
    else:
        scan_res = _lb_scan(cfg, sn, owner_ck, 0, log)
        # 第一页就挂 = 限流，不是「没持仓」；再扫一遍只会重复等退避。
        if not scan_res["rows"] and not scan_res["ok"]:
            out["note"] = ("alpha/leaderboard 取数失败（多为 taostats 限流），"
                           "本次未取得持仓总量")
            return out
        if scan_res["rows"]:
            out["balance"] = max(out["balance"], scan_res["bal"])
            out["proto"] = max(out["proto"], scan_res["locked"])
            out["rows"] = max(out["rows"], scan_res["rows"])
            out["scanned"] = scan_res["scanned"]
            out["total_items"] = scan_res["total"]
            out["src_ok"] = bool(scan_res["ok"])
            if not scan_res["ok"]:
                out["note"] = ("总量扫描不完整（%s），比例为下限参考"
                               % (scan_res["err"] or "未知原因"))
        # 未命中时不开 src_ok：由下方统一判定「拿不到持仓总量 → 不算比例」

    gov = out["gov"]
    bal = out["balance"]
    proto = out["proto"]
    if not bal:
        # 一行都没查到 ≠ 锁仓占比 100%：拿锁仓量当分母必然算出 100%，
        # 而查不到恰恰说明它可能根本不在这个子网，结论正好反了，宁可不给比例。
        if not out["note"]:
            out["note"] = "未取得 owner 在该子网的 alpha 持仓，无法计算比例"
        return out
    # 总量取两源的较大值：conviction 的治理锁不一定计入 leaderboard 的 balance
    out["total"] = max(bal, gov)
    # 总锁仓去重：taostats 的 locked_alpha 与治理锁是不同口径，重叠部分不重复加。
    # 括号必须保留：`a + max(...) × if…` 的隐式拼接会让 + 与条件表达式错绑。
    extra = max(0.0, proto - gov)
    out["locked"] = (gov + extra)
    out["free"] = max(0.0, out["total"] - out["locked"])
    if bal + 1e-9 < gov:
        out["note"] = (out["note"] + "；" if out["note"] else "") + \
            "两源不一致：治理锁仓高于 leaderboard 持仓，按锁仓合计计总量"
    if out["total"] > 0:
        out["ratio"] = min(1.0, out["locked"] / out["total"])
    return out


def owner_lock_ranking(cfg, sn, log=None):
    """全网「项目方（owner）锁仓」横向排名（v1.30.82）。

    用户需求：不只看本子网 owner 锁了多少，还要知道它在全网排第几。

    口径（三个关键取舍，都写进报告说明，避免误读）：
      ① **排名主口径用 amount_tao，不用 α**。各子网 α 价格差几倍，100 万 α 在
         便宜子网可能只值 1 万 TAO，直接比 α 是关公战秦琼。`amount_tao` 是
         链上锁仓对应的 TAO 值，跨子网可加、可比。
      ② **owner 侧 = 治理锁 + 协议锁 + 绑定在 owner hotkey 上的锁**，与
         `collect()` 的 `owner_side` 判定完全一致（is_owner_hotkey /
         is_owner_coldkey / coldkey==owner / hotkey==owner hotkey），保证
         「本子网数字」和「排名里的本子网数字」对得上。
      ③ **分母占比 = owner 锁仓 ÷ 该子网全部锁仓（owner + 第三方）**，衡量
         「这条子网的控制权有几成押在项目方自己手里」。owner 锁仓为 0 的子网
         不排名（没锁就没得排）。

    取数成本：conviction 约 3 页、metrics 1 页、pools 1 页，约 5 次请求。
    返回 dict；取数失败抛 RuntimeError（由调用方降级为「未获取」，不编造名次）。
    """
    log = log or (lambda s: None)
    P._CFG = cfg

    locks = C._rows(cfg, "/v1/subnets/conviction",
                    {"order_by": "conviction", "order_dir": "desc"}, log, required=True)
    mets = C._rows(cfg, "/v1/subnets/metrics", {}, log) or []
    pools = C._rows(cfg, "/v1/subnets/pools", {}, log) or []

    # netuid → (owner_coldkey, owner_hotkey)
    own = {}
    for m in mets:
        try:
            nu = int(m.get("netuid"))
        except (TypeError, ValueError):
            continue
        own[nu] = ((m.get("owner") or "").strip(), (m.get("owner_hotkey") or "").strip())

    agg = {}
    for r in locks:
        try:
            nu = int(r.get("netuid"))
        except (TypeError, ValueError):
            continue
        ck = (r.get("coldkey") or "").strip()
        hk = (r.get("hotkey") or "").strip()
        a = agg.setdefault(nu, {"owner_alpha": 0.0, "owner_tao": 0.0, "owner_conv": 0.0,
                                "own_rows": 0, "third_alpha": 0.0, "third_tao": 0.0,
                                "third_conv": 0.0, "third_rows": 0})
        mass = C._alpha(r.get("amount_locked"))
        tao = C._alpha(r.get("amount_tao"))
        conv = C._alpha(r.get("conviction"))
        o_ck, o_hk = own.get(nu, ("", ""))
        is_owner = bool(
            r.get("is_owner_hotkey") or r.get("is_owner_coldkey")
            or (o_ck and ck == o_ck) or (o_hk and hk == o_hk)
        )
        if is_owner:
            a["owner_alpha"] += mass
            a["owner_tao"] += tao
            a["owner_conv"] += conv
            a["own_rows"] += 1
        else:
            a["third_alpha"] += mass
            a["third_tao"] += tao
            a["third_conv"] += conv
            a["third_rows"] += 1

    # 各子网 α 价格（用于把锁仓折算成「全网占比」时的可选参考）
    price = {}
    for p in pools:
        try:
            price[int(p.get("netuid"))] = float(p.get("price") or 0)
        except (TypeError, ValueError):
            continue

    items = []
    for nu, a in agg.items():
        total_tao = a["owner_tao"] + a["third_tao"]
        total_alpha = a["owner_alpha"] + a["third_alpha"]
        items.append({
            "netuid": nu,
            "name": _name(nu),
            "owner_tao": a["owner_tao"],
            "own_rows": a["own_rows"],
            "owner_alpha": a["owner_alpha"],
            "third_tao": a["third_tao"],
            "total_tao": total_tao,
            "total_alpha": total_alpha,
            "share": (a["owner_tao"] / total_tao) if total_tao > 0 else None,
            "own_share_alpha": (a["owner_alpha"] / total_alpha) if total_alpha > 0 else None,
            "has_third": a["third_rows"] > 0,
            "price": price.get(nu, 0.0),
            "owner_coldkey": own.get(nu, ("", ""))[0],
            "owner_hotkey": own.get(nu, ("", ""))[1],
        })

    ranked = [x for x in items if x["owner_tao"] > 0]
    ranked.sort(key=lambda x: -x["owner_tao"])
    total_owner_tao = sum(x["owner_tao"] for x in ranked)
    for i, x in enumerate(ranked, 1):
        x["rank"] = i
        x["of"] = len(ranked)
        x["pct"] = (x["owner_tao"] / total_owner_tao * 100) if total_owner_tao > 0 else 0.0
        x["is_me"] = (x["netuid"] == sn)

    me = next((x for x in ranked if x["is_me"]), None)
    # contest = 有第三方锁仓的子网数。这是「真有人来争」的范围，比「有 owner 锁仓的
    # 子网数」更有决策价值：大部分子网 owner 自锁 100%，压根没有对手。
    contest = sum(1 for x in ranked if x["has_third"])
    out = {
        "netuid": sn,
        "me": me,
        "ranked": ranked,
        "count": len(ranked),
        "total": len(items),
        "contest": contest,
        "sum_tao": total_owner_tao,
        "snap_at": None,
    }
    if locks:
        ts = locks[0].get("timestamp")
        if ts:
            try:
                out["snap_at"] = datetime.datetime.fromisoformat(
                    str(ts).replace("Z", "+00:00")).astimezone(_TZ8)
            except Exception:
                out["snap_at"] = None
    log("项目方锁仓排名：全网 %s 个子网有 owner 锁仓（共 %s 个子网），SN%s 排名 %s"
        % (out["count"], out["total"], sn, (me or {}).get("rank", "未上榜")))
    return out


def collect(cfg, sn, log=None, with_ratio=True, with_rank=True):
    """取该子网全部锁仓行 + 门槛，返回 dict；取数失败抛 RuntimeError（不臆测）。

    with_ratio=False 只跳过「owner 锁仓比例」那段额外取数（约 20 次请求），
    锁仓明细与门槛本身不受影响；比例取数失败不影响整份报告 ok。
    with_rank=False 跳过「全网项目方锁仓排名」那段（约 5 次请求）。
    """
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
    owner_mass = sum(r["mass"] for r in owner_rows)

    # owner 锁仓比例（v1.30.80）：独立取数段，失败只降级为「未获取」，不影响报告主体
    ratio = None
    if with_ratio:
        try:
            ratio = owner_lock_ratio(cfg, sn, owner_ck, owner_mass, log)
        except Exception as e:
            log(f"锁仓比例计算失败（不影响锁仓明细）：{e}")
            ratio = {"ratio": None, "total": 0.0, "locked": owner_mass, "gov": owner_mass,
                     "proto": 0.0, "balance": 0.0, "free": 0.0, "rows": 0,
                     "scanned": 0, "total_items": 0, "src_ok": False,
                     "note": f"比例取数失败：{e}"}

    # 全网项目方锁仓排名（v1.30.82）：独立取数段，失败降级为「未获取」，不影响主体
    rank = None
    if with_rank:
        try:
            rank = owner_lock_ranking(cfg, sn, log)
        except Exception as e:
            log(f"项目方锁仓排名获取失败（不影响锁仓明细）：{e}")
            # 降级字典必须与正常返回**同构**（字段齐全），否则调用方按正常结构
            # 取字段会 KeyError——正常路径能跑、限流时才崩，是最难查的一类 bug。
            rank = {"netuid": sn, "me": None, "ranked": [], "count": 0, "total": 0,
                    "contest": 0, "sum_tao": 0.0, "snap_at": None,
                    "note": f"排名取数失败：{e}"}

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
        "owner_mass": owner_mass,
        "owner_conv": sum(r["conv"] for r in owner_rows),
        "owner_ratio": ratio,
        "owner_rank": rank,
    }


def _fmt_ratio_block(d):
    """owner 锁仓比例段（v1.30.80）。数据不足就如实说缺什么，绝不估算填充。"""
    r = d.get("owner_ratio")
    lines = []
    if not r:
        return lines
    lines.append("【owner 锁仓比例】")
    if r.get("ratio") is None:
        lines.append(f"未获取：{r.get('note') or '数据不足'}")
        lines.append("→ 缺「owner 在该子网的 alpha 持仓总量」，不由现有数据推算比例。")
        lines.append("")
        return lines

    pct = r["ratio"] * 100
    lines.append(f"锁仓 {r['locked']:,.0f} α ÷ owner 全部持仓 {r['total']:,.0f} α = {pct:.2f}%")
    lines.append(f"→ 未锁 {r['free']:,.0f} α（占 {100 - pct:.2f}%）")
    if pct >= 90:
        judge = "押注极重：可追加的弹药已接近枯竭，被挑战时很难再加锁抬高门槛"
    elif pct >= 60:
        judge = "押注偏重：仍有加锁余量，但每再加锁都在消耗主要持仓"
    elif pct >= 30:
        judge = "押注中等：手上余量充足，具备明显加锁反击空间"
    else:
        judge = "押注很轻：绝大部分持仓未用于自保，被挑战时理论上可大幅加锁"
    lines.append(f"→ {judge}")
    lines.append(f"明细：治理锁仓 {r['gov']:,.0f} α ｜ 协议锁（taostats locked_alpha）"
                 f" {r['proto']:,.0f} α ｜ 持仓行 {r.get('rows', 1)} 行")
    if r.get("total_items"):
        lines.append(f"总量来源：alpha/leaderboard 逐页累加，全表 {r['total_items']:,} 行，"
                     f"已扫 {r.get('scanned', 0):,} 行")
    else:
        lines.append("总量来源：alpha/leaderboard 按 owner 地址精确查询（未整表扫描）")
    if r.get("note"):
        lines.append(f"⚠️ {r['note']}")
    lines.append("")
    return lines


def _fmt_rank_block(d):
    """全网项目方锁仓排名段（v1.30.82）。数据不足如实说缺什么，绝不编造名次。"""
    r = d.get("owner_rank")
    lines = []
    if not r:
        return lines
    lines.append("【全网项目方锁仓排名】")
    if r.get("note"):
        lines.append(f"未获取：{r['note']}")
        lines.append("")
        return lines
    me = r.get("me")
    if not me:
        lines.append(f"本子网 owner 无锁仓，不参与排名"
                     f"（全网 {r.get('count', 0)} 个子网有 owner 锁仓，"
                     f"其中 {r.get('contest', 0)} 个有第三方锁仓）")
        lines.append("")
        return lines

    rank, of = me["rank"], me["of"]
    pct = rank / float(of) * 100 if of else 0.0
    if rank <= 3:
        tier = "最重押注的第一梯队"
    elif pct <= 10:
        tier = "重押注阵营"
    elif pct <= 30:
        tier = "中上水平"
    elif pct <= 60:
        tier = "中等偏下"
    else:
        tier = "轻押注，靠后"

    lines.append(f"排名：第 {rank} / {of} 名（{tier}）")
    lines.append(f"owner 锁仓 {me['owner_tao']:,.2f} TAO"
                 f"（{me['owner_alpha']:,.0f} α，{me['own_rows']} 行治理锁）")
    lines.append(f"占全网 owner 锁仓总额的 {me['pct']:.2f}%"
                 f"（全网合计 {r.get('sum_tao', 0):,.0f} TAO）")
    if me.get("share") is not None:
        lines.append(f"占本子网全部锁仓的 {me['share'] * 100:.2f}%"
                     f"（本子网锁仓合计 {me['total_tao']:,.2f} TAO）")

    # 与榜首 / 相邻名次的差距，给「差多少」而不是只给名次。
    # 注意：不能拿 rank 当 ranked 的下标——rank 是全网名次，ranked 里不一定
    # 每个名次都在（调用方可能只传了部分行），按下标取会 IndexError 或取错人。
    by_rank = {x["rank"]: x for x in r["ranked"]}
    top = by_rank.get(1)
    if top and top["netuid"] != me["netuid"]:
        ratio = (me["owner_tao"] / top["owner_tao"] * 100) if top["owner_tao"] else 0.0
        tn = f"SN{top['netuid']} {top['name']}".strip()
        lines.append(f"榜首：{tn} {top['owner_tao']:,.2f} TAO → 本子网为其 {ratio:.1f}%")
    prev = by_rank.get(rank - 1)
    if prev:
        gap = prev["owner_tao"] - me["owner_tao"]
        lines.append(f"落后上一名 SN{prev['netuid']} {gap:,.2f} TAO")
    nxt = by_rank.get(rank + 1)
    if nxt:
        gap = me["owner_tao"] - nxt["owner_tao"]
        lines.append(f"领先下一名 SN{nxt['netuid']} {gap:,.2f} TAO")

    others = [x for x in r["ranked"] if not x["is_me"]][:5]
    if others:
        lines.append("前五名（不含本子网）：")
        for x in others:
            nm = f" {x['name']}" if x["name"] else ""
            lines.append(f"  {x['rank']}. SN{x['netuid']}{nm}  {x['owner_tao']:,.2f} TAO"
                         f" ｜ {x['pct']:.1f}%")
    if not me["has_third"]:
        lines.append("⚠️ 本子网无第三方锁仓：owner 虽排第 %s，但这条子网目前没有对手在争。"
                     "这 %s 个里有 %s 个子网有人来争。" % (rank, of, r.get("contest", 0)))
    lines.append("口径：按 amount_tao（锁仓折算 TAO）排名，不用 α——各子网 α 价格差几倍，"
                 "直接比 α 不可比。owner 侧含治理锁 + 绑定 owner hotkey 的锁 + 协议锁。")
    lines.append("")
    return lines


def format_report(d):
    """渲染纯模板文案（不调模型、不编造）。"""
    sn = d["netuid"]
    nm = f" {d['name']}" if d["name"] else ""
    thr = d["threshold"]
    third, owner_rows = d["third"], d["owner_rows"]
    lines = []
    lines.append(f"🔒 SN{sn}{nm} 锁仓明细 · {_fmt_time(d['snap_at'])}（区块 {d['block']}）")
    lines.append("")
    # 降级提示（v1.30.83）：限流导致比例/排名缺失时，必须在标题下方就挑明，
    # 否则一份「主体完整、关键结论缺失」的报告很容易被当成完读。
    degraded = []
    _r = d.get("owner_ratio") or {}
    if _r and _r.get("ratio") is None and _r.get("note"):
        degraded.append("owner 锁仓比例未获取")
    _k = d.get("owner_rank") or {}
    if _k and _k.get("note"):
        degraded.append("全网排名未获取")
    if degraded:
        lines.append("⚠️ 本次报告不完整：%s（taostats 限流），相关段落只说明缺什么，未做推算。"
                     % "、".join(degraded))
        lines.append("")
    lines.append(f"锁定行数：{len(d['rows'])} 行（第三方 {len(third)} 行 / owner 侧 {len(owner_rows)} 行）")

    if not d["rows"]:
        lines.append("")
        lines.append("该子网 conviction 表内**没有任何锁仓行**（含 owner 自锁也没有）。")
        lines.append(f"易主门槛：{thr:,.0f} α（eligible {d['eligible']:,.0f} α × 18%）")
        lines.append("")
        lines.append("⚠️ 无锁仓即无挑战；owner 也没自锁，属完全裸奔状态，任何人都可低成本发起。")
        lines.append("")
        lines.extend(_fmt_ratio_block(d))
        lines.extend(_fmt_rank_block(d))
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

    lines.extend(_fmt_ratio_block(d))
    lines.extend(_fmt_rank_block(d))

    lines.append("【说明】")
    lines.append("发起时间为按 conviction 成熟度反推的估算值，非链上事件时间，误差约小时级。")
    lines.append("永续锁 conviction = 锁仓量 × (1−e^(−t/43.28天))，据此解出锁入时长后倒减快照时间。")
    lines.append("锁仓比例的分母是 owner 在该子网的全部 alpha（taostats alpha/leaderboard 的 balance），"
                 "分子为治理锁仓 + 协议锁（去重）；taostats 的 locked_alpha 不含治理锁，两源已合并计算。")
    lines.append("⚠️ 仅陈述链上锁仓结构，不构成投资建议。")
    lines.append(f"核实：https://taostats.io/subnets/{sn}")
    return "\n".join(lines)


def run_lock_report(cfg, sn, push=True, log=None, with_ratio=True, with_rank=True):
    """主入口。sn 必填。取数失败返回 ok=False，绝不当成「无锁仓」。

    with_ratio=False：跳过 owner 锁仓比例那段约 20 次额外请求（锁仓明细照常）。
    with_rank=False ：跳过全网项目方锁仓排名那段约 5 次请求。
    """
    log = log or (lambda s: None)
    P._CFG = cfg
    try:
        d = collect(cfg, sn, log, with_ratio=with_ratio, with_rank=with_rank)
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
