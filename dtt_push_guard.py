#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DDT 实时推送守护循环（单实例，Windows 命名互斥体）

为什么需要它
------------
实时推送 dtt_realtime_push.py 是 pythonw 后台常驻进程，v1.69 只做到「登录
自启一次」，空闲/崩溃/被误杀后不会自己回来。本守护照搬 tg_guard.py 那套
已验证多年成熟的架构：守护 owns 子进程，子进程退出后自动重拉；守护本身
由「登录触发的计划任务 DTT_Push_Guard」用 svchost 拉起，脱离对话会话。

关键设计（与 tg_guard.py 同构）
--------------------------------
  - 命名互斥体 Local\\DTT_Push_Guard_SingleInstance 保证守护全局唯一，
    抢不到锁直接退出，绝不干扰已在跑的那个守护；
  - 唯一守护负责拉起 dtt_realtime_push.py，子进程退出后 RESTART_DELAY 秒
    重拉；已有推送在跑时只做存活监控，不重复拉起（避免和手动 /push 抢）；
  - 复用 dtt_realtime.pid 判存活（与 dtt_pushctl 共用一个 pid 文件）；
  - 每 2 秒心跳写 dtt_push_guard.log；检测 pipeline.py 磁盘版本变化，
    宽限期后强杀旧推送、下一轮拉新代码（热重载第二保险）；
  - 拉起用 DETACHED_PROCESS|CREATE_NO_WINDOW + stdio=DEVNULL，env 经
    _clean_env() 清洗畸形 PATH —— 这是 v1.70 工具链拉起 rc=5 的根治：
    守护由计划任务 svchost 拉起，环境干净，其子进程继承干净环境。

边界（延续 v1.68-v1.71，不可破）
--------------------------------
  只做「进程存活守护」，不碰 ddt 登录/凭证/页面/窗口，不 heal、不 goto、
  不 hide Edge、不把自愈写进取数每轮；推送数据口径完全由被守护的脚本决定。

用法：由计划任务 DTT_Push_Guard / 启动文件夹 vbs 以 pythonw 后台拉起。
      不要从对话工具直接 `python dtt_push_guard.py`（会话结束会被清理 + PATH 污染）。
"""

import atexit
import ctypes
import os
import re
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
PUSH = os.path.join(HERE, "dtt_realtime_push.py")
GUARD_LOG = os.path.join(HERE, "dtt_push_guard.log")
GUARD_MUTEX = "Local\\DTT_Push_Guard_SingleInstance"
PID_FILE = os.path.join(HERE, "dtt_realtime.pid")       # 与 dtt_pushctl 共用
GUARD_PID_FILE = os.path.join(HERE, "dtt_push_guard.pid")

RESTART_DELAY = 10      # 推送进程退出后，等多久重拉
RELOAD_DELAY = 2        # 退出码 75 = 热重载请求：立刻拉起
FAST_EXIT_SEC = 10      # 小于这个存活时间算「秒退」
FAST_EXIT_MAX = 3       # 连续秒退多少次后守护自己退出（避免和手工接管打架）
EXIT_RELOAD = 75
RELOAD_GRACE = 150      # 版本变更宽限期（秒），超时守护强杀旧进程

# DETACHED_PROCESS + CREATE_NO_WINDOW：拉起的推送不占窗口，也不随守护所在
# 控制台被关掉一起被杀。pythonw 无控制台，隐藏的是 Python 控制台不是 Edge。
_DETACHED = 0x00000008
_NO_WINDOW = 0x08000000


def log(msg):
    """只写文件，绝不 print（守护是后台服务，无人看控制台；见 tg_guard.py 事故）。"""
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(GUARD_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _pid_alive(pid):
    """进程是否真的还活着（拿到句柄不算，要看退出码）。"""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x1000, False, int(pid))     # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259                    # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def _running_push_pid():
    """当前活着的推送 pid；没有返回 None。优先 pid 文件，再命令行扫描兜底。

    与「不打架」原则一致：已有推送（哪怕用户手工 /push 启的）就接管监控，
    绝不另起一个把它杀掉。
    """
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            pid = int((f.read() or "0").strip() or 0)
    except Exception:
        pid = 0
    if pid and _pid_alive(pid):
        return pid
    # pid 文件过期兜底：扫命令行（限定本项目目录，避免误伤别的 python）
    found = _procs("dtt_realtime_push.py")
    return sorted(found)[0] if found else None


def _procs(keyword):
    """命令行同时含 keyword 与本项目目录名的 python 进程 pid（排除自己）。"""
    tag = os.path.basename(HERE)
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine -like '*%s*' -and "
        "$_.CommandLine -like '*%s*' } | ForEach-Object { $_.ProcessId }"
        % (keyword, tag)
    )
    pids = set()
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=25, creationflags=_NO_WINDOW,
        ).stdout or b""
        text = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        for line in text.splitlines():
            line = line.strip()
            if line.isdigit() and int(line) != os.getpid():
                pids.add(int(line))
    except Exception:
        pass
    return pids


def _disk_version():
    """读磁盘 pipeline.py 版本（不 import 业务模块，避免固化旧代码）。"""
    try:
        with open(os.path.join(HERE, "pipeline.py"), "r", encoding="utf-8") as f:
            m = re.search(r'^__version__\s*=\s*["\']([^"\']+)', f.read(), re.M)
        return m.group(1) if m else None
    except Exception:
        return None


def _push_state_version():
    """读推送进程写的运行状态版本（若它写了 state 文件）；无则 None。"""
    state = os.path.join(HERE, "dtt_realtime.state.json")
    try:
        with open(state, "r", encoding="utf-8") as f:
            import json
            return json.load(f).get("version")
    except Exception:
        return None


def _clean_env():
    """构造子进程环境：清畸形 PATH、前置 node 目录（根治 rc=5 的加固）。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["DTT_CDP_PORT"] = env.get("DTT_CDP_PORT", "9444")
    raw = env.get("PATH") or ""
    parts = [p for p in raw.split(";")
             if p.strip() and not re.fullmatch(r"[A-Za-z]:", p.strip())]
    env["PATH"] = ";".join(parts)
    node_dirs = [r"C:\Program Files\nodejs",
                 os.path.join(os.environ.get("USERPROFILE", ""), ".workbuddy",
                              "binaries", "node", "versions", "22.23.4-6")]
    env["PATH"] = ";".join([d for d in node_dirs if os.path.isdir(d)] + [env["PATH"]])
    return env


def _pythonw():
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def _force_kill(pid):
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x0001, False, int(pid))     # PROCESS_TERMINATE
        if not h:
            return False
        try:
            return bool(k32.TerminateProcess(h, EXIT_RELOAD))
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def acquire_guard_mutex():
    """抢守护互斥体；抢到返回句柄(True)，抢不到返回 None。"""
    if os.name != "nt":
        return True
    try:
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        h = k32.CreateMutexW(None, False, GUARD_MUTEX)
        if ctypes.get_last_error() == 183:              # ERROR_ALREADY_EXISTS
            if h:
                k32.CloseHandle(h)
            return None
        return h
    except Exception as e:
        log("守护互斥体创建失败（降级为继续运行）：%s" % e)
        return True


def main():
    handle = acquire_guard_mutex()
    if handle is None:
        log("已有推送守护在运行，本实例退出（不干扰已在跑的守护/推送）")
        return 1

    if not os.path.exists(PUSH):
        log("找不到 %s，守护退出" % PUSH)
        return 2

    try:
        with open(GUARD_PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass

    def _bye():
        try:
            if os.path.exists(GUARD_PID_FILE):
                with open(GUARD_PID_FILE, "r", encoding="utf-8") as f:
                    if (f.read() or "").strip() == str(os.getpid()):
                        os.remove(GUARD_PID_FILE)
        except Exception:
            pass

    atexit.register(_bye)

    last_disk = _disk_version()
    log("推送守护已启动（pid=%d），磁盘版本 v%s，每 %d 秒检查一次" %
        (os.getpid(), last_disk or "?", RESTART_DELAY))

    fast_exits = 0
    last_hb = time.time()
    pending_ver, pending_since = None, 0.0

    def _watch_version():
        """版本变更的兜底：宽限期后强杀旧推送，下一轮拉新代码。"""
        nonlocal last_disk, pending_ver, pending_since
        disk = _disk_version()
        if disk and disk != last_disk:
            last_disk = disk
            pending_ver, pending_since = disk, time.time()
            log("检测到磁盘版本变为 v%s，等待推送进程自行重载" % disk)
        if pending_ver and time.time() - pending_since > RELOAD_GRACE:
            cur = _push_state_version()
            alive = _running_push_pid()
            if alive and cur and cur != pending_ver:
                log("宽限期已过，推送仍是 v%s（磁盘 v%s），守护强制接管" % (cur, pending_ver))
                if _force_kill(alive):
                    log("已终止旧推送 pid=%d，准备拉起 v%s" % (alive, pending_ver))
            elif alive and not cur:
                # 推送脚本未写 state 文件时，无法比对版本，按宽限期到就重启拉新代码
                log("宽限期已过，推送未上报版本，守护强杀重拉以加载 v%s" % pending_ver)
                _force_kill(alive)
            pending_ver = None

    def _heartbeat(pid):
        nonlocal last_hb
        if time.time() - last_hb > 600:
            last_hb = time.time()
            log("💓 推送守护心跳：推送 pid=%d 存活中，磁盘版本 v%s"
                % (pid, _disk_version() or "?"))

    while True:
        _watch_version()

        existing = _running_push_pid()
        if existing:
            # 已有推送在跑 → 接管监控，不重复拉起（兼容手工 /push 启动）
            while _running_push_pid():
                time.sleep(2)
                _watch_version()
                _heartbeat(existing)
            log("推送进程从外部退出，%d 秒后重拉" % RESTART_DELAY)
            time.sleep(RESTART_DELAY)
            continue

        started = time.time()
        try:
            flags = (_DETACHED | _NO_WINDOW) if os.name == "nt" else 0
            proc = subprocess.Popen(
                [_pythonw(), PUSH], cwd=HERE, env=_clean_env(),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
            log("已拉起推送 pid=%d（磁盘版本 v%s）" % (proc.pid, _disk_version() or "?"))
            while proc.poll() is None:
                time.sleep(2)
                _watch_version()
                _heartbeat(proc.pid)
            code = proc.returncode
        except KeyboardInterrupt:
            log("推送守护收到 Ctrl+C，停止")
            return 0
        except Exception as e:
            log("拉起推送失败：%s" % e)
            code = -1

        lived = time.time() - started
        log("推送进程退出（code=%s，存活 %.0f 秒）" % (code, lived))

        if lived < FAST_EXIT_SEC and _running_push_pid():
            log("推送秒退但已有同版本实例在跑，转存活监控，不重复拉起")
            fast_exits = 0
            continue

        if code == EXIT_RELOAD:
            log("收到热重载请求，%d 秒后拉起新版本" % RELOAD_DELAY)
            fast_exits = 0
            pending_ver = None
            time.sleep(RELOAD_DELAY)
            continue

        if lived < FAST_EXIT_SEC:
            fast_exits += 1
            if fast_exits >= FAST_EXIT_MAX:
                log("连续 %d 次秒退，判定被其它实例接管或环境异常，守护退出"
                    "（恢复请用 Start-ScheduledTask -TaskName DTT_Push_Guard）"
                    % fast_exits)
                return 3
        else:
            fast_exits = 0

        time.sleep(RESTART_DELAY)


if __name__ == "__main__":
    sys.exit(main())
