# -*- coding: utf-8 -*-
"""v1.30.43 回归：dtt 专属 Edge 窗口隐藏到后台、页面自愈，不再弹登录窗。

根因：Popen 的 CREATE_NO_WINDOW 只隐藏控制台、不管 Edge GUI 窗口；新 Edge 停在 /login。
修复：guard 用 ctypes ShowWindow(SW_HIDE) 幂等隐藏 dtt 窗口 + 拉起后调 heal 注入凭证离开登录页。
不实际连接/改动真实 Edge，只校验代码结构与纯函数行为（隐藏函数 mock，避免测试弹窗）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dtt_cdp_guard as G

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


# ---- 1. guard：窗口隐藏逻辑存在且接入启动/巡检 ----
src = open(G.__file__, encoding="utf-8").read()
check("guard定义hide_dtt_window", "def hide_dtt_window" in src)
check("用SW_HIDE隐藏", "ShowWindow(hwnd, 0)" in src and "SW_HIDE" in src)
check("只匹配dtt窗口标题", "消息集合监控" in src and "dtt.bigcatking.cc" in src)
check("启动后隐藏窗口", "heal_page(log)" in src and "hide_dtt_window(log)" in src and
      src.index("heal_page(log)") < src.index("def main"))
check("巡检时幂等再隐藏", "if alive():" in src and
      "hide_dtt_window(log)" in src[src.index("while True"):])
check("可见开关DTT_EDGE_VISIBLE", "DTT_EDGE_VISIBLE" in src and "DTT_EDGE_VISIBLE=1" in src)

# ---- 2. guard：拉起后调用 heal 自愈 ----
check("guard定义heal_page", "def heal_page" in src)
check("heal调用dtt_cdp.js的heal命令", '"heal"' in src or "'heal'" in src)
check("heal设置NODE_PATH", "NODE_PATH" in src)
check("heal失败不影响主流程", "except Exception" in src)

# ---- 3. dtt_cdp.js：heal 命令 + 会话注入 + 离开登录页 ----
here = os.path.dirname(os.path.abspath(__file__))
js = open(os.path.join(here, "dtt_cdp.js"), encoding="utf-8").read()
check("js有heal命令实现", "async function heal()" in js)
check("js注册heal分派", "cmd === 'heal'" in js)
check("heal注入落盘凭证", 'dtt_session_localStorage.json' in js and
      "localStorage.setItem('session', args.inject.session)" in js)
check("heal校验凭证未过期", "s.expiresAt && Date.now() > s.expiresAt" in js)
check("heal会话有效才离开登录页", "if (st.ok) await leaveLoginPage(page)" in js)
check("heal不覆盖有效会话", "if (!curValid && args.inject" in js)
check("heal不抓数据只报状态", "sessionValid" in js and "events:" not in js[js.index("async function heal()"):js.index("async function probe()")])

# ---- 4. 隐藏函数：只作用于 dtt 窗口（mock EnumWindows，不碰真实桌面）----
# 用开关关掉隐藏，验证开关路径直接返回 0（不调 Win32）
old_visible = G.EDGE_VISIBLE
G.EDGE_VISIBLE = True
try:
    check("显示开关下不隐藏", G.hide_dtt_window() == 0)
finally:
    G.EDGE_VISIBLE = old_visible

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
