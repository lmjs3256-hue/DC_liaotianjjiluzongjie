# -*- coding: utf-8 -*-
"""登录态自动维持回归（v1.30.68 / 规则 v1.72）。

纯逻辑测试：mock _cdp_call，不连真实 CDP、不真登录、不改 config、不动浏览器。
验证三段式恢复（probe→heal→login）、登录态判定、退避、边界隔离。
"""
import os
import sys
import tempfile
from unittest import mock

import pipeline as P
import dtt_cdp_guard as G

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


ck(P.__version__ in ("1.30.68", "1.30.69", "1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77"), "版本号 v1.30.68+")

# ===== 1) 登录态判定：必须 apiStatus==200 =====
ck(G._login_ok({"ok": True, "hasSession": True, "apiStatus": 200}) is True, "token+API200 = 已登录")
ck(G._login_ok({"ok": True, "hasSession": False}) is False, "未注入 session = 未登录")
ck(G._login_ok({"ok": True, "hasSession": True}) is False, "有 session 无 apiStatus = 未登录")
ck(G._login_ok({"ok": True, "hasSession": True, "apiStatus": 401}) is False, "API401 = 未登录")
ck(G._login_ok({"ok": False, "hasSession": True, "apiStatus": 200}) is False, "probe失败 = 未登录")

# ===== 2) ensure_login 三段式：按调用序列模拟 =====
def run_seq(seq, load_creds=("a@b.c", "pwd")):
    """seq: _cdp_call 每次调用的返回 dict 列表；返回 (状态, 调用命令列表)。"""
    calls = []
    with mock.patch.object(G, "_cdp_call", side_effect=lambda cmd, **kw: (
            calls.append(cmd) or seq.pop(0))), \
         mock.patch.object(G, "_load_creds", return_value=load_creds), \
         mock.patch.object(G, "hide_dtt_window"):
        state = G.ensure_login(log=None)
    return state, calls

# 已登录：只 probe 一次，零写入
s, c = run_seq([{"ok": True, "hasSession": True, "apiStatus": 200}])
ck(s == "ok", "已登录返回 ok")
ck(c == ["probe"], "已登录只做 probe（幂等零副作用）")

# 未登录 → heal 注入凭证后恢复
s, c = run_seq([
    {"ok": True, "hasSession": False},
    {"ok": True},                                  # heal
    {"ok": True, "hasSession": True, "apiStatus": 200},
])
ck(s == "healed", "落盘凭证注入后恢复 = healed")
ck(c == ["probe", "heal", "probe"], "healed 调用序列 probe→heal→probe")

# 凭证过期 → 账号密码重登
s, c = run_seq([
    {"ok": True, "hasSession": False},
    {"ok": True},                                  # heal 无效
    {"ok": True, "hasSession": False},             # probe 仍失败
    {"ok": True, "renewed": True},                 # login 成功
    {"ok": True, "hasSession": True, "apiStatus": 200},
])
ck(s == "relogged", "凭证过期经账号密码重登 = relogged")
ck(c == ["probe", "heal", "probe", "login", "probe"], "relogged 含 login 且传凭据")

# 重登成功但 probe 仍失败 → failed
s, c = run_seq([
    {"ok": True, "hasSession": False}, {"ok": True},
    {"ok": True, "hasSession": False},
    {"ok": True, "renewed": True},
    {"ok": True, "hasSession": False},
])
ck(s == "failed", "重登后仍未登录 = failed")

# 无凭据 → no_creds，且不调 login
s, c = run_seq([
    {"ok": True, "hasSession": False}, {"ok": True},
    {"ok": True, "hasSession": False},
], load_creds=("", ""))
ck(s == "no_creds", "无账号密码 = no_creds")
ck("login" not in c, "无凭据不尝试 login")

# login 明确失败 → failed
s, c = run_seq([
    {"ok": True, "hasSession": False}, {"ok": True},
    {"ok": True, "hasSession": False},
    {"ok": False, "error": "登录页未渲染"},
])
ck(s == "failed", "login 返回失败 = failed")

# CDP 不可用 → cdp_down，零写入
s, c = run_seq([{"ok": False, "error": "cdp probe 超时"}])
ck(s == "cdp_down", "CDP 不通 = cdp_down")
ck(c == ["probe"], "cdp_down 只 probe，不 heal/login")

# login 凭据确实通过 env 传递（不打印）
_cred_seq = [
    {"ok": True, "hasSession": False},
    {"ok": True},                                   # heal
    {"ok": True, "hasSession": False},              # probe 仍失败
    {"ok": True, "renewed": True},                  # login
    {"ok": True, "hasSession": True, "apiStatus": 200},
]
with mock.patch.object(G, "_cdp_call", side_effect=lambda cmd, **kw: _cred_seq.pop(0)) as mcall, \
     mock.patch.object(G, "_load_creds", return_value=("user@x.com", "s3cret")), \
     mock.patch.object(G, "hide_dtt_window"):
    G.ensure_login(log=None)
    login_kw = [kw for (args, kw) in mcall.call_args_list if args[0] == "login"]
ck(bool(login_kw) and login_kw[0].get("extra_env", {}).get("DTT_LOGIN_EMAIL") == "user@x.com",
   "login 通过 env 传 DTT_LOGIN_EMAIL")
ck(bool(login_kw) and login_kw[0].get("extra_env", {}).get("DTT_LOGIN_PASSWORD") == "s3cret",
   "login 通过 env 传 DTT_LOGIN_PASSWORD")

# ===== 3) 配置读取：不硬编码凭据 =====
with tempfile.TemporaryDirectory() as td:
    old_file = G.__file__
    G.__file__ = os.path.join(td, "dtt_cdp_guard.py")
    try:
        with open(os.path.join(td, "config.json"), "w", encoding="utf-8") as f:
            f.write('{"dtt_email":" me@x.com ","dtt_password":"pw123"}')
        ck(G._load_creds() == ("me@x.com", "pw123"), "_load_creds 从 config.json 读取并 strip")
        os.remove(os.path.join(td, "config.json"))
        ck(G._load_creds() == ("", ""), "config 缺失时返回空凭据")
    finally:
        G.__file__ = old_file

# ===== 4) 环境清洗：畸形 PATH 与 node 目录 =====
with mock.patch.dict(os.environ, {"PATH": "D:;C:\\Windows;"}, clear=False):
    env = G._login_env()
parts = env.get("PATH", "").split(os.pathsep)
ck("D:" not in parts, "_login_env 清除孤立盘符 D:")
ck(any("nodejs" in p for p in parts), "_login_env 前置 node 目录")
ck(env.get("NODE_PATH", "").endswith("node_modules"), "_login_env 设置 NODE_PATH")

# ===== 5) 后台线程与开关存在 =====
ck(callable(G.login_watch_loop), "login_watch_loop 后台巡检入口存在")
ck(G._LOGIN_CHECK_INTERVAL >= 20, "巡检间隔有下限，避免高频探测")
ck(G._LOGIN_MAX_BACKOFF >= G._LOGIN_RETRY_BACKOFF, "退避上限不小于起点")
with open(G.__file__, encoding="utf-8") as f:
    src = f.read()
ck("DTT_AUTO_LOGIN" in src and "daemon=True" in src, "提供 DTT_AUTO_LOGIN 开关且后台线程为 daemon")
ck("threading.Thread" in src, "登录巡检在独立线程（不阻塞 Edge 主循环）")

# ===== 6) 边界隔离：实时推送取数脚本仍不登录/不注入 =====
import dtt_realtime_push as R
with open(R.__file__, encoding="utf-8") as f:
    rsrc = f.read()
ck("不登录" in rsrc or "不注入" in rsrc, "实时推送脚本保留不登录边界说明")
ck("DTT_LOGIN_EMAIL" not in rsrc and "dtt_password" not in rsrc,
   "实时推送脚本不含账号密码/自动登录逻辑（边界隔离）")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
sys.exit(1 if FAIL else 0)
