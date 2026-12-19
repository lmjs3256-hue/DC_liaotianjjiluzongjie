# -*- coding: utf-8 -*-
"""DDT 实时推送守护托管 + 崩溃自动拉起回归（v1.30.67 / 规则 v1.71）。

纯静态 + 单例互斥体实测；不连真实 CDP、不访问 8765、不真的拉起/杀死常驻
进程、不改真实游标。单例互斥体用唯一名隔离，避免与线上守护进程相互干扰。
"""
import ctypes
import inspect
import os
import sys

import pipeline as P
import dtt_push_guard as G
import dtt_pushctl as C

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


ck(P.__version__ in ("1.30.67", "1.30.68", "1.30.69", "1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77"), "流水线版本 v1.30.67+")

# ===== 1) 守护常量与单实例互斥体 =====
ck(G.GUARD_MUTEX == "Local\\DTT_Push_Guard_SingleInstance", "守护互斥体名固定")
ck(os.path.basename(G.PUSH) == "dtt_realtime_push.py", "守护 owns 推送脚本")
ck(os.path.basename(G.PID_FILE) == "dtt_realtime.pid", "守护与控制台共用推送 pid 文件")
ck(os.path.basename(G.GUARD_PID_FILE) == "dtt_push_guard.pid", "守护独立 pid 文件")
ck(G.RESTART_DELAY == 10, "崩溃重拉延迟 10 秒")
ck(G.EXIT_RELOAD == 75, "热重载退出码 75")

_old_mutex = G.GUARD_MUTEX
G.GUARD_MUTEX = "Local\\DTT_Push_Guard_Test_%d" % os.getpid()
try:
    h1 = G.acquire_guard_mutex()
    ck(h1 is not None, "守护首次 acquire 抢到互斥体")
    h2 = G.acquire_guard_mutex()
    ck(h2 is None, "守护重复 acquire 抢不到（单例生效）")
    try:
        if h1 is not True and h1:
            ctypes.WinDLL("kernel32").CloseHandle(h1)
    except Exception:
        pass
finally:
    G.GUARD_MUTEX = _old_mutex

# ===== 2) _clean_env 清洗畸形 PATH（rc=5 根治加固）=====
_old_path = os.environ.get("PATH")
os.environ["PATH"] = "D:;" + _old_path
try:
    env = G._clean_env()
    parts = [p.strip() for p in env["PATH"].split(";")]
    ck("D:" not in parts, "清洗掉孤立盘符项 D:")
    ck(all(p for p in parts), "PATH 无空项")
    ck(env.get("DTT_CDP_PORT") == "9444", "守护子进程固定 CDP 端口 9444")
    ck(env.get("PYTHONUTF8") == "1", "守护子进程强制 UTF-8")
finally:
    if _old_path is None:
        os.environ.pop("PATH", None)
    else:
        os.environ["PATH"] = _old_path

# ===== 3) 守护边界：只做进程存活守护，不碰登录/页面/窗口 =====
with open(G.__file__, encoding="utf-8") as f:
    gsrc = f.read()
for forbidden in ("leaveLoginPage", "localStorage", "heal(", "goto(", "login("):
    ck(forbidden not in gsrc, "守护源码不含越界调用：%s" % forbidden)
ck("存活守护" in gsrc or "进程存活守护" in gsrc, "守护边界声明仍在")

# ===== 4) vbs 两处都改拉守护 =====
proj_vbs = os.path.join(os.path.dirname(P.__file__), "DTT_Realtime_Push_Autostart.vbs")
startup = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                       "Start Menu", "Programs", "Startup", "DTT_Realtime_Push_Autostart.vbs")
for label, path in (("项目根", proj_vbs), ("启动文件夹", startup)):
    ck(os.path.exists(path), "%s有自启 vbs" % label)
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            body = f.read()
        ck("dtt_push_guard.py" in body, "%s vbs 指向推送守护" % label)
        ck("dtt_realtime_push.py" not in body.split("script =")[-1].split("\n")[0],
           "%s vbs script 变量不是直接拉推送脚本" % label)
        ck("DTT_CDP_PORT" in body and "9444" in body, "%s vbs 设置 CDP 端口" % label)

# ===== 5) install_push_task.ps1 注册登录触发计划任务 =====
ps1 = os.path.join(os.path.dirname(P.__file__), "install_push_task.ps1")
ck(os.path.exists(ps1), "计划任务安装脚本存在")
if os.path.exists(ps1):
    with open(ps1, encoding="utf-8", errors="replace") as f:
        psrc = f.read()
    ck("DTT_Push_Guard" in psrc, "安装脚本注册任务 DTT_Push_Guard")
    ck("AtLogOn" in psrc, "任务登录触发")
    ck("dtt_push_guard.py" in psrc, "任务动作拉守护脚本")
    ck("IgnoreNew" in psrc, "多实例策略 IgnoreNew（不重复拉守护）")
    ck("Start-ScheduledTask -TaskName" in psrc, "安装脚本写明手动恢复命令")

# ===== 6) 控制台识别守护、stop 先停守护 =====
ck(callable(C._guard_pid), "控制台有 _guard_pid 识别守护")
ck(callable(C._procs_for), "控制台有通用进程扫描 _procs_for")
ck("GUARD_PID_FILE" in dir(C), "控制台有守护 pid 文件常量")
stop_src = inspect.getsource(C.stop)
ck("include_guard" in stop_src, "stop 支持 include_guard 参数")
idx_guard = stop_src.find("dtt_push_guard.py")
idx_push = stop_src.find("dtt_realtime_push.py")
ck(idx_guard != -1 and idx_push != -1 and idx_guard < idx_push,
   "stop 先停守护再停推送（避免守护把推送拉回）")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
sys.exit(1 if FAIL else 0)
