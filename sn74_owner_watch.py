# -*- coding: utf-8 -*-
"""SN74 链上治理权易主监控 v1.0.0

用途
----
定期查 taostats `/v1/subnets/metrics?netuid=74` 的 `owner_hotkey`。
一旦它从被挑战方 hotkey 变成挑战方 hotkey（即 Conviction 所有权强制转移
在 epoch 生效、SN74 真正易主），立即推送 TG + 飞书，并写状态文件去重。

用法
----
  python sn74_owner_watch.py                      # 常驻循环（守护模式，默认，每 10 秒查 owner）
  python sn74_owner_watch.py --once [--nopush]   # 单次检查（测试用）

v1.0.1：轮询间隔从 5 分钟缩短到 10 秒（用户要求更及时）。为避免 10 秒粒度下
taostats 429 限流，把 owner 成功判定（轻量、每轮必查）与进度查询（重、降频到
每 60 秒且过线后停查）解耦；心跳日志每分钟一条，避免刷屏。
v1.0.3：所有端点统一走 _fast_rows 快速失败（429 立即跳、不走长退避），
进度查询不再卡 30s；429 返回 None 保留上次真实进度，绝不误报「进度归零」。
v1.0.4：新增「临近成功播报」——进度 >= 99.5% 后每 5 分钟推一次进度（TG+飞书），
直到 owner 真正易主；成功后随成功通报一并停止（进程 break + 任务自停用）。
为此把进度查询从「过线提醒推过即永久停查」改为「只要未成功就按 60s 降频持续查」，
用 last_progress_push 时间戳做 5 分钟节流。文案用 f-string 规避 % 转义坑。
v1.0.5：播报文案新增「预计易主时间」参考值——复用 challenge_intel._estimate 的
指数成熟外推（c(t)=m−(m−c₀)e^(−t/τ)，τ≈43.3 天），mass 取 conviction 行的
amount_locked 之和（get_progress 同一批数据顺手算，不新增 API 调用）。仅为外推
参考、不代表必然易主；锁仓总量不足门槛或衰减锁为主时如实说明、不硬编天数。

判定口径（事实优先，不臆测）
----------------------------
  * 成功判定：metrics.owner_hotkey == CHALLENGER_HOTKEY（当前 = 5Fxbn…BPuh）。
    这是最权威的链上当前值字段。注意：链上 Owner(hotkey)→coldkey 映射是
    「每个 hotkey 都有绑定 coldkey」的通用映射，不能用来判定所有权是否已转移，
    只有 SubnetOwnerHotkey / metrics.owner_hotkey 才是所有权当前值。
  * 过线提醒：单个 hotkey 聚合 conviction >= 18% eligible 但 owner 尚未变，
    推一次「已过线、待下个 epoch 生效」提醒（一次性，防骚扰）。
  * 临近成功播报：进度 >= 99.5% 后每 5 分钟推一次进度（可重复），直到成功。
    仍以 owner 变更为准——99.5% 不是成功，只是「快到了」的进度提示。
    播报附「预计易主时间」：按指数成熟外推的参考值（mass 不足门槛/衰减锁为主则
    如实标注无法估算），明确标注估算、不代表必然易主。
  * 429 / 网络失败：跳过本轮、写日志，绝不误判为「未成功」或「无挑战」。
  * 去重：状态文件记录 pushed.over_line / pushed.success（各只推一次）；
    last_progress_push 时间戳控制临近播报 5 分钟一次。

数据源：taostats 官方 API（复用 taostats_api_key 与 gamma_intel 的退避重试）。
"""
import argparse
import datetime
import json
import math
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pipeline as P
import gamma_intel as G
import challenge_intel as C
import taostats_keys as TK

NETUID = 74
CHALLENGER_HOTKEY = "5FxbnWf1rjbE869u7gAmJH4wjU4qCeDMx8cYBrnW3yBpBPuh"
OLD_OWNER_HOTKEY = "5Dnffftud49iScqvvymjuvS4D1MP4ApenAQG2R5wg4bXGH7L"
EXPECTED_NEW_OWNER_COLDKEY = "5EvkUSMKGmfzsoiBbRk7qWre4CFrwDAfZnGDkthYdoFQkWns"
CHALLENGER_COLDKEY = "5HMtFEQ9Kw3j4mKyQKX17HutMSB5o1jLWbFMTGgVkzeS8CCx"  # 出资最多的联合锁仓代表

CFG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "exports", "_sn74_owner_watch_state.json")
LOG_PATH = os.path.join(HERE, "sn74_owner_watch.log")
TZ8 = datetime.timezone(datetime.timedelta(hours=8))
CHECK_INTERVAL_SEC = 300          # 守护模式检查间隔 5 分钟（v1.0.6，10 秒档被 taostats 免费档限速打死）
PROGRESS_CHECK_SEC = 300          # 进度查询降频：每 5 分钟最多一次（v1.0.6）
NEAR_SUCCESS_RATIO = 0.995        # 临近成功播报门槛：进度 >= 99.5%（v1.0.4）
NEAR_SUCCESS_PUSH_SEC = 300       # 临近成功播报间隔：每 5 分钟一次（v1.0.4）
FINAL_PUSH_SEC = 1800             # 越线播报间隔：每 30 分钟一次（v1.0.7）
PROGRESS_NORMAL_PUSH_SEC = 3600   # 常规播报间隔：每小时一次（v1.0.7）
PROGRESS_FAST_ETA_SEC = 3600      # ETA <= 60 分钟时切快节奏（v1.0.8，30→60 分钟）
PROGRESS_DELTA_RATIO = 0.0005     # 进度涨幅 >= 0.05 个百分点即播报（v1.0.8，脱离纯时间节流）
VERSION = "1.0.8"
_LAST_MASS = None                 # 最近一次取到的挑战方锁仓总量（mass），供 ETA 估算（v1.0.5）


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now(TZ8).strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line)


def load_cfg():
    with open(CFG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    P._CFG = cfg
    return cfg


def _default_state():
    return {
        "netuid": NETUID,
        "challenger_hotkey": CHALLENGER_HOTKEY,
        "initial_owner_hotkey": OLD_OWNER_HOTKEY,
        "started_at": datetime.datetime.now(TZ8).isoformat(),
        "last_check": None,
        "last_owner_hotkey": None,
        "last_ratio": None,
        "last_block": None,
        "stage": "watching",
        "last_progress_check": None,
        "last_heartbeat": None,
        "last_progress_push": None,   # 临近成功播报上次推送时间（v1.0.4）
        "last_push_ratio": None,      # 上次播报时的进度，供涨幅触发判定（v1.0.8）
        "last_conv": None,            # 最近一次真实 conv/threshold，供非查询轮播报复用
        "last_threshold": None,
        "pushed": {"over_line": False, "success": False},
    }


def load_state():
    """读状态文件并用默认模板补齐新增字段（老状态文件缺 v1.0.4 字段也能平滑升级）。"""
    default = _default_state()
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict):
                default.update(old)                    # 旧值覆盖默认
                pushed = dict(default["pushed"]) if isinstance(default.get("pushed"), dict) else {}
                pushed.update(old.get("pushed") or {})  # pushed 子字典也合并，防旧文件缺键
                default["pushed"] = pushed
            return default
        except Exception:
            pass
    return default


def save_state(st):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def _fast_rows(cfg, path, params=None, max_pages=20):
    """快速失败翻页取数：任一页 429/失败立即返回 None，不走 2/4/8/16s 长退避。

    v1.0.3：10 秒轮询下 gamma_intel._api_get 的长退避会把单轮拖到 30s+，
    且限流时猛发 4 次反而加剧 429。owner/进度都是持久态指标，跳过本轮后
    10s 下一轮必能补捕获，快速失败既守住节奏又降低对 taostats 的压力。
    429 静默跳过不刷日志；401/403/其他错误/网络异常记一条日志。
    返回 None 表示"本轮取数失败"（调用方据此跳过，绝不臆测为 0 或无数据）。

    v1.0.9：多 key 轮换。撞 429 且还有别的 key 时，换 key 立即重发同一页
    （仍是快速失败——只换 key 不等待），比跳过整轮更快补到数据。
    只配单 key 时行为与旧版完全一致。
    """
    keys = TK.key_list(cfg)
    if not keys:
        log("未配置 taostats_api_key，本轮跳过")
        return None
    P._CFG = cfg
    key = keys[0]
    rows = []
    page = 1
    while page <= max_pages:
        p = dict(params or {})
        p["page"] = page
        p["limit"] = 200
        url = G.API_BASE + path + "?" + urllib.parse.urlencode(p)
        req = urllib.request.Request(url, headers={
            "Authorization": key, "Accept": "application/json", "User-Agent": "Mozilla/5.0",
        })
        try:
            raw = P.net_open(req, timeout=20, url=url)
            obj = json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                # 换 key 重发同一页（立即可用，不等待）
                nxt = TK.next_key(cfg, key)
                if nxt and nxt != key:
                    key = nxt
                    continue
                return None  # 无 key 可换：静默跳过，10s 后下一轮自然重试
            log("%s HTTP %s，本轮跳过" % (path, e.code))
            return None
        except Exception as e:
            log("%s 取数失败（本轮跳过）：%s" % (path, e))
            return None
        data = obj.get("data") or []
        rows.extend(data)
        pag = obj.get("pagination") or {}
        nxt = pag.get("next_page")
        if not nxt or not data:
            break
        try:
            page = int(nxt)
        except (TypeError, ValueError):
            break
    return rows


def get_metrics(cfg):
    """返回 netuid=74 的 metrics 行，取数失败返回 None（不臆测）。"""
    rows = _fast_rows(cfg, "/v1/subnets/metrics", {"netuid": NETUID})
    if not rows:
        return None
    for r in rows:
        if int(r.get("netuid") or 0) == NETUID:
            return r
    return None


def get_progress(cfg):
    """返回 (conv, threshold, ratio)，取数失败返回 (None, None, None)。

    v1.0.5：同批 conviction 行顺手累加挑战方 amount_locked 到模块级 _LAST_MASS，
    供 ETA 估算用——不新增 API 调用（避免加剧 429），返回值签名保持不变。
    """
    global _LAST_MASS
    locks = _fast_rows(cfg, "/v1/subnets/conviction",
                       {"netuid": NETUID, "order_by": "conviction", "order_dir": "desc"})
    # conviction 取数失败（429）返回 None：保留上次真实进度，
    # 严禁把 conv 当成 0 算出 ratio=0.0 覆盖真实值、误报「进度归零」。
    if locks is None or not locks:
        return None, None, None
    pools = _fast_rows(cfg, "/v1/subnets/pools", {"netuid": NETUID})
    if not pools:
        return None, None, None
    pool = next((r for r in pools if int(r.get("netuid") or 0) == NETUID), None)
    if not pool:
        return None, None, None
    try:
        alpha_out = C._alpha(pool.get("alpha_out"))
        protocol = C._alpha(pool.get("subnet_protocol_alpha"))
        threshold = max(0.0, alpha_out - protocol) * C._GATE
        conv = 0.0
        mass = 0.0
        for r in locks:
            if int(r.get("netuid") or 0) != NETUID:
                continue
            if r.get("is_owner_hotkey") or r.get("is_owner_coldkey"):
                continue
            if (r.get("hotkey") or "").strip() == CHALLENGER_HOTKEY:
                conv += C._alpha(r.get("conviction"))
                mass += C._alpha(r.get("amount_locked"))
        _LAST_MASS = mass   # ETA 用；取数成功才更新，429/异常时保留上次值
        return conv, threshold, (conv / threshold if threshold else 0.0)
    except Exception as e:
        log("进度计算失败（不影响成功判定）：%s" % e)
        return None, None, None


def push_success(cfg, st, m):
    now = datetime.datetime.now(TZ8).strftime("%Y-%m-%d %H:%M")
    block = m.get("block_number") or st.get("last_block") or "未知"
    ratio = st.get("last_ratio")
    ratio_txt = ("%.1f%%" % (ratio * 100)) if isinstance(ratio, (int, float)) else "见此前进度通报"
    def link(addr):
        return C._addr_link(addr) if addr else "未获取"
    digest = (
        "【发生了什么】\n"
        "SN74 的所有者已经从旧地址换成挑战方。这不是预测，是链上已经生效的事实："
        "挑战方把 α 锁到自己的 hotkey 上，累积的 conviction 超过了 18%% 的门槛，"
        "加上子网注册已满 1 年，于 epoch 生效完成易主。\n\n"
        "【新旧 owner（点链接看链上详情）】\n"
        "旧 owner hotkey：%s\n"
        "新 owner hotkey：%s（挑战方 5Fxbn…BPuh）\n"
        "新 owner coldkey：%s\n\n"
        "【检测信息】\n"
        "检测时间：%s（北京时间）\n"
        "链上区块：%s\n"
        "易主前最后一轮挑战进度：%s\n"
        "数据源：taostats /v1/subnets/metrics 的 owner_hotkey 字段（链上当前值，非推测）\n\n"
        "【这意味着什么（大白话）】\n"
        "owner 握着这个子网的「方向盘」——能改排放怎么分、验证者和矿工各拿多少、"
        "owner 自己抽成多少、注册成本等关键参数。易主后方向盘换到新团队手里。"
        "后面要盯的是：新 owner 会不会改分配规则、会不会兑现之前对社区的承诺。\n\n"
        "【核实】\n"
        "https://taostats.io/subnets/74\n"
        "⚠️ 本报告只陈述链上已发生的 owner 变更，不代表对后续运营的背书。"
    ) % (
        link(OLD_OWNER_HOTKEY),
        link(CHALLENGER_HOTKEY),
        link(EXPECTED_NEW_OWNER_COLDKEY),
        now, block, ratio_txt,
    )
    title = "🎉 SN74 链上治理权易主成功"
    P.push_feishu(cfg, title, digest)
    P.push_telegram(cfg, title, digest)
    log("易主成功通报已推送 TG + 飞书")
    disable_watch_task()


def disable_watch_task():
    """成功后自我收尾：停用一次性监控计划任务，避免每 5 分钟空跑。失败不影响推送。"""
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Disable-ScheduledTask -TaskName 'SN74_Owner_Watch' -ErrorAction SilentlyContinue | Out-Null"],
            timeout=30, creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        log("已停用监控计划任务 SN74_Owner_Watch")
    except Exception as e:
        log("停用监控任务失败（不影响已推送的通报）：%s" % e)


def push_over_line(cfg, st, conv, threshold, ratio):
    now = datetime.datetime.now(TZ8).strftime("%Y-%m-%d %H:%M")
    digest = (
        "【SN74 挑战已过线，但还没易主】\n"
        "挑战方 hotkey 5Fxbn…BPuh 的 conviction 已经超过 18%% 门槛，"
        "但链上 owner 目前仍是旧地址——按机制要等下一个 epoch 才真正生效。\n\n"
        "conviction：%.0f α ｜ 门槛：%.0f α ｜ 进度：%.1f%%\n"
        "检测时间：%s（北京时间）\n\n"
        "我会继续盯链上 owner_hotkey，一旦真的换了人，马上推「易主成功」给你。\n"
        "⚠️ 过线 ≠ 已经易主，以链上 owner 字段实际变更为准。"
    ) % (conv, threshold, ratio * 100, now)
    title = "⚠️ SN74 治理权挑战已过线（待 epoch 生效）"
    P.push_feishu(cfg, title, digest)
    P.push_telegram(cfg, title, digest)
    log("过线提醒已推送 TG + 飞书")


def estimate_eta(conv, threshold, mass):
    """预计易主天数（v1.0.5），返回 (days_or_None, note)。

    复用 challenge_intel._estimate 的官方指数成熟外推（规则正本第③条）：
      c(t) = m − (m − c₀)·e^(−t/τ)，τ≈43.3 天
    约束：SN74 注册 2025-03-08，早已满 1 年（age_ok=True，无年龄门槛）；
    挑战方为永续锁（perp_conv=conv）；锁仓总量 mass<=门槛或衰减锁为主时
    返回 None + 原因，绝不硬编天数。仅外推参考、不代表必然易主。
    """
    if not isinstance(conv, (int, float)) or not isinstance(threshold, (int, float)):
        return None, "进度数据不足，无法估算"
    if not isinstance(mass, (int, float)) or mass <= 0:
        return None, "未取到锁仓总量，无法估算"
    try:
        top = {"conv": conv, "mass": mass, "perp_conv": conv}
        return C._estimate(top, threshold, age_ok=True)
    except Exception as e:
        log("ETA 估算失败：%s" % e)
        return None, "按当前锁仓无法估算"


def _eta_text(conv, threshold, mass):
    """把 ETA 渲染成播报文案一行（v1.0.5，f-string 防 % 转义坑）。"""
    days, note = estimate_eta(conv, threshold, mass)
    if days is None:
        return f"预计易主时间：暂无法估算（{note}）"
    if days < 1 / 24:
        hint = f"约 {days * 24:.0f} 小时"
    elif days < 1:
        hint = f"约 {days * 24:.1f} 小时"
    else:
        hint = f"约 {days:.1f} 天"
    return f"预计易主时间：{hint}（按指数成熟外推，仅供参考，不代表必然易主）"


def push_near_success(cfg, st, conv, threshold, ratio, eta_sec=None, fast=False):
    """进度播报（v1.0.7 改为两档节奏）。

    fast=True：ETA <= 30 分钟，每 5 分钟推一次（即将易主，需要盯紧）
    fast=False：常规节奏，每小时推一次（长跑阶段，减少打扰）

    文案全部用 f-string 拼接，规避 %-格式化下百分号未转义抛 ValueError 的坑
    （规则 v1.77 教训）。数字保留两位小数，不足 100% 不四舍五入成 100 误导。
    """
    now = datetime.datetime.now(TZ8).strftime("%Y-%m-%d %H:%M")
    pct = ratio * 100
    pct_txt = f"{pct:.2f}%"
    gap = max(0.0, threshold - conv)
    conv_txt = f"{conv:,.0f} α"
    thr_txt = f"{threshold:,.0f} α"
    if ratio >= 1.0:
        progress_line = f"挑战方 conviction 已越过 100% 门槛（{pct_txt}），等 epoch 生效。\n\n"
    else:
        progress_line = f"挑战方 conviction 已达门槛的 {pct_txt}，距离 100% 还差 {gap:,.0f} α。\n\n"

    if fast:
        head = "【SN74 挑战快成功了，但还没易主】\n"
        foot = ("大白话：预计 30 分钟内就要摸到门槛了，接下来我会每 5 分钟报一次进度。"
                "一旦 owner 真的换了人，马上推「易主成功」通报，这个进度播报同时停下。\n\n")
        title = f"⏱️ SN74 挑战进度 {pct_txt}（即将完成，未易主）"
    else:
        head = "【SN74 挑战进度播报】\n"
        foot = ("大白话：挑战方锁进去的 α 还在按指数曲线往门槛上爬，但链上 owner 目前仍是旧地址，"
                "所以还不能算成功。常规阶段每小时报一次；一旦预计 30 分钟内能到门槛，"
                "会自动切换成每 5 分钟一次。真易主了会单独推「易主成功」通报。\n\n")
        title = f"📊 SN74 挑战进度 {pct_txt}（未易主）"

    digest = (
        head
        + progress_line
        + f"当前 conviction：{conv_txt}\n"
        f"易主门槛（18% eligible）：{thr_txt}\n"
        f"进度：{pct_txt}\n"
        + _eta_text(conv, threshold, _LAST_MASS) + "\n"
        f"播报时间：{now}（北京时间）\n\n"
        + foot
        + "⚠️ 进度接近或越过 100% ≠ 已经易主，以链上 owner_hotkey 字段实际变更为准。\n"
        "核实：https://taostats.io/subnets/74"
    )
    P.push_feishu(cfg, title, digest)
    P.push_telegram(cfg, title, digest)
    log(f"进度播报已推送 TG + 飞书（{pct_txt}，{'5分钟档' if fast else '每小时档'}）")


def _eta_seconds(conv, threshold):
    """返回预计到门槛的剩余秒数；不可估算（锁仓不足门槛/参数缺失）返回 None。

    与 _eta_text 同源（C._estimate 的指数成熟模型），只把结果换算成秒，
    避免播报文案与节奏判定各算一套、互相打架。
    """
    try:
        if not isinstance(conv, (int, float)) or not isinstance(threshold, (int, float)):
            return None
        if conv >= threshold:
            return 0.0
        mass = _LAST_MASS
        if not isinstance(mass, (int, float)) or mass <= threshold:
            return None
        tau = C._MATURITY_BLOCKS * 12 / 86400.0
        days = tau * math.log((mass - conv) / (mass - threshold))
        if days < 0:
            return 0.0
        return days * 86400.0
    except Exception:
        return None


def _push_interval_sec(ratio, eta_sec):
    """按进度与 ETA 决定本次播报间隔（v1.0.8）。

    分级规则（越往下越频繁）：
      · 未达 99.5%             → 每小时（PROGRESS_NORMAL_PUSH_SEC）
      · 已达 99.5% 且 ETA>60m  → 每小时
      · 已达 99.5% 且 ETA<=60m → 每 5 分钟（NEAR_SUCCESS_PUSH_SEC）
    已越线（ratio>=1.0）不再播报，由 push_over_line 负责，返回 None。
    """
    if not isinstance(ratio, (int, float)):
        return None
    if ratio >= 1.0:
        return None   # 已过门槛：交给一次性过线提醒，进度播报停止
    if isinstance(eta_sec, (int, float)) and eta_sec <= PROGRESS_FAST_ETA_SEC:
        return NEAR_SUCCESS_PUSH_SEC
    return PROGRESS_NORMAL_PUSH_SEC


def _should_push_by_delta(st, ratio, last_push_sec):
    """进度比上次播报涨了 >= PROGRESS_DELTA_RATIO 就提前播报（v1.0.8）。

    解决纯时间节流撞不上查询相位的问题：5 分钟一拍遇上 3600 秒阈值，
    每轮取数耗时漂移会让检查时刻逐渐偏离整点，可能白等一小时。
    只要进度确有实质前进（>= 0.05 个百分点），就不受 1 小时门槛限制，
    但仍保留最小 60 秒间隔，避免同一波数据连推。
    """
    if not isinstance(ratio, (int, float)):
        return False
    if last_push_sec is not None and last_push_sec < 60:
        return False
    base = st.get("last_push_ratio")
    if not isinstance(base, (int, float)):
        return False
    return (ratio - base) >= PROGRESS_DELTA_RATIO



def _secs_since(iso_ts):
    """返回距 iso_ts 的秒数；无时间戳或解析失败返回 None。"""
    if not iso_ts:
        return None
    try:
        dt = datetime.datetime.fromisoformat(iso_ts)
        return (datetime.datetime.now(TZ8) - dt).total_seconds()
    except Exception:
        return None


def check_once(cfg, st, nopush=False):
    now = datetime.datetime.now(TZ8)
    m = get_metrics(cfg)
    if not m:
        # v1.0.6：加连续失败可观测性。5 分钟一轮下若长期 skip（额度/限速），
        # 日志此前完全静默，与进程死亡无法区分；每累计 6 次（约 30 分钟）记一条。
        fails = int(st.get("consecutive_fail") or 0) + 1
        st["consecutive_fail"] = fails
        st["last_check"] = now.isoformat()
        save_state(st)
        if fails == 1 or fails % 6 == 0:
            log("取数失败（metrics 429/异常），已连续 %d 轮跳过；进度与心跳暂停更新" % fails)
        return "skip"
    if st.get("consecutive_fail"):
        log("取数恢复（此前连续跳过 %d 轮）" % st["consecutive_fail"])
        st["consecutive_fail"] = 0
    owner_hk = (m.get("owner_hotkey") or "").strip()
    block = m.get("block_number")
    st["last_check"] = now.isoformat()
    st["last_owner_hotkey"] = owner_hk
    st["last_block"] = block

    # ① 成功判定：owner_hotkey 变成挑战方 hotkey（每轮必查，只读 metrics 一个轻量端点）
    if owner_hk == CHALLENGER_HOTKEY:
        if not st["pushed"].get("success"):
            log("检测到 SN74 owner_hotkey 已变为挑战方 hotkey，确认易主成功")
            if not nopush:
                push_success(cfg, st, m)
            st["pushed"]["success"] = True
            st["stage"] = "success"
            save_state(st)
        else:
            log("易主成功此前已推送，跳过重复推送")
        return "success"

    # ② 进度查询（conviction+pools 两个重端点，60 秒降频）+ 过线提醒 + 临近成功播报。
    #    v1.0.4：不再因「过线提醒推过」而永久停查——只要没成功，进度播报就要持续，
    #    所以未成功时始终按 PROGRESS_CHECK_SEC 降频查；命中过线/99.5% 各自去重节流。
    #    429/取数失败 get_progress 返回 None，保留 last_ratio，绝不误判进度归零。
    since = _secs_since(st.get("last_progress_check"))
    due = since is None or since >= PROGRESS_CHECK_SEC
    if due:
        st["last_progress_check"] = now.isoformat()
        conv, threshold, ratio = get_progress(cfg)
        if ratio is not None:
            st["last_ratio"] = ratio
            st["last_conv"] = conv
            st["last_threshold"] = threshold
            # 过线提醒：conviction 越过门槛但 owner 未变，一次性
            if ratio >= 1.0 and not st["pushed"].get("over_line"):
                log("检测到 conviction 已过门槛（%.1f%%）但 owner 未变" % (ratio * 100))
                if not nopush:
                    push_over_line(cfg, st, conv, threshold, ratio)
                st["pushed"]["over_line"] = True
                st["stage"] = "over_line"

    # 进度播报节奏（v1.0.7）：默认每小时一次；一旦 ETA <= 30 分钟，切到每 5 分钟一次。
    # 每轮都检查时间戳，命中就用最近一次真实进度播报——不受查询相位影响；
    # 429 未取到新数时沿用缓存真实进度继续按节奏播报，绝不臆测。
    cached_ratio = st.get("last_ratio")
    if isinstance(cached_ratio, (int, float)):
        c = st.get("last_conv")
        t = st.get("last_threshold")
        eta_sec = _eta_seconds(c, t)
        interval = _push_interval_sec(cached_ratio, eta_sec)
        if interval is not None:
            last_push = _secs_since(st.get("last_progress_push"))
            by_time = last_push is None or last_push >= interval
            by_delta = _should_push_by_delta(st, cached_ratio, last_push)
            if by_time or by_delta:
                if isinstance(c, (int, float)) and isinstance(t, (int, float)):
                    fast = interval <= NEAR_SUCCESS_PUSH_SEC
                    prev_ratio = st.get("last_push_ratio")
                    if not nopush:
                        push_near_success(cfg, st, c, t, cached_ratio, eta_sec=eta_sec, fast=fast)
                    st["last_progress_push"] = now.isoformat()
                    st["last_push_ratio"] = cached_ratio
                    st.setdefault("pushed", {})["near_success_count"] = \
                        int(st["pushed"].get("near_success_count") or 0) + 1
                    st["push_interval_sec"] = interval
                    if by_delta and not by_time and isinstance(prev_ratio, (int, float)):
                        log("进度涨幅触发播报（较上次 +%.3f 个百分点，未满 %d 分钟周期）"
                            % ((cached_ratio - prev_ratio) * 100, interval // 60))

    save_state(st)
    # 心跳日志降频：每 60 秒一条，避免 10 秒轮询刷屏（关键事件上面已单独 log）
    hb_since = _secs_since(st.get("last_heartbeat"))
    if hb_since is None or hb_since >= 60:
        st["last_heartbeat"] = now.isoformat()
        log("心跳：owner=%s，进度=%s，未易主" % (
            C._addr_link(owner_hk),
            ("%.1f%%" % (st["last_ratio"] * 100)) if isinstance(st.get("last_ratio"), (int, float)) else "未知"))
        save_state(st)
    return "watching"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只检查一次（供计划任务调用）")
    ap.add_argument("--nopush", action="store_true", help="只检查不推送（测试用）")
    args = ap.parse_args()

    cfg = load_cfg()
    st = load_state()
    log("SN74 易主监控启动 v%s（%s）" % (VERSION, "单次" if args.once else "守护"))

    if args.once:
        check_once(cfg, st, args.nopush)
        return

    while True:
        try:
            check_once(cfg, st, args.nopush)
        except Exception as e:
            log("本轮异常（下轮重试）：%s" % e)
        if st.get("pushed", {}).get("success"):
            log("已推送易主成功，监控结束")
            break
        try:
            import time
            time.sleep(CHECK_INTERVAL_SEC)
        except KeyboardInterrupt:
            log("收到中断，退出")
            break


if __name__ == "__main__":
    main()
