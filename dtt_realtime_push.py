#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DDT 实时推送（v1.30.66）：沿用现有登录，只把 Const 本人的新事件推到本机控制台。

硬性边界（用户明确要求，规则文档 v1.68 / v1.69 / v1.70）：
  - 只连已开的 CDP（默认 127.0.0.1:9444）与已停在 dtt 的页面；
  - 不登录、不注入凭证、不写 localStorage、不 heal、不 leaveLoginPage、不 goto；
  - 不 hide_dtt_window、不启动 Edge、一轮结束不主动关闭浏览器；
  - 登录不在（页面非 dtt / 无有效 session / 401）只记「DDT 未登录」，下一轮再试。

开机自启 + 单例（v1.69）：
  - 启动文件夹 DTT_Realtime_Push_Autostart.vbs 用 pythonw 后台拉起（见 dtt_pushctl.py）；
  - Windows 命名互斥体保证全局唯一，自启 + 手动不会双实例抢游标；
  - 写 dtt_realtime.pid 供控制台 status/stop 使用，退出时清理。

v1.70 调整（用户 12-12 要求）：DDT 源头无 WebSocket/SSE，做不到真·事件级实时，
改为缩短拉取间隔到 5 秒；事件只推 Const 本人（其余人物不推）；关键词名单改为
内容变化时才推（本地签名缓存），降低 8765 与 DDT 压力。既有边界全部不变。

接口（本机 8765，无登录头）：
  POST /api/social/keywords  {"keywords":[{"id","name","groups"}]}  仅在名单变化时推
  POST /api/social/events    {"events":[{id,keyword_id,...}]}        仅 Const 事件、按 id 去重

运行：python dtt_realtime_push.py [--once]
  --once 供控制台单次执行；常驻由 pythonw 后台或手动前台运行。
轮询间隔默认 30 秒（5 秒实测在本机不稳定，见 INTERVAL 注释），可用环境变量 DTT_REALTIME_INTERVAL 调整（下限 5 秒）。
"""
import atexit
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("DTT_REALTIME_BASE", "http://127.0.0.1:8765")
KW_URL = BASE + "/api/social/keywords"
EV_URL = BASE + "/api/social/events"
CURSOR_PATH = os.path.join(HERE, "exports", "_dtt_realtime_cursor.json")
KW_SIG_PATH = os.path.join(HERE, "exports", "_dtt_realtime_kw_sig.json")
LOG_PATH = os.path.join(HERE, "dtt_realtime.log")
PID_PATH = os.path.join(HERE, "dtt_realtime.pid")
# v1.70：DDT 无 WebSocket/SSE，只能缩短拉取间隔。默认仍 30 秒——实测 5 秒高频在
# 本机 pythonw 常驻进程下约 50 秒/node 子进程启动即 rc=5（CDP 连接资源恢复不过来），
# 30 秒间隔曾连续数小时稳定。要试更快用 DTT_REALTIME_INTERVAL 显式指定（下限 5）。
INTERVAL = max(5, int(os.environ.get("DTT_REALTIME_INTERVAL", "30")))
MUTEX_NAME = "Local\\DTT_Realtime_Push_SingleInstance"
NOTE_RE = re.compile(r"备注[:：]\s*(.+)$")
CHANNEL_NOTE_RE = re.compile(r"^\d+(?:[,&]\d+)*$")

_MUTEX_HANDLE = None   # 持有互斥体句柄，防止被 GC 释放锁


def acquire_single_instance():
    """Windows 命名互斥体单例：抢到返回句柄（调用方须持有到进程结束），抢不到返回 None。

    v1.69：开机自启 + TG 手动启动可能同时拉起，必须保证只有一个实例在推事件/写游标，
    否则两个进程各自按本地游标增量，会重复推送或游标互相覆盖。
    非 Windows 或 ctypes 异常时降级为「允许运行」，不阻断推送主业。
    """
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        h = k32.CreateMutexW(None, False, MUTEX_NAME)
        ERROR_ALREADY_EXISTS = 183
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            if h:
                k32.CloseHandle(h)
            return None
        _MUTEX_HANDLE = h
        return h
    except Exception as e:
        log("单例互斥体创建失败（降级为允许运行）：%s" % e)
        return True


def write_pid():
    """写当前进程 pid 供 dtt_pushctl.py status/stop 使用。"""
    try:
        with open(PID_PATH, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except Exception as e:
        log("写 PID 文件失败：%s" % e)


def clear_pid():
    """退出时仅当 pid 是自己的才删除，避免误删新实例写的 pid。

    Windows 不允许删除仍 being 打开的文件：必须先读完、退出 with 关掉句柄，
    再在块外 os.remove。若在 with 内删除会抛异常被吞，pid 文件残留 ->
    下次 status 误判「进程还在」（v1.30.65 实测并修复）。
    """
    try:
        with open(PID_PATH, "r", encoding="utf-8") as fh:
            mine = (fh.read() or "").strip() == str(os.getpid())
        if mine:
            os.remove(PID_PATH)
    except Exception:
        pass


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def load_cursor():
    """返回 {'timestamp': int, 'id': str}；文件不存在返回 None（首次运行）。"""
    try:
        with open(CURSOR_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict) and d.get("timestamp") is not None and d.get("id"):
            return {"timestamp": int(d["timestamp"]), "id": str(d["id"])}
    except FileNotFoundError:
        return None
    except Exception as e:
        log("读取游标失败（按首次运行处理）：%s" % e)
    return None


def save_cursor(cur):
    """原子落盘游标，避免半写文件。"""
    if not isinstance(cur, dict) or cur.get("timestamp") is None or not cur.get("id"):
        return
    try:
        os.makedirs(os.path.dirname(CURSOR_PATH), exist_ok=True)
        tmp = CURSOR_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"timestamp": int(cur["timestamp"]), "id": str(cur["id"])}, fh, ensure_ascii=False)
        os.replace(tmp, CURSOR_PATH)
    except Exception as e:
        log("保存游标失败：%s" % e)


def fetch_realtime(cursor):
    """调 dtt_cdp.js realtime，返回其 JSON；只读取数，不碰登录与窗口。"""
    here = os.path.dirname(os.path.abspath(__file__))
    skill = os.path.join(os.environ.get("USERPROFILE", ""), ".workbuddy", "skills",
                         "playwright-browser-use")
    # v1.30.66 修：绝不能回退到裸 "node"——pythonw 常驻进程的 PATH 里没有 node，
    # 会 rc=5 启动失败（前台 shell 有 PATH 所以之前没暴露）。按序取第一个存在的绝对路径。
    node_candidates = [
        os.path.join(skill, "node_modules", ".bin", "node"),
        r"C:\Program Files\nodejs\node.exe",
        os.path.join(os.environ.get("USERPROFILE", ""), ".workbuddy", "binaries",
                     "node", "versions", "22.23.4-6", "node.exe"),
    ]
    node = next((p for p in node_candidates if p and os.path.exists(p)), "node")
    env = dict(os.environ)
    env["NODE_PATH"] = os.path.join(skill, "node_modules")
    env["DTT_CDP_PORT"] = os.environ.get("DTT_CDP_PORT", "9444")
    args = [node, os.path.join(here, "dtt_cdp.js"), "realtime",
            json.dumps(cursor, ensure_ascii=False) if cursor else ""]
    # v1.30.66 修：pythonw 常驻进程下 capture_output 管道 + CREATE_NO_WINDOW 会
    # 让 node 子进程 rc=5、stdout 空（前台 shell 因环境不同不复现）。改为把 stdout
    # 重定向到临时文件再读，绕开管道，稳定可靠。不隐藏 Edge GUI、不碰登录/导航。
    # 不使用 CREATE_NO_WINDOW：在 DETACHED 父进程下该标志会让 node 子进程 stdio
    # 失效（rc=5、无输出）。pythonw 本就没有可见控制台，去掉不影响"不藏 Edge"。
    flags = 0
    import tempfile
    rc = -1
    err_tail = ""
    out = ""
    # v1.30.66：常驻 pythonw 进程下 node 子进程偶发 rc=5/空输出，重试最多 3 次
    # （同一时刻手动调用能成功，说明是间歇性 stdio/CDP 竞态，重试可覆盖）。
    for attempt in range(3):
        fd, tmp_out = tempfile.mkstemp(prefix="dtt_rt_", suffix=".json")
        os.close(fd)
        try:
            with open(tmp_out, "wb") as fh:
                rc = subprocess.run(args, cwd=here, env=env, stdout=fh,
                                    stderr=subprocess.PIPE, timeout=90,
                                    creationflags=flags).returncode
            with open(tmp_out, "r", encoding="utf-8", errors="replace") as fh:
                out = fh.read().strip()
        finally:
            try:
                os.remove(tmp_out)
            except Exception:
                pass
        if out:
            break
        time.sleep(1 + attempt)  # 1s / 2s 退避
    if not out:
        raise RuntimeError("dtt realtime 无输出（rc=%s，重试3次）：%s" % (rc, err_tail[:200]))
    data = json.loads(out)
    if not isinstance(data, dict):
        raise RuntimeError("dtt realtime 输出格式异常")
    return data


def post_json(url, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except Exception:
        return {"ok": False, "error": "非 JSON 响应: %s" % raw[:200]}


def parse_author(author):
    """拆 DDT author → (author_name, channel_netuids)。

    `xcolwell,备注:66` → ('xcolwell', [66])
    `qbittensorlabs,备注:63,48` → ('qbittensorlabs', [63, 48])
    `consttt,备注:const` → ('consttt', [])   人名备注不算频道
    """
    a = (author or "").strip()
    m = NOTE_RE.search(a)
    if not m:
        return a, []
    head = re.split(r"[,，]", a, 1)[0].strip()
    note = m.group(1).strip()
    if CHANNEL_NOTE_RE.match(note):
        return head, [int(x) for x in re.findall(r"\d+", note)]
    return head, []


def is_const_event(ev):
    """事件是否为 Const 本人发言（v1.70 用户明确：只推 Const 一个人）。

    dtt 里 const 有多种写法：const / consttt / const_reborn / const@const_reborn /
    `consttt,备注:const`。直接复刻 community_digest._key_author_hit 的**名字边界正则**
    （只针对 const 一个名字），能匹配这些变体且不误伤 constantly/constellation 之类。
    不套用 community_key_authors 默认名单——那会连 5gurl/fish/orange1004 一起推，
    用户只要 Const。正文提及不算（只有 author 字段命中才算本人发言）。
    """
    const_pat = r"(?<![a-z0-9])const(?:_[a-z0-9]+|tt|[0-9]{2,6})?(?![a-z])"
    author = str(ev.get("author") or "").lower()
    return bool(re.search(const_pat, author))


def kw_signature(keywords):
    """把关键词名单归一化成签名字符串；顺序无关，只比 id|name|groups。"""
    items = []
    for k in (keywords or []):
        if not k.get("id"):
            continue
        groups = sorted(str(g) for g in (k.get("groups") or []))
        items.append((str(k["id"]), str(k.get("name") or ""), tuple(groups)))
    return json.dumps(sorted(items), ensure_ascii=False, sort_keys=True)


def load_kw_sig():
    """读上次推送成功的关键词签名；文件缺失/损坏返回 None（视作需要推）。"""
    try:
        with open(KW_SIG_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        return d.get("sig") if isinstance(d, dict) else None
    except Exception:
        return None


def save_kw_sig(sig):
    """仅在关键词 POST 成功后写签名；原子替换避免半写。"""
    try:
        os.makedirs(os.path.dirname(KW_SIG_PATH), exist_ok=True)
        tmp = KW_SIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"sig": sig}, fh, ensure_ascii=False)
        os.replace(tmp, KW_SIG_PATH)
    except Exception as e:
        log("保存关键词签名失败：%s" % e)


def platform_code(ev, platform_map):
    raw = ev.get("platform") or ""
    pid = ev.get("platformId") or ""
    if pid and str(pid) in platform_map:
        return str(platform_map[str(pid)])
    if raw:
        return str(raw)
    return ""


def map_event(ev, keyword_names, platform_map):
    """把 DDT 事件转成控制台 /api/social/events 的字段口径。"""
    eid = str(ev.get("id") or "")
    if not eid:
        return None
    kid = str(ev.get("keywordId") or "")
    author = ev.get("author") or ""
    name, netuids = parse_author(author)
    try:
        occurred = int(ev.get("occurredAt") or 0)
    except (TypeError, ValueError):
        occurred = 0
    return {
        "id": eid,
        "keyword_id": kid,
        "keyword_name": str(keyword_names.get(kid, "") or ""),
        "platform": platform_code(ev, platform_map),
        "content": ev.get("content") or "",
        "author": author,
        "author_name": name,
        "channel_netuids": netuids,
        "occurred_at": occurred,
        "source_url": ev.get("sourceUrl") or "",
    }


def run_once():
    """一轮：取数 → 关键词(变化时)推 → Const 新事件推 → 更新游标。返回是否完成一轮。

    v1.70：① 关键词名单只在内容变化时推（本地签名缓存，首轮必推一次建基线）；
    ② 事件只推 Const 本人（其余人物丢弃）；③ 默认间隔 5 秒。其余边界不变。
    """
    cursor = load_cursor()
    first_run = cursor is None
    try:
        data = fetch_realtime(cursor)
    except Exception as e:
        log("实时取数异常：%s" % e)
        return False

    if not data.get("ok"):
        err = str(data.get("error") or "未知错误")
        if data.get("authExpired") or data.get("not_dtt") or "DDT 未登录" in err:
            log("DDT 未登录：%s" % err)
        else:
            log("实时取数失败：%s" % err)
        return False

    keywords = data.get("keywords") or []
    kw_payload = {"keywords": [
        {"id": str(k.get("id") or ""), "name": str(k.get("name") or ""),
         "groups": [str(g) for g in (k.get("groups") or [])]}
        for k in keywords if k.get("id")
    ]}
    keyword_names = {k["id"]: k["name"] for k in kw_payload["keywords"]}
    platform_map = {}
    for p in (data.get("platforms") or []):
        if isinstance(p, dict) and p.get("id"):
            platform_map[str(p["id"])] = p.get("code") or p.get("name") or ""

    # v1.70 ③：关键词只在内容变化时推。签名文件缺失/损坏/首轮 → 视作变化，必推一次建基线。
    sig = kw_signature(keywords)
    old_sig = load_kw_sig()
    if first_run or old_sig != sig:
        try:
            kw_res = post_json(KW_URL, kw_payload)
        except Exception as e:
            log("关键词推送失败：%s" % e)
            return False
        if not kw_res.get("ok"):
            log("关键词推送被拒：%s" % str(kw_res)[:200])
            return False
        save_kw_sig(sig)
        log("关键词名单已推送：%d 个（内容有变化）" % len(kw_payload["keywords"]))
    # 名单未变则跳过 POST，静默继续（5 秒一轮，不刷日志）

    # v1.70 ②：事件只推 Const 本人。
    events = data.get("events") or []
    const_events = [e for e in events if is_const_event(e)]
    mapped = [m for m in (map_event(e, keyword_names, platform_map) for e in const_events) if m]
    if first_run:
        log("首次运行：已推送关键词 %d 个；只记录游标不推历史事件（Const %d 条）" %
            (len(kw_payload["keywords"]), len(mapped)))
        save_cursor(data.get("cursor"))
        return True

    if mapped:
        try:
            ev_res = post_json(EV_URL, {"events": mapped})
        except Exception as e:
            log("事件推送失败：%s" % e)
            return False
        results = ev_res.get("results") or []
        decisions = {}
        for r in results:
            d = str(r.get("decision") or "?")
            decisions[d] = decisions.get(d, 0) + 1
        log("Const 事件推送 %d 条：%s（响应 ok=%s）" % (len(mapped), decisions or ev_res, ev_res.get("ok")))
    else:
        log("本轮无 Const 新事件")

    save_cursor(data.get("cursor"))
    return True


def main():
    once = "--once" in sys.argv[1:]
    # 常驻实例才抢单例锁：--once 是控制台下发的短任务，可能与常驻实例短暂并存，
    # 但它只跑一轮且不写游标之外状态，且与常驻共用同一游标文件——所以 --once 也要避免
    # 与常驻同时写游标。这里统一抢锁：抢不到说明已有实例在跑，单次任务直接跳过推送，
    # 由常驻实例继续负责，杜绝双实例重复推事件/游标竞争（v1.69）。
    if acquire_single_instance() is None:
        log("已有实时推送实例在运行，本进程退出（pid %d）" % os.getpid())
        return 3
    atexit.register(clear_pid)
    write_pid()
    log("DDT 实时推送启动：%s，间隔 %ds，游标 %s（pid %d）" %
        (BASE, INTERVAL, CURSOR_PATH, os.getpid()))
    try:
        while True:
            try:
                run_once()
            except KeyboardInterrupt:
                log("收到中断，退出")
                return
            except Exception as e:
                log("轮询异常（下一轮再试）：%s" % e)
            if once:
                return
            time.sleep(INTERVAL)
    finally:
        clear_pid()


if __name__ == "__main__":
    main()
