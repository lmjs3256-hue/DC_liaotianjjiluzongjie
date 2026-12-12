#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DDT 实时推送控制台（v1.30.65）：status / start / stop / restart / once / logs。

与 tgctl.py 同一套风格：明确输出、明确退出码，供 TG `/推送` 命令与本地手动调用。

为什么需要它
------------
实时推送 dtt_realtime_push.py（v1.69 起登录自启）是 pythonw 后台常驻进程，
没有窗口。开机自启后用户看不见「到底起来没有」，崩了也不知道。
本控制台把「查状态 / 启动 / 停止 / 重启 / 单次 / 看日志」做成有回执的命令，
与 TG 监听守护解耦（互不共用互斥体、互不干扰），只管实时推送这一个进程。

用法
----
    python dtt_pushctl.py status       # 是否在跑、pid、存活、游标、最近日志
    python dtt_pushctl.py start        # 没跑就 pythonw 后台拉起，等到 pid 存活才返回
    python dtt_pushctl.py stop         # 停进程并清 pid（自启的进程也在内）
    python dtt_pushctl.py restart      # stop + start
    python dtt_pushctl.py once         # 同步跑一轮（--once），回执本轮结果
    python dtt_pushctl.py logs [N]     # 打印最近 N 行日志（默认 20）

内部约定：
  - pid 文件由 dtt_realtime_push.py 自己写（dtt_realtime.pid），本控制台只读；
  - 单例互斥体在推送脚本内，控制台不抢锁，只用「进程存活 + pid 文件」判定；
  - start 拉起用的是 pythonw + DETACHED|NO_WINDOW，不弹控制台、不动 Edge 窗口。
"""

import ctypes
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
PUSH = os.path.join(HERE, "dtt_realtime_push.py")
GUARD = os.path.join(HERE, "dtt_push_guard.py")
PID_FILE = os.path.join(HERE, "dtt_realtime.pid")
GUARD_PID_FILE = os.path.join(HERE, "dtt_push_guard.pid")
CURSOR_FILE = os.path.join(HERE, "exports", "_dtt_realtime_cursor.json")
LOG_FILE = os.path.join(HERE, "dtt_realtime.log")
GUARD_LOG_FILE = os.path.join(HERE, "dtt_push_guard.log")
CTL_LOG = os.path.join(HERE, "dtt_pushctl.log")

PROJ_TAG = os.path.basename(HERE)
DETACHED = 0x00000008
NO_WINDOW = 0x08000000


def _alive(pid):
    """进程是否真的活着（拿到句柄不算，要看退出码）。"""
    if not pid:
        return False
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def _read_pid():
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            return int((f.read() or "0").strip() or 0)
    except Exception:
        return 0


def _procs():
    """列出命令行含 dtt_realtime_push.py 且含本项目目录名的 python 进程 pid。"""
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine -like '*dtt_realtime_push.py*' -and "
        "$_.CommandLine -like '*%s*' } | ForEach-Object { $_.ProcessId }" % PROJ_TAG
    )
    pids = set()
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW,
        ).stdout
        for line in out.splitlines():
            line = line.strip()
            if line.isdigit() and int(line) != os.getpid():
                pids.add(int(line))
    except Exception:
        pass
    return pids


def _running_pid():
    """当前活着的推送 pid；优先 pid 文件（准），再退进程列表扫描。"""
    pid = _read_pid()
    if pid and _alive(pid):
        return pid
    found = _procs()          # 走 _procs()，保持既有测试 mock 入口兼容
    if found:
        return sorted(found)[0]
    return None


def _procs_for(keyword):
    """列出命令行同时含 keyword 与项目目录名的 python 进程 pid（排除自己）。

    v1.30.67：从原 _procs() 抽出来，守护进程也要按同样规则精确识别。
    """
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine -like '*%s*' -and "
        "$_.CommandLine -like '*%s*' } | ForEach-Object { $_.ProcessId }"
        % (keyword, PROJ_TAG)
    )
    pids = set()
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW,
        ).stdout
        for line in (out or "").splitlines():
            line = line.strip()
            if line.isdigit() and int(line) != os.getpid():
                pids.add(int(line))
    except Exception:
        pass
    return pids


def _procs():
    """推送进程列表（保持旧接口，供既有测试/调用）。"""
    return _procs_for("dtt_realtime_push.py")


def _guard_pid():
    """当前活着的推送守护 pid；无则 None。"""
    try:
        with open(GUARD_PID_FILE, "r", encoding="utf-8") as f:
            pid = int((f.read() or "0").strip() or 0)
    except Exception:
        pid = 0
    if pid and _alive(pid):
        return pid
    found = _procs_for("dtt_push_guard.py")
    return sorted(found)[0] if found else None


def _pythonw():
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def _tail(path, n=20):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-n:]
    except Exception:
        return []


def _ctl_log(msg):
    try:
        with open(CTL_LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _cursor_text():
    try:
        with open(CURSOR_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        ts = d.get("timestamp")
        dt = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d %H:%M:%S") if ts else "?"
        return "游标 %s（id %s）" % (dt, d.get("id") or "?")
    except Exception:
        return "游标：尚未建立（首次运行只推关键词、不推历史）"


def status():
    pid = _running_pid()
    gpid = _guard_pid()
    if gpid:
        lines = ["✅ 推送守护运行中（pid %d，崩溃会自动重拉推送）" % gpid]
    else:
        lines = ["⏹ 推送守护未运行（进程掉了不会自动恢复；"
                 "恢复：Start-ScheduledTask -TaskName DTT_Push_Guard）"]
    if pid:
        lines.append("✅ DDT 实时推送运行中（pid %d）" % pid)
    else:
        lines.append("⏹ DDT 实时推送未运行%s" %
                     ("（守护在跑，稍后会重拉）" if gpid else ""))
    lines.append(_cursor_text())
    tail = _tail(LOG_FILE, 8)
    if tail:
        lines.append("---- dtt_realtime.log 最近 %d 行 ----" % len(tail))
        lines.extend("  " + x for x in tail)
    print("\n".join(lines))
    return 0 if pid else 1


def _clean_env():
    """构造子进程环境，清理畸形 PATH（v1.30.66）。

    工具链 shell 注入过形如 'D;' 的孤立盘符项 + safe-bin shim，pythonw 常驻进程
    继承后其 node 子进程 rc=5、stdout 空。开机自启(vbs)环境干净不受影响，但 TG
    `/推送 重启` 经本控制台拉起时必须清洗，避免同样的 rc=5。
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    raw = env.get("PATH") or ""
    parts = [p for p in raw.split(";")
             if p.strip() and not re.fullmatch(r"[A-Za-z]:", p.strip())]
    env["PATH"] = ";".join(parts)
    # node 绝对路径前置，确保子进程无论 PATH 如何都能找到 node。
    node_dirs = [r"C:\Program Files\nodejs",
                 os.path.join(os.environ.get("USERPROFILE", ""), ".workbuddy",
                              "binaries", "node", "versions", "22.23.4-6")]
    env["PATH"] = ";".join([d for d in node_dirs if os.path.isdir(d)] + [env["PATH"]])
    return env


def start(wait=20):
    pid = _running_pid()
    if pid:
        print("✅ 已在运行（pid %d），不重复启动。" % pid)
        return 0
    _ctl_log("dtt_pushctl start：拉起实时推送")
    env = _clean_env()
    logf = open(CTL_LOG, "a", encoding="utf-8")
    try:
        flags = (DETACHED | NO_WINDOW) if os.name == "nt" else 0
        subprocess.Popen([_pythonw(), PUSH], cwd=HERE, env=env,
                         stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                         creationflags=flags, close_fds=True)
    except Exception as e:
        print("❌ 拉起失败：%s" % e)
        return 2
    finally:
        try:
            logf.close()
        except Exception:
            pass
    deadline = time.time() + max(5, wait)
    while time.time() < deadline:
        pid = _running_pid()
        if pid:
            print("✅ 已启动：实时推送 pid=%d" % pid)
            return 0
        time.sleep(0.5)
    print("⚠️ %ds 内未等到推送进程，查 dtt_realtime.log / dtt_pushctl.log。" % wait)
    return 3


def stop(include_guard=True):
    """停止推送。v1.30.67：必须先停守护，否则守护 10 秒内把推送拉回来。"""
    killed = []
    # 1) 先停守护（否则它会立刻重拉推送，形成"停不掉"）
    if include_guard:
        gpid = _guard_pid()
        guard_targets = _procs_for("dtt_push_guard.py")
        if gpid:
            guard_targets.add(gpid)
        for p in sorted(guard_targets):
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(p)],
                               capture_output=True, timeout=20, creationflags=NO_WINDOW)
                killed.append("守护 %d" % p)
            except Exception:
                pass
        try:
            if os.path.exists(GUARD_PID_FILE):
                os.remove(GUARD_PID_FILE)
        except Exception:
            pass
        if guard_targets:
            time.sleep(1.5)   # 等守护彻底死透，再停推送，避免抢拉
    # 2) 再停推送进程
    pid = _read_pid()
    targets = _procs_for("dtt_realtime_push.py")
    if pid and _alive(pid):
        targets.add(pid)
    for p in sorted(targets):
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(p)],
                           capture_output=True, timeout=20, creationflags=NO_WINDOW)
            killed.append("推送 %d" % p)
        except Exception:
            pass
    try:
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)
    except Exception:
        pass
    left = _running_pid()
    if killed:
        print("已停止：%s" % ", ".join(killed))
    else:
        print("没有在运行的推送/守护进程。")
    print("结果：%s" % ("❌ 仍有进程在跑" if left else "✅ 已全部停止"))
    return 4 if left else 0


def restart():
    print("=== 停止 ===")
    stop()
    print("=== 启动 ===")
    return start()


def once():
    """同步跑一轮，回执本轮结果（不占常驻进程）。"""
    env = _clean_env()
    cmd = [sys.executable, PUSH, "--once"]
    try:
        proc = subprocess.run(cmd, cwd=HERE, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=150,
                              creationflags=NO_WINDOW)
        out = (proc.stdout or "") + (proc.stderr or "")
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        print("⏱ 单次执行超时（>150s），查 dtt_realtime.log。")
        return 5
    if rc == 3:
        print("已有常驻实例在运行，本轮单次跳过（常驻每 %ss 自动推一轮）。" %
              os.environ.get("DTT_REALTIME_INTERVAL", "30"))
        return 0
    tail = [x for x in out.splitlines() if x.strip()]
    if tail:
        print("\n".join(tail[-25:]))
    else:
        print("单次执行完成（无控制台输出，详见 dtt_realtime.log）；退出码 %d" % rc)
    return 0 if rc == 0 else 6


def logs(n=20):
    tail = _tail(LOG_FILE, n)
    if not tail:
        print("（暂无日志，可能尚未启动过）")
    else:
        print("\n".join(tail))
    return 0


def main(argv):
    sub = (argv[1] if len(argv) > 1 else "status").lower()
    if sub in ("status", "st", "状态"):
        return status()
    if sub in ("start", "up", "启动"):
        return start()
    if sub in ("stop", "down", "停止"):
        return stop()
    if sub in ("restart", "reload", "重启"):
        return restart()
    if sub in ("once", "单次", "一轮"):
        return once()
    if sub in ("logs", "log", "日志"):
        try:
            n = int(argv[2]) if len(argv) > 2 else 20
        except ValueError:
            n = 20
        return logs(n)
    print(__doc__)
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main(sys.argv))
