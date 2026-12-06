# -*- coding: utf-8 -*-
"""v1.30.25 回归：dtt 会话失效时优先走真人 Edge CDP 自动登录。

不实际登录 dtt（避免测试污染真实会话），只 mock 通道并校验调用顺序/结果透传。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import community_fetch as CF

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, detail)


# ---- 1. CDP 脚本包含 login 命令与环境变量读取 ----
js = open(CF._CDP_SCRIPT, encoding="utf-8").read()
check("cdp脚本含login命令", "cmd === 'login'" in js)
check("login读环境变量账号", "DTT_LOGIN_EMAIL" in js and "DTT_LOGIN_PASSWORD" in js)
check("login落盘新会话", "dtt_session_localStorage.json" in js and "renewed: true" in js)
check("login做服务端API校验", "api/events/list" in js and "verified" in js)
# v1.30.38：session 注入后页面仍停在 /login 会反复显示登录窗口，取数/登录后要切回首页
check("取数与登录后自动离开登录页", js.count("await leaveLoginPage(page)") >= 4,
      str(js.count("await leaveLoginPage(page)")))
check("仅有效会话才切首页", "u.pathname !== '/login'" in js
      and "s.expiresAt && Date.now() > s.expiresAt" in js)

# ---- 2. _run_cdp 传 extra_env ----
orig_run_cdp = CF._run_cdp
seen = {}


def mock_run_cdp(cmd, *a, **kw):
    seen["cmd"] = cmd
    seen["env"] = kw.get("extra_env")
    return {"ok": True, "renewed": True, "email": "u@example.com"}


CF._run_cdp = mock_run_cdp
CF.cdp_available = lambda cfg=None, timeout=3: True
cfg = {"dtt_email": "u@example.com", "dtt_password": "p"}
r = CF.cdp_login(cfg, log=lambda *_: None)
check("cdp_login调用login命令", seen.get("cmd") == "login", str(seen))
check("cdp_login传账号密码到env", seen.get("env", {}).get("DTT_LOGIN_EMAIL") == "u@example.com"
      and seen.get("env", {}).get("DTT_LOGIN_PASSWORD") == "p", str(seen.get("env")))
check("cdp_login成功返回via=cdp", r.get("ok") and r.get("via") == "cdp", str(r))

# ---- 3. CDP 不可用时 cdp_login 明确失败，不抛异常 ----
CF.cdp_available = lambda cfg=None, timeout=3: False
r = CF.cdp_login(cfg, log=lambda *_: None)
check("CDP不可用明确失败", not r.get("ok") and "CDP" in r.get("reason", ""), str(r))

# ---- 4. auto_login 优先调 cdp_login，CDP 成功时不再走自动化浏览器 ----
orig_cdp_login = CF.cdp_login
calls = []


def mock_cdp_login(cfg=None, log=print):
    calls.append("cdp")
    return {"ok": True, "email": "u@example.com", "via": "cdp"}


def mock_run_cli_should_not_run(*a, **kw):
    calls.append("cli")
    raise AssertionError("CDP 成功时不应回退自动化浏览器")


CF.cdp_login = mock_cdp_login
CF._run_cli = mock_run_cli_should_not_run
r = CF.auto_login(cfg, log=lambda *_: None)
check("auto_login优先CDP且不回退", calls == ["cdp"] and r.get("ok"), str(calls))

# ---- 5. CDP 失败时 auto_login 回退自动化通道 ----
calls.clear()


def mock_cdp_login_fail(cfg=None, log=print):
    calls.append("cdp")
    return {"ok": False, "reason": "CDP 端口不可用"}


CF.cdp_login = mock_cdp_login_fail
CF._run_cli = lambda *a, **kw: {"ok": True, "already": True}
r = CF.auto_login(cfg, log=lambda *_: None)
check("CDP失败回退自动化", calls[0] == "cdp" and r.get("ok"), str(calls) + " " + str(r))

CF._run_cdp = orig_run_cdp
CF.cdp_login = orig_cdp_login
print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
