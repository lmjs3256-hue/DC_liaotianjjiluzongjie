"""维持一个带远程调试端口的「真人 Edge」实例，供 dtt CDP 取数使用（v1.30.43）。

与 pw-browser 守护同理：本脚本作为持久任务前台托管，持续 ping 调试端口，
端口掉了就重启 Edge，从而让浏览器进程不被会话回收。

Edge 用真实 profile（默认目录），webdriver=false，Cloudflare 放行；不能用 headless。
取数通过 dtt_cdp.js 用 connectOverCDP 连上，在真人浏览器上下文 fetch。

v1.30.43 弹窗修复：CREATE_NO_WINDOW 只隐藏控制台、不隐藏 Edge 的 GUI 主窗口，
导致每次拉起 Edge 都弹出可见窗口；且新 Edge 打开首页后 localStorage 无凭证 →
停在 /login，用户看到的就是「dtt 登录窗口弹出来」。本版改为：
  1) 每次拉起/巡检时用 ctypes ShowWindow(SW_HIDE) 幂等隐藏 dtt 专属 Edge 窗口
     （只匹配标题含「消息集合监控/dtt.bigcatking.cc」，不动用户其它浏览器）；
  2) 拉起后调 dtt_cdp.js heal 注入落盘凭证 + 离开 /login，页面自愈。
设 DTT_EDGE_VISIBLE=1 可跳过隐藏，供人工登录/排障。
"""
import os, sys, time, json, subprocess, datetime

# v1.30.43：把 dtt 专属 Edge 窗口藏到后台（真人浏览器 webdriver=false，Cloudflare 放行，
# 不能用 headless）。CREATE_NO_WINDOW 只隐藏控制台、不隐藏 Edge 的 GUI 主窗口，
# 所以每次 Popen 拉起 Edge 都要用 Win32 ShowWindow(SW_HIDE) 主动藏起来，巡检时幂等再藏。
# 设 DTT_EDGE_VISIBLE=1 可跳过（人工登录/排障时临时显示）。
EDGE_VISIBLE = os.environ.get("DTT_EDGE_VISIBLE") == "1"

def hide_dtt_window(log=None):
    """隐藏标题匹配 dtt 站点的可见 Edge 窗口；只动 dtt 专属实例，不碰用户其它浏览器。
    返回隐藏的窗口数；失败返回 -1（不影响主流程）。"""
    if EDGE_VISIBLE or os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        hidden = [0]
        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _):
            try:
                if not u.IsWindowVisible(hwnd):
                    return True
                n = u.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(hwnd, buf, n + 1)
                title = buf.value
                if ("消息集合监控" in title) or ("dtt.bigcatking.cc" in title):
                    if u.ShowWindow(hwnd, 0):  # SW_HIDE
                        hidden[0] += 1
            except Exception:
                pass
            return True
        u.EnumWindows(cb, 0)
        return hidden[0]
    except Exception as e:
        if log:
            log("隐藏dtt窗口失败: %s" % e)
        return -1

def heal_page(log=None):
    """拉起 Edge 后让页面自愈：注入落盘凭证 + 离开 /login（幂等，不抓数据）。
    失败不影响守护主流程；CDP 未就绪时静默跳过。"""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        js = os.path.join(here, "dtt_cdp.js")
        if not os.path.exists(js):
            return
        skill = os.path.join(os.environ.get("USERPROFILE", ""), ".workbuddy", "skills",
                             "playwright-browser-use")
        node = os.path.join(skill, "node_modules", ".bin", "node")
        if not os.path.exists(node):
            node = "node"
        env = dict(os.environ)
        env["NODE_PATH"] = os.path.join(skill, "node_modules")
        env["DTT_CDP_PORT"] = str(PORT)
        subprocess.Popen([node, js, "heal"], cwd=here, env=env,
                         creationflags=NO_WINDOW | getattr(subprocess, "CREATE_NO_WINDOW", 0),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        if log:
            log("页面自愈调用失败: %s" % e)

# 单例保护：Windows 命名互斥体，避免多个守护同时限频重启 Edge 互相冲突。
_MUTEX = None
if os.name == "nt":
    import ctypes
    try:
        _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "DTAO_DTT_CDP_GUARD")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            sys.exit(0)
    except Exception:
        _MUTEX = None

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
PORT = int(os.environ.get("DTT_CDP_PORT", "9444"))
PROFILE = os.environ.get("DTT_EDGE_PROFILE", "")  # 空=默认 profile
SITE = "https://dtt.bigcatking.cc/"
ENDPOINT = "http://127.0.0.1:%d/json/version" % PORT
NO_WINDOW = 0x08000000

import urllib.request

def alive():
    try:
        with urllib.request.urlopen(ENDPOINT, timeout=3) as r:
            return r.status == 200
    except Exception:
        return False

def start_edge(log):
    args = [EDGE, "--remote-debugging-port=%d" % PORT, "--remote-allow-origins=*",
            "--no-first-run", "--no-default-browser-check",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding", "--disable-background-timer-throttling"]
    if PROFILE:
        args.append("--user-data-dir=%s" % PROFILE)
    args.append(SITE)
    log("启动 Edge CDP 实例 (port=%d, profile=%s)" % (PORT, PROFILE or "默认"))
    try:
        subprocess.Popen(args, creationflags=NO_WINDOW,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log("启动失败: %s" % e)
        return
    # Edge 起始页可能在 /login，先自愈注入凭证（页面不再露登录框），
    # 再隐藏窗口（CREATE_NO_WINDOW 不管 GUI 窗口，必须 ShowWindow 主动藏）。
    heal_page(log)
    hide_dtt_window(log)

def main():
    def log(msg):
        print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg), flush=True)
    log("dtt CDP 守护启动，端口 %d" % PORT)
    last_start = 0
    while True:
        if alive():
            # 幂等：Edge 偶尔会因更新/新标签把窗口重新显示，巡检时再藏一次。
            hide_dtt_window(log)
            time.sleep(10)
            continue
        # 端口不通：限频重启（至少间隔 15 秒）
        if time.time() - last_start > 15:
            start_edge(log)
            last_start = time.time()
            time.sleep(6)
        else:
            time.sleep(3)

if __name__ == "__main__":
    main()
