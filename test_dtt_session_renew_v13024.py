#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.24 回归：dtt 会话过期不能被误判为「已登录」。

修复点：
  1) auto_login 只判断 token 存在就 early return，过期 token 被当成已登录；
  2) restore_session 把过期存档 import 回浏览器，污染后续自动登录；
  3) 自动续期成功后没有 save_session，凭证文件永远是旧的；
  4) CDP 取数无条件注入旧存档，覆盖真人 Edge 里可能仍有效的登录态。
"""
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import community_fetch as CF

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print("PASS", name)
    else:
        failed += 1
        print("FAIL", name, detail)


# --- 1) 自动登录必须校验 expiresAt ---
check("auto_login 过期 token 不再 early return",
      "!(sess0.expiresAt && Date.now() > sess0.expiresAt)" in CF._JS_LOGIN)
check("auto_login 会清理过期 token",
      "localStorage.removeItem('session')" in CF._JS_LOGIN)

# --- 2) 自动续期成功后立刻落盘 ---
orig_run_cli = CF._run_cli
orig_save = CF.save_session
orig_cdp_login = CF.cdp_login
saved_calls = []
try:
    # v1.30.25 起 auto_login 先试真人 Edge CDP；老测试只 mock 了 _run_cli。
    # 若此刻真人 Edge CDP 恰好通畅，会走真实 CDP 分支导致 save_session 不被调用 →
    # 测试 flaky。这里显式让 CDP 登录失败，稳定走被测的 _run_cli 回退分支。
    CF.cdp_login = lambda *a, **kw: {"ok": False, "reason": "test: CDP disabled"}
    CF._run_cli = lambda *a, **kw: {"ok": True, "renewed": True, "email": "user@example.com"}
    CF.save_session = lambda cfg=None, log=print: (saved_calls.append(cfg), {"ok": True})[1]
    res = CF.auto_login({"dtt_email": "user@example.com", "dtt_password": "dummy"},
                        log=lambda *_: None)
finally:
    CF._run_cli = orig_run_cli
    CF.save_session = orig_save
    CF.cdp_login = orig_cdp_login
check("auto_login 返回成功", res.get("ok") is True, res)
check("auto_login 成功后保存会话", len(saved_calls) == 1, saved_calls)

# --- 3) 过期存档不允许 import 回浏览器 ---
orig_ck, orig_st = CF._COOKIES_FILE, CF._STORAGE_FILE
orig_cmd = CF._run_cli_cmd
with tempfile.TemporaryDirectory() as td:
    ck = os.path.join(td, "cookies.json")
    st = os.path.join(td, "storage.json")
    expired = int(time.time() * 1000) - 60_000
    with open(ck, "w", encoding="utf-8") as f:
        json.dump({"ok": True}, f)
    with open(st, "w", encoding="utf-8") as f:
        json.dump({"session": json.dumps({"token": "expired", "expiresAt": expired}),
                   "user": "{}"}, f)
    CF._COOKIES_FILE, CF._STORAGE_FILE = ck, st
    CF._run_cli_cmd = lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError("过期存档不应触发 cookies/storage import"))
    try:
        rr = CF.restore_session(log=lambda *_: None)
    finally:
        CF._COOKIES_FILE, CF._STORAGE_FILE = orig_ck, orig_st
        CF._run_cli_cmd = orig_cmd
check("过期存档被拒绝", rr.get("ok") is False, rr)
check("拒绝原因明确", "过期" in rr.get("reason", ""), rr)

# --- 4) CDP 不覆盖有效会话，也不注入过期存档 ---
with open(os.path.join(HERE, "dtt_cdp.js"), encoding="utf-8") as f:
    js = f.read()
check("CDP 识别当前会话有效性", "curValid" in js)
check("CDP 识别存档有效性", "injValid" in js)
check("CDP 只在当前无效时注入", "if (!curValid && injValid)" in js)

print("== v1.30.24 dtt 会话续期回归：%d passed, %d failed ==" % (passed, failed))
sys.exit(1 if failed else 0)
