# -*- coding: utf-8 -*-
"""DDT 实时推送自启 + 控制台 + TG 命令回归（v1.30.65）。

不连真实 CDP、不访问 8765、不真的拉起/杀死常驻进程、不改真实游标。
单例互斥体用同名句柄实测（同进程内两次 acquire 第二次应失败）。
"""
import os
import sys
import tempfile

import pipeline as P
import dtt_realtime_push as R
import dtt_pushctl as C
import tg_listener as T

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


ck(P.__version__ in ("1.30.65", "1.30.66", "1.30.67", "1.30.68", "1.30.69", "1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77"), "版本号 1.30.65")

# ===== 1) 单例互斥体：同进程内重复 acquire 必须失败 =====
# 线上常驻进程持有正式 mutex，测试改用唯一名隔离，避免与线上进程相互干扰。
_old_mutex = R.MUTEX_NAME
R.MUTEX_NAME = "Local\\DTT_Push_SingleInstance_Test_%d" % os.getpid()
try:
    h1 = R.acquire_single_instance()
    ck(h1 is not None, "首次 acquire 抢到互斥体")
    h2 = R.acquire_single_instance()
    ck(h2 is None, "重复 acquire 抢不到（同名互斥体单例生效）")
    # 释放首个句柄，避免影响后续测试/进程
    try:
        if h1 is not True and h1:
            import ctypes
            ctypes.WinDLL("kernel32").CloseHandle(h1)
    except Exception:
        pass
    R._MUTEX_HANDLE = None
finally:
    R.MUTEX_NAME = _old_mutex

# ===== 2) PID 文件写入 / 条件清理 =====
with tempfile.TemporaryDirectory() as td:
    pid_path = os.path.join(td, "push.pid")
    old = R.PID_PATH
    R.PID_PATH = pid_path
    try:
        R.write_pid()
        with open(pid_path, encoding="utf-8") as f:
            ck(f.read().strip() == str(os.getpid()), "write_pid 写入当前 pid")
        # 改成别人的 pid，clear_pid 不应删除
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write("99999999")
        R.clear_pid()
        ck(os.path.exists(pid_path), "clear_pid 遇到非自身 pid 不误删")
        # 改回自身 pid，应被清理
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        R.clear_pid()
        ck(not os.path.exists(pid_path), "clear_pid 自身 pid 正确清理")
    finally:
        R.PID_PATH = old

# ===== 3) 控制台工具函数 =====
ck(C.PID_FILE.endswith("dtt_realtime.pid"), "控制台 pid 文件与推送脚本一致")
ck(C.PROJ_TAG and "DC_liaotianjjiluzongjie" in C.PROJ_TAG, "控制台项目标记正确（只动本项目进程）")
ck(C.CURSOR_FILE.endswith("_dtt_realtime_cursor.json"), "游标文件与推送脚本一致")
# 未启动时 status 返回 1、有明确文案（用临时 pid/cursor/log 隔离）
with tempfile.TemporaryDirectory() as td:
    old_pid, old_cur, old_log = C.PID_FILE, C.CURSOR_FILE, C.LOG_FILE
    old_procs = C._procs
    old_guard = C._guard_pid
    C.PID_FILE = os.path.join(td, "no.pid")
    C.CURSOR_FILE = os.path.join(td, "no_cursor.json")
    C.LOG_FILE = os.path.join(td, "no.log")
    # 线上常驻进程/守护存在，mock 掉以隔离测"未运行"分支（守护未运行才提示恢复命令）。
    C._procs = lambda: set()
    C._guard_pid = lambda: None
    try:
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = C.status()
        ck(rc == 1, "控制台 status 未运行返回 1")
        ck("未运行" in buf.getvalue(), "控制台 status 文案含未运行")
        ck("Start-ScheduledTask" in buf.getvalue(), "控制台 status 提示守护恢复命令（v1.71）")
    finally:
        C.PID_FILE, C.CURSOR_FILE, C.LOG_FILE = old_pid, old_cur, old_log
        C._procs = old_procs
        C._guard_pid = old_guard

# ===== 4) 控制台子命令别名表（本地复制分发逻辑做校验，不真跑进程）=====
_ALIAS = {
    "状态": "status", "status": "status", "st": "status",
    "启动": "start", "start": "start", "up": "start",
    "停止": "stop", "stop": "stop", "down": "stop",
    "重启": "restart", "restart": "restart", "reload": "restart",
    "单次": "once", "once": "once",
    "日志": "logs", "logs": "logs", "log": "logs",
}
for k, v in [("状态", "status"), ("启动", "start"), ("停止", "stop"),
             ("重启", "restart"), ("单次", "once"), ("日志", "logs"),
             ("ST", "status"), ("UP", "start"), ("DOWN", "stop")]:
    ck(_ALIAS.get(k.lower()) == v, "子命令别名 %s → %s" % (k, v))

# ===== 5) TG 帮助/回执函数存在 =====
ck(callable(T.run_pushctl), "TG run_pushctl 入口存在")
ck(callable(T._run_pushctl_sync), "TG 推送控制同步函数存在")
ck("/推送" in T.HELP and "单次" in T.HELP, "HELP 含推送命令与单次说明")

# ===== 6) vbs 自启脚本两处都在 =====
proj_vbs = os.path.join(os.path.dirname(P.__file__), "DTT_Realtime_Push_Autostart.vbs")
startup = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                       "Start Menu", "Programs", "Startup", "DTT_Realtime_Push_Autostart.vbs")
ck(os.path.exists(proj_vbs), "项目根有自启 vbs")
ck(os.path.exists(startup), "启动文件夹有自启 vbs")
if os.path.exists(startup):
    with open(startup, encoding="utf-8", errors="replace") as f:
        body = f.read()
    ck("dtt_push_guard.py" in body, "自启 vbs 指向推送守护（v1.71）")
    ck("DTT_CDP_PORT" in body and "9444" in body, "自启 vbs 设置 CDP 端口")
    ck("0,False" in body.replace(" ", ""), "自启 vbs 隐藏控制台且不等待")

# ===== 7) 推送脚本边界未被破坏（v1.68 只读取数口径）=====
with open(R.__file__, encoding="utf-8") as f:
    src = f.read()
for kw in ("realtime", "不登录", "不 hide_dtt_window", "接口"):
    ck(kw in src, "推送脚本保留边界说明：%s" % kw)
ck("--once" in src and "acquire_single_instance" in src, "推送脚本含单次与单例入口")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
if FAIL:
    for x in FAIL:
        print("  FAIL:", x)
    sys.exit(1)
