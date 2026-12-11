# -*- coding: utf-8 -*-
"""DDT 实时推送回归（v1.30.64）：只读取数、两个本地接口、本地游标增量、不登录不跳转不藏窗口。

不连真实 CDP、不访问 8765、不写真实游标/日志。
"""
import io
import json
import os
import sys

import pipeline as P
import dtt_realtime_push as R

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


ck(P.__version__ in ("1.30.64", "1.30.65", "1.30.66"), "版本号 1.30.64+")

# ===== 1) 原串 → author_name / channel_netuids =====
for author, want_name, want_ids in [
    ("const,备注:66", "const", [66]),
    ("xcolwell,备注:66", "xcolwell", [66]),
    ("qbittensorlabs,备注:63,48", "qbittensorlabs", [63, 48]),
    ("consttt,备注:const", "consttt", []),
    ("TTedu@TTeduSubnet", "TTedu@TTeduSubnet", []),
    ("", "", []),
]:
    got_name, got_ids = R.parse_author(author)
    ck(got_name == want_name and got_ids == want_ids,
       "author 解析 %r → (%r, %r)" % (author, got_name, got_ids))

# ===== 2) 事件字段映射 =====
kw = {"kw_const": "const", "kw_sn66": "SN66"}
plats = {"plt_twitter": "twitter", "plt_discord": "discord"}
ev = {
    "id": "evt_123", "keywordId": "kw_const", "platformId": "plt_twitter",
    "author": "xcolwell,备注:66", "content": "SN66 主网上线", "occurredAt": 1796884159000,
    "sourceUrl": "https://x.com/foo/status/1",
}
mapped = R.map_event(ev, kw, plats)
ck(mapped == {
    "id": "evt_123", "keyword_id": "kw_const", "keyword_name": "const",
    "platform": "twitter", "content": "SN66 主网上线", "author": "xcolwell,备注:66",
    "author_name": "xcolwell", "channel_netuids": [66],
    "occurred_at": 1796884159000, "source_url": "https://x.com/foo/status/1",
}, "事件字段按控制台口径映射")
dc = R.map_event({
    "id": "evt_456", "keywordId": "kw_const", "platform": "discord",
    "author": "const,备注:66", "content": "看一下池子", "occurredAt": 1796884159000,
}, kw, plats)
ck(dc["platform"] == "discord" and dc["channel_netuids"] == [66] and dc["source_url"] == "",
   "Discord 事件频道号与空 source_url")

# ===== 3) run_once：首次只推关键词+记游标，不推历史事件 =====
DATA = {
    "ok": True,
    "keywords": [{"id": "kw_const", "name": "const", "groups": ["sn66"]}],
    "platforms": [{"id": "plt_twitter", "code": "twitter"}],
    # v1.70：事件只推 Const，故这里用 Const 本人事件（其余字段沿用 ev）
    "events": [dict(ev, author="consttt,备注:const")],
    "cursor": {"timestamp": 1796884159000, "id": "evt_123"},
}
old_log = R.log
R.log = lambda msg: None
try:
    calls = []
    saved = []
    old_load, old_fetch, old_post, old_save = R.load_cursor, R.fetch_realtime, R.post_json, R.save_cursor
    # v1.70：关键词签名读写必须 mock，否则污染真实 exports/_dtt_realtime_kw_sig.json
    old_kwload, old_kwsave = R.load_kw_sig, R.save_kw_sig
    R.load_kw_sig = lambda: None
    R.save_kw_sig = lambda sig: None
    R.load_cursor = lambda: None
    R.fetch_realtime = lambda cur: DATA
    R.post_json = lambda url, payload: (calls.append((url, payload)) or {"ok": True})
    R.save_cursor = lambda cur: saved.append(cur)
    try:
        ck(R.run_once() is True, "首次运行完成一轮")
        ck(len(calls) == 1 and calls[0][0] == R.KW_URL, "首次只 POST 关键词接口")
        ck(calls[0][1]["keywords"][0]["groups"] == ["sn66"], "关键词 groups 原样透传")
        ck(saved == [DATA["cursor"]], "首次记录游标")
    finally:
        R.load_cursor, R.fetch_realtime, R.post_json, R.save_cursor = old_load, old_fetch, old_post, old_save

    # ===== 4) 正常轮：关键词 + 事件都推，游标更新 =====
    calls = []
    saved = []
    R.load_cursor = lambda: {"timestamp": 1796884000000, "id": "evt_old"}
    R.fetch_realtime = lambda cur: DATA
    R.post_json = lambda url, payload: (calls.append((url, payload)) or {"ok": True, "results": [
        {"id": "evt_123", "decision": "buy", "netuid": 66}]})
    R.save_cursor = lambda cur: saved.append(cur)
    try:
        ck(R.run_once() is True, "正常轮完成")
        ck([u for u, _ in calls] == [R.KW_URL, R.EV_URL], "先推关键词、再推事件")
        ck(calls[1][1]["events"][0]["id"] == "evt_123", "事件负载 id 正确")
        ck(saved == [DATA["cursor"]], "正常轮更新游标")
    finally:
        R.load_cursor, R.fetch_realtime, R.post_json, R.save_cursor = old_load, old_fetch, old_post, old_save

    # ===== 5) 登录不在：只记日志，不推送 =====
    logs = []
    R.log = lambda msg: logs.append(msg)
    calls = []
    R.load_cursor = lambda: {"timestamp": 1, "id": "x"}
    R.fetch_realtime = lambda cur: {"ok": False, "authExpired": True, "error": "DDT 未登录"}
    R.post_json = lambda url, payload: (calls.append(url) or {"ok": True})
    try:
        ck(R.run_once() is False, "未登录轮跳过")
        ck(not calls, "未登录不推任何接口")
        ck(any("DDT 未登录" in m for m in logs), "日志明确记 DDT 未登录")
    finally:
        R.log = old_log
        R.load_cursor, R.fetch_realtime, R.post_json = old_load, old_fetch, old_post
finally:
    R.log = old_log
    R.load_kw_sig, R.save_kw_sig = old_kwload, old_kwsave

# ===== 6) fetch_realtime 只调 realtime 命令，带游标，不碰登录/导航 =====
class _FakeProc:
    stderr = b""
    returncode = 0

seen = {}
def _fake_run(args, **kw):
    seen["args"] = args
    seen["kw"] = kw
    # v1.30.66：fetch_realtime 改为 stdout 重定向到文件句柄，需往句柄写内容。
    fh = kw.get("stdout")
    if fh is not None:
        try:
            fh.write(json.dumps({"ok": True}).encode("utf-8"))
        except Exception:
            pass
    return _FakeProc()
old_run = R.subprocess.run
R.subprocess.run = _fake_run
try:
    R.fetch_realtime({"timestamp": 123, "id": "evt_old"})
finally:
    R.subprocess.run = old_run
ck("realtime" in seen["args"], "子进程调用 dtt_cdp.js realtime")
ck(json.loads(seen["args"][-1]) == {"timestamp": 123, "id": "evt_old"}, "游标作为 realtime 参数传入")
ck(all(x not in seen["args"] for x in ("heal", "login", "goto")), "不调用登录/自愈命令")

# ===== 7) 静态边界：Python 与 JS 的 realtime 路径都不含禁用动作 =====
py_src = open(R.__file__, encoding="utf-8").read()
for bad in ("hide_dtt_window(", "leaveLoginPage(", "page.goto(", "browser.close()"):
    ck(bad not in py_src, "Python 实时推送不含 %s" % bad)

js_path = os.path.join(os.path.dirname(R.__file__), "dtt_cdp.js")
js_src = open(js_path, encoding="utf-8").read()
start = js_src.index("async function realtime(")
end = js_src.index("// v1.30.25", start)
realtime_src = js_src[start:end]
for bad in ("page.goto(", "leaveLoginPage(", "heal(", "localStorage.setItem", "browser.close()",
            "DTT_LOGIN", "dtt_session_localStorage"):
    ck(bad not in realtime_src, "JS realtime 不含 %s" % bad)
ck("connectOverCDP" in realtime_src and "'dtt.bigcatking.cc'" in realtime_src,
   "JS realtime 只连现有 CDP 与已打开 dtt 页面")

# ===== 8) post_json 无登录头、纯本机 JSON =====
class _FakeResp:
    def read(self):
        return b'{"ok":true,"count":1}'
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False

captured = {}
def _fake_urlopen(req, timeout=None):
    captured["url"] = req.full_url
    captured["headers"] = dict(req.header_items())
    captured["body"] = req.data.decode("utf-8")
    return _FakeResp()
old_urlopen = R.urllib.request.urlopen
R.urllib.request.urlopen = _fake_urlopen
try:
    res = R.post_json(R.KW_URL, {"keywords": []})
finally:
    R.urllib.request.urlopen = old_urlopen
ck(res.get("ok") is True, "post_json 解析响应")
ck(captured["url"].startswith("http://127.0.0.1:8765/"), "只推本机 8765")
ck(not any(k.lower() == "authorization" for k in captured["headers"]), "不带登录头")
ck(json.loads(captured["body"]) == {"keywords": []}, "请求体为 JSON")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
sys.exit(1 if FAIL else 0)
