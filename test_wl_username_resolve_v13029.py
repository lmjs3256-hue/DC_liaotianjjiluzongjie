#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.29：@用户名 加白名单失败的诊断与本地反查回归。

起因：群里 `/白名单 添加 @O2Key` 报 `chat not found`，旧代码只 log「忽略」，
回执是泛泛的「请给数字ID/@用户名」，用户看不出哪里错。
Telegram Bot API 的 getChat(@用户名) 只能解析公开频道/群组或机器人已见过的用户。

覆盖：
  1) HTTPError 400 chat not found → 给可操作回执（三条做法），不崩溃；
  2) 机器人见过的 username 沉淀到缓存后，@用户名 零请求直接解析；
  3) 成功 getChat 也写缓存，重复添加不再请求；
  4) @用户名 失败但回复了对方消息 → 用回复对象兜底；
  5) getChat 返回 ok=false 也走同一诊断回执。
测试全程用内存配置，绝不写真实 config.json。
"""
import os
import sys
import urllib.error
from io import BytesIO

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_listener as L
import pipeline as P

PASS = FAIL = 0
ADMIN = "8718869849"
BASE = {"whitelist_mode": True, "tg_admin_ids": [ADMIN],
        "allowed_user_ids": [ADMIN], "telegram_bot_token": "dummy"}


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, extra)


def setup(cfg=None):
    state = {"cfg": dict(cfg if cfg is not None else BASE), "sent": [], "saved": []}

    def load():
        return dict(state["cfg"])

    def save(cfg):
        state["saved"].append(dict(cfg))
        state["cfg"] = dict(cfg)
        P._CFG = dict(cfg)

    def send(chat_id, text, markup=None, retries=1):
        state["sent"].append(str(text))

    L.P.load_config = load
    L._save_config = save
    L.safe_send = send
    P._CFG = dict(state["cfg"])
    L._TG_USERNAME_IDS.clear()
    return state


def last(state):
    return state["sent"][-1] if state["sent"] else ""


def http400():
    body = b'{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}'
    return urllib.error.HTTPError("u", 400, "Bad Request", {}, BytesIO(body))


# ---- 1) HTTPError chat not found → 明确回执 ----
print("== 1) chat not found 诊断回执 ==")
s = setup()
_orig = L.tg_api
L.tg_api = lambda *a, **kw: (_ for _ in ()).throw(http400())
try:
    L._whitelist_command("/白名单 添加 @O2Key", "c1", ADMIN)
    out = last(s)
    check("回执含 chat not found 原因", "chat not found" in out, out[:200])
    check("回执给三条做法", "回复对方" in out and "数字 ID" in out and "私聊" in out)
    check("失败不写配置", "O2Key" not in str(s["cfg"]))
finally:
    L.tg_api = _orig

# ---- 2) 见过的 username 沉淀后本地反查 ----
print("== 2) 本地 username→id 缓存反查 ==")
s = setup()
L._remember_username({"id": 666, "username": "O2Key"})
check("缓存沉淀去@转小写", L._TG_USERNAME_IDS.get("o2key") == "666")
called = []
L.tg_api = lambda *a, **kw: called.append(1) or {"ok": False}
try:
    L._whitelist_command("/白名单 添加 @O2Key", "c1", ADMIN)
    check("缓存命中直接加入", "666" in s["cfg"]["allowed_user_ids"], str(s["cfg"]))
    check("缓存命中零请求", not called)
finally:
    L.tg_api = _orig

# ---- 3) getChat 成功也写缓存 ----
print("== 3) 成功解析写缓存 ==")
s = setup()
L.tg_api = lambda *a, **kw: {"ok": True, "result": {"id": 777}}
try:
    L._whitelist_command("/白名单 添加 @alice", "c1", ADMIN)
    check("成功解析入名单", "777" in s["cfg"]["allowed_user_ids"])
    check("成功也缓存", L._TG_USERNAME_IDS.get("alice") == "777")
finally:
    L.tg_api = _orig

# ---- 4) @失败但回复了对方 → 回复对象兜底 ----
print("== 4) 回复对象兜底 ==")
s = setup()
L.tg_api = lambda *a, **kw: (_ for _ in ()).throw(http400())
try:
    msg = {"reply_to_message": {"from": {"id": 888, "username": "bob"}}}
    L._whitelist_command("/白名单 添加 @O2Key", "c1", ADMIN, msg)
    check("回复对象兜底加入", "888" in s["cfg"]["allowed_user_ids"], str(s["cfg"]))
finally:
    L.tg_api = _orig

# ---- 5) ok=false 也走诊断回执 ----
print("== 5) ok=false 诊断回执 ==")
s = setup()
L.tg_api = lambda *a, **kw: {"ok": False, "description": "Bad Request: chat not found"}
try:
    L._whitelist_command("/白名单 删除 @nobody", "c1", ADMIN)
    check("ok=false 给诊断回执", "chat not found" in last(s), last(s)[:200])
finally:
    L.tg_api = _orig

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
