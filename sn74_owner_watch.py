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

判定口径（事实优先，不臆测）
----------------------------
  * 成功判定：metrics.owner_hotkey == CHALLENGER_HOTKEY（当前 = 5Fxbn…BPuh）。
    这是最权威的链上当前值字段。注意：链上 Owner(hotkey)→coldkey 映射是
    「每个 hotkey 都有绑定 coldkey」的通用映射，不能用来判定所有权是否已转移，
    只有 SubnetOwnerHotkey / metrics.owner_hotkey 才是所有权当前值。
  * 过线提醒：单个 hotkey 聚合 conviction >= 18% eligible 但 owner 尚未变，
    推一次「已过线、待下个 epoch 生效」提醒（一次性，防骚扰）。
  * 429 / 网络失败：跳过本轮、写日志，绝不误判为「未成功」或「无挑战」。
  * 去重：状态文件记录 pushed.over_line / pushed.success，各只推一次。

数据源：taostats 官方 API（复用 taostats_api_key 与 gamma_intel 的退避重试）。
"""
import argparse
import datetime
import json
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

NETUID = 74
CHALLENGER_HOTKEY = "5FxbnWf1rjbE869u7gAmJH4wjU4qCeDMx8cYBrnW3yBpBPuh"
OLD_OWNER_HOTKEY = "5Dnffftud49iScqvvymjuvS4D1MP4ApenAQG2R5wg4bXGH7L"
EXPECTED_NEW_OWNER_COLDKEY = "5EvkUSMKGmfzsoiBbRk7qWre4CFrwDAfZnGDkthYdoFQkWns"
CHALLENGER_COLDKEY = "5HMtFEQ9Kw3j4mKyQKX17HutMSB5o1jLWbFMTGgVkzeS8CCx"  # 出资最多的联合锁仓代表

CFG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "exports", "_sn74_owner_watch_state.json")
LOG_PATH = os.path.join(HERE, "sn74_owner_watch.log")
TZ8 = datetime.timezone(datetime.timedelta(hours=8))
CHECK_INTERVAL_SEC = 10           # 守护模式检查间隔 10 秒（v1.0.1，原 300 秒）
PROGRESS_CHECK_SEC = 60           # 进度查询降频：每 60 秒最多一次（省 API，防 429）
VERSION = "1.0.3"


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


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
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
        "pushed": {"over_line": False, "success": False},
    }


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
    """
    key = str((cfg or {}).get("taostats_api_key") or "").strip()
    if not key:
        log("未配置 taostats_api_key，本轮跳过")
        return None
    P._CFG = cfg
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
                return None  # 429 静默跳过，10s 后下一轮自然重试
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
    """返回 (conv, threshold, ratio)，取数失败返回 (None, None, None)。"""
    locks = _fast_rows(cfg, "/v1/subnets/conviction",
                       {"order_by": "conviction", "order_dir": "desc"})
    # conviction 取数失败（429）返回 None：保留上次真实进度，
    # 严禁把 conv 当成 0 算出 ratio=0.0 覆盖真实值、误报「进度归零」。
    if locks is None or not locks:
        return None, None, None
    pools = _fast_rows(cfg, "/v1/subnets/pools")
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
        for r in locks:
            if int(r.get("netuid") or 0) != NETUID:
                continue
            if r.get("is_owner_hotkey") or r.get("is_owner_coldkey"):
                continue
            if (r.get("hotkey") or "").strip() == CHALLENGER_HOTKEY:
                conv += C._alpha(r.get("conviction"))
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
        st["last_check"] = now.isoformat()
        save_state(st)
        return "skip"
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

    # ② 过线提醒：降频查进度（conviction+pools 两个重端点）。
    #    10 秒粒度下若每轮都查会撞 taostats 429；且过线提醒只需推一次，
    #    已推过就彻底不查。未推过则每 PROGRESS_CHECK_SEC 秒最多查一次。
    if not st["pushed"].get("over_line"):
        due = True
        since = _secs_since(st.get("last_progress_check"))
        if since is not None and since < PROGRESS_CHECK_SEC:
            due = False
        if due:
            st["last_progress_check"] = now.isoformat()
            conv, threshold, ratio = get_progress(cfg)
            if ratio is not None:
                st["last_ratio"] = ratio
                if ratio >= 1.0:
                    log("检测到 conviction 已过门槛（%.1f%%）但 owner 未变" % (ratio * 100))
                    if not nopush:
                        push_over_line(cfg, st, conv, threshold, ratio)
                    st["pushed"]["over_line"] = True
                    st["stage"] = "over_line"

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
