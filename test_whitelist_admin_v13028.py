#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.28：TG 白名单模式 + 管理员授权命令回归。

覆盖：
  1) 开放/白名单模式判定（含旧配置兼容）；
  2) 管理员恒放行、非白名单被拒；
  3) /白名单 添加/删除/列表/开启/关闭 仅管理员可用；
  4) 支持数字 ID、回复目标消息、@用户名；
  5) handle 分发优先拦下白名单命令，不误触裸编号投研。
测试全程用内存配置，绝不写真实 config.json。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_listener as L
import pipeline as P

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, extra)


ADMIN = "8718869849"
BASE = {"whitelist_mode": True, "tg_admin_ids": [ADMIN],
        "allowed_user_ids": [ADMIN], "telegram_bot_token": "dummy"}


def setup(cfg=None):
    """内存配置 + 捕获回执/写盘，避免碰真实 config.json。"""
    state = {"cfg": dict(cfg if cfg is not None else BASE),
             "sent": [], "saved": []}

    def load():
        return dict(state["cfg"])

    def save(cfg):
        state["saved"].append(dict(cfg))
        state["cfg"] = dict(cfg)
        P._CFG = dict(cfg)

    def send(chat_id, text, markup=None, retries=1):
        state["sent"].append(str(text))

    state["load"], state["save"], state["send"] = load, save, send
    L.P.load_config = load
    L._save_config = save
    L.safe_send = send
    P._CFG = dict(state["cfg"])
    return state


def last(state):
    return state["sent"][-1] if state["sent"] else ""


# ---- 1) 模式判定 ----
print("== 1) 模式判定 ==")
s = setup()
check("显式白名单开启", L._whitelist_enabled(s["cfg"]) is True)
s2 = setup({"allowed_user_ids": ["123"], "telegram_bot_token": "dummy"})
check("旧配置非空名单=白名单", L._whitelist_enabled(s2["cfg"]) is True)
s3 = setup({"whitelist_mode": False, "allowed_user_ids": [],
            "telegram_bot_token": "dummy"})
check("关闭且空名单=开放", L._whitelist_enabled(s3["cfg"]) is False)

# ---- 2) 权限判定 ----
print("== 2) 权限判定 ==")
s = setup()
check("管理员被放行", L._is_allowed(ADMIN, s["cfg"]) is True)
check("白名单成员被放行", L._is_allowed("555", dict(s["cfg"], allowed_user_ids=[ADMIN, "555"])) is True)
check("外人被拒", L._is_allowed("999", s["cfg"]) is False)
check("开放模式全放行", L._is_allowed("999", {"whitelist_mode": False}) is True)
check("回调列表=白名单成员+管理员",
      set(L._current_allowed_users(dict(s["cfg"], allowed_user_ids=["555"]))) == {ADMIN, "555"})
check("开放模式回调不拦截", L._current_allowed_users({"whitelist_mode": False}) == [])

# ---- 3) 仅管理员可管理 ----
print("== 3) 仅管理员可管理 ==")
s = setup()
L._whitelist_command("/白名单 添加 999", "c1", "999")
check("非管理员添加被拒", "仅管理员" in last(s) and not s["saved"])
L._whitelist_command("/白名单 列表", "c1", "777")
check("非管理员列表被拒", "仅管理员" in last(s) and not s["saved"])

# ---- 4) 增删改列表 ----
print("== 4) 增删改列表 ==")
s = setup()
L._whitelist_command("/白名单 添加 555", "c1", ADMIN)
check("数字ID添加成功", "555" in s["cfg"]["allowed_user_ids"] and "✅" in last(s))
check("添加后仍是白名单模式", s["cfg"]["whitelist_mode"] is True)
L._whitelist_command("/白名单 添加 555", "c1", ADMIN)
check("重复添加有提示", "已在白名单" in last(s))
L._whitelist_command("/白名单 删除 555", "c1", ADMIN)
check("数字ID删除成功", "555" not in s["cfg"]["allowed_user_ids"] and "✅" in last(s))
L._whitelist_command("/白名单 删除 555", "c1", ADMIN)
check("重复删除有提示", "不在白名单" in last(s))
L._whitelist_command("/白名单 列表", "c1", ADMIN)
check("列表含模式与管理员", "白名单模式：开启" in last(s) and ADMIN in last(s))

# ---- 5) 回复目标 / @用户名 ----
print("== 5) 回复目标 / @用户名 ==")
s = setup()
msg = {"reply_to_message": {"from": {"id": 666}}}
L._whitelist_command("/白名单 添加", "c1", ADMIN, msg)
check("回复消息自动取对方ID", "666" in s["cfg"]["allowed_user_ids"], str(s["cfg"]))

s = setup()
_orig_api = L.tg_api
L.tg_api = lambda token, method, params, timeout=10: {"ok": True, "result": {"id": 777}}
try:
    L._whitelist_command("/白名单 添加 @alice", "c1", ADMIN)
    check("@用户名解析为ID", "777" in s["cfg"]["allowed_user_ids"], str(s["cfg"]))
finally:
    L.tg_api = _orig_api

# ---- 6) 开关切换 ----
print("== 6) 开关切换 ==")
s = setup()
L._whitelist_command("/白名单 关闭", "c1", ADMIN)
check("关闭白名单", s["cfg"]["whitelist_mode"] is False and L._is_allowed("999", s["cfg"]) is True)
L._whitelist_command("/白名单 开启", "c1", ADMIN)
check("重开白名单", s["cfg"]["whitelist_mode"] is True and L._is_allowed("999", s["cfg"]) is False)
L._whitelist_command("/wl", "c1", ADMIN)
check("裸命令给用法", "/白名单 列表" in last(s))

# ---- 7) handle 分发 ----
print("== 7) handle 分发 ==")
s = setup()
L.handle("/白名单 添加 888", "c1", ADMIN, None)
check("handle 转交白名单命令", "888" in s["cfg"]["allowed_user_ids"])
check("未误触其他指令", len(s["saved"]) == 1 and "✅" in last(s))

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
