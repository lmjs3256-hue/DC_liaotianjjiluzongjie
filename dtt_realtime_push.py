#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DDT 实时推送（v1.30.64）：沿用现有登录，只把新事件 + 完整关键词名单推到本机控制台。

硬性边界（用户明确要求，规则文档 v1.68）：
  - 只连已开的 CDP（默认 127.0.0.1:9444）与已停在 dtt 的页面；
  - 不登录、不注入凭证、不写 localStorage、不 heal、不 leaveLoginPage、不 goto；
  - 不 hide_dtt_window、不启动 Edge、一轮结束不主动关闭浏览器；
  - 登录不在（页面非 dtt / 无有效 session / 401）只记「DDT 未登录」，下一轮再试。

接口（本机 8765，无登录头）：
  POST /api/social/keywords  {"keywords":[{"id","name","groups"}]}  全量覆盖
  POST /api/social/events    {"events":[{id,keyword_id,...}]}        按 id 去重

运行：python dtt_realtime_push.py [--once]
轮询间隔默认 30 秒，可用环境变量 DTT_REALTIME_INTERVAL 调整。
"""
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
LOG_PATH = os.path.join(HERE, "dtt_realtime.log")
INTERVAL = max(5, int(os.environ.get("DTT_REALTIME_INTERVAL", "30")))
NOTE_RE = re.compile(r"备注[:：]\s*(.+)$")
CHANNEL_NOTE_RE = re.compile(r"^\d+(?:[,&]\d+)*$")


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
    node = os.path.join(skill, "node_modules", ".bin", "node")
    if not os.path.exists(node):
        node = "node"
    env = dict(os.environ)
    env["NODE_PATH"] = os.path.join(skill, "node_modules")
    env["DTT_CDP_PORT"] = os.environ.get("DTT_CDP_PORT", "9444")
    args = [node, os.path.join(here, "dtt_cdp.js"), "realtime",
            json.dumps(cursor, ensure_ascii=False) if cursor else ""]
    # 只隐藏 node 控制台，避免轮询闪窗；不隐藏 Edge GUI，也不碰登录/导航。
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.run(args, cwd=here, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=90,
                          creationflags=flags)
    out = (proc.stdout or "").strip()
    if not out:
        raise RuntimeError("dtt realtime 无输出：%s" % (proc.stderr or "")[:200])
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
    """一轮：取数 → 推关键词 → 推新事件 → 更新游标。返回是否完成一轮。"""
    cursor = load_cursor()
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

    try:
        kw_res = post_json(KW_URL, kw_payload)
    except Exception as e:
        log("关键词推送失败：%s" % e)
        return False
    if not kw_res.get("ok"):
        log("关键词推送被拒：%s" % str(kw_res)[:200])
        return False

    first_run = cursor is None
    events = data.get("events") or []
    mapped = [m for m in (map_event(e, keyword_names, platform_map) for e in events) if m]
    if first_run:
        log("首次运行：已推送关键词 %d 个；只记录游标不推历史事件 %d 条" % (len(kw_payload["keywords"]), len(mapped)))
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
        log("事件推送 %d 条：%s（响应 ok=%s）" % (len(mapped), decisions or ev_res, ev_res.get("ok")))
    else:
        log("本轮无新事件（关键词已全量覆盖 %d 个）" % len(kw_payload["keywords"]))

    save_cursor(data.get("cursor"))
    return True


def main():
    once = "--once" in sys.argv[1:]
    log("DDT 实时推送启动：%s，间隔 %ds，游标 %s" % (BASE, INTERVAL, CURSOR_PATH))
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


if __name__ == "__main__":
    main()
