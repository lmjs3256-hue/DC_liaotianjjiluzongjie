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

v1.30.68 登录态自动维持（用户要求「登录也自动」）：此前 heal 只在拉起 Edge 时
调一次，若 Edge 端口一直通、页面 session 却掉了/过期，守护只 ping 端口不会补登录，
实时推送按边界又不登录 → 一直「DDT 未登录」。本版在守护内加**独立后台巡检线程**
（不阻塞 Edge 存活主循环）：probe 检测 → 未登录先 heal 注入落盘凭证 → 凭证已过期
则用 config.json 的 dtt_email/dtt_password 经真人 Edge 重登续期并落盘，成功后
再藏一次窗口。失败指数退避、避免反复填表触发风控。实时推送取数脚本边界不变
（仍不登录/不注入/不把自愈写进取数每轮）——登录统一由本守护侧负责。
"""
import os, sys, time, json, subprocess, datetime, threading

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


# ===== v1.30.68 登录态自动维持（守护侧，独立后台线程） =====
_LOGIN_CHECK_INTERVAL = max(20, int(os.environ.get("DTT_LOGIN_CHECK_INTERVAL", "60") or 60))
_LOGIN_RETRY_BACKOFF = 300   # 连续失败后退避起点秒数（避免反复填表触发风控）
_LOGIN_MAX_BACKOFF = 900


def _find_node():
    """node 可执行绝对路径：优先 playwright 技能自带，再系统安装，最后 PATH。
    实测技能目录 node_modules/.bin/node 常不存在，系统 node 在 C:\\Program Files\\nodejs。
    """
    skill = os.path.join(os.environ.get("USERPROFILE", ""), ".workbuddy", "skills",
                         "playwright-browser-use")
    cands = [
        os.path.join(skill, "node_modules", ".bin", "node"),
        r"C:\Program Files\nodejs\node.exe",
        r"C:\Program Files (x86)\nodejs\node.exe",
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    return "node"


def _login_env():
    """给 dtt_cdp.js 子进程用的干净环境：清畸形 PATH、前置 node 目录、设 NODE_PATH/CDP 端口。"""
    import re
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["NODE_PATH"] = os.path.join(os.environ.get("USERPROFILE", ""), ".workbuddy",
                                    "skills", "playwright-browser-use", "node_modules")
    env["DTT_CDP_PORT"] = str(PORT)
    raw = env.get("PATH") or ""
    parts = [p for p in raw.split(os.pathsep) if p.strip() and not re.fullmatch(r"[A-Za-z]:", p.strip())]
    node_dirs = [r"C:\Program Files\nodejs",
                 os.path.join(os.environ.get("USERPROFILE", ""), ".workbuddy", "binaries",
                              "node", "versions", "22.23.4-6")]
    env["PATH"] = os.pathsep.join([d for d in node_dirs if os.path.isdir(d)] + parts)
    return env


def _cdp_call(cmd, extra_env=None, timeout=60):
    """同步调用 dtt_cdp.js <cmd>，解析 stdout 的 JSON 为 dict；失败返回 {"ok":False,...}。"""
    here = os.path.dirname(os.path.abspath(__file__))
    js = os.path.join(here, "dtt_cdp.js")
    if not os.path.exists(js):
        return {"ok": False, "error": "dtt_cdp.js 不存在"}
    env = _login_env()
    if extra_env:
        env.update(extra_env)
    try:
        p = subprocess.run(
            [_find_node(), js, cmd], cwd=here, env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=0x08000000)
        raw = (p.stdout or "").strip()
        if not raw:
            return {"ok": False, "error": "cdp %s 无输出 rc=%s" % (cmd, p.returncode)}
        return json.loads(raw)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "cdp %s 超时(%ss)" % (cmd, timeout)}
    except Exception as e:
        return {"ok": False, "error": "cdp %s 异常: %s" % (cmd, e)}


def _login_ok(st):
    """probe 结果是否已真正登录：token 存在且服务端 API 校验 200。
    未登录时 probe 返回 ok:true / hasSession:false / 无 apiStatus，故必须看 apiStatus。"""
    return bool(st.get("ok") and st.get("hasSession") and st.get("apiStatus") == 200)


def _load_creds():
    """从 config.json 读 dtt_email/dtt_password（本地凭据，不入库、不落日志）。"""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "config.json"), "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return (cfg.get("dtt_email") or "").strip(), (cfg.get("dtt_password") or "")
    except Exception:
        return "", ""


def ensure_login(log=None):
    """三段式恢复登录态，返回状态串：ok / healed / relogged / no_creds / failed / cdp_down。
    幂等：已登录只做一次 probe，零副作用；只有未登录才 heal / login。
    """
    def _lg(m):
        if log:
            log(m)

    st = _cdp_call("probe", timeout=45)
    if st.get("error") and "hasSession" not in st:
        return "cdp_down"
    if _login_ok(st):
        return "ok"
    # 第 1 段：注入落盘凭证（凭证仍有效时最快、不触发登录表单）
    _cdp_call("heal", timeout=60)
    st = _cdp_call("probe", timeout=45)
    if _login_ok(st):
        return "healed"
    # 第 2 段：落盘凭证已过期 → 用本地凭据经真人 Edge 真登录续期
    email, password = _load_creds()
    if not email or not password:
        return "no_creds"
    lr = _cdp_call("login", extra_env={"DTT_LOGIN_EMAIL": email,
                                       "DTT_LOGIN_PASSWORD": password}, timeout=150)
    if not (lr.get("ok") and lr.get("renewed")):
        _lg("自动重登失败：%s" % str(lr.get("error") or lr.get("reason") or lr)[:120])
        return "failed"
    st = _cdp_call("probe", timeout=45)
    if _login_ok(st):
        hide_dtt_window(log)   # 重登会 goto 首页，可能重新显示窗口，幂等再藏
        _lg("已用本地凭据自动重登并续期（%s）" % email)
        return "relogged"
    return "failed"


def login_watch_loop(log=None):
    """后台守护线程：周期巡检登录态，未登录自动恢复；失败指数退避。"""
    backoff = 0
    while True:
        try:
            state = ensure_login(log)
            if state in ("ok", "healed", "relogged"):
                backoff = 0
            elif state == "cdp_down":
                pass   # Edge 未就绪，等下一轮（主循环负责拉起 Edge）
            elif state in ("no_creds", "failed"):
                backoff = min(_LOGIN_MAX_BACKOFF, max(_LOGIN_RETRY_BACKOFF, backoff * 2))
                if log:
                    log("登录态未恢复（%s），%ds 后重试" % (state, backoff))
                time.sleep(backoff)
                continue
        except Exception as e:
            if log:
                log("登录巡检异常（不影响 Edge 守护）：%s" % e)
        time.sleep(_LOGIN_CHECK_INTERVAL)


# 单例保护：Windows 命名互斥体，避免多个守护同时限频重启 Edge 互相冲突。
# v1.30.68：改为函数、只在 main() 里调用——消除 import 副作用（否则测试/工具
# import 本模块会被 sys.exit 杀掉），也更清晰地表达"仅守护运行时占位"。
_MUTEX = None
MUTEX_NAME = "DTAO_DTT_CDP_GUARD"


def acquire_mutex():
    """抢守护互斥体；抢到返回 True，已有实例返回 False（调用方应退出）。"""
    global _MUTEX
    if os.name != "nt":
        return True
    try:
        import ctypes
        _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return ctypes.windll.kernel32.GetLastError() != 183  # 183=ERROR_ALREADY_EXISTS
    except Exception:
        return True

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


# v1.30.72：CDP 通道健康自愈——定期清理重复 dtt 标签。
# 根因：Edge 每次重启会恢复会话旧标签 + start_edge 又 open 一次站点，dtt 页会
# 累积（实测到 5 个，含 2 个「消息集合监控」长连接页）。Playwright connectOverCDP
# 会 attach 全部标签，长连接页叠加时 attach 卡死到超时（30s），社区日报/实时推送
# 取数全挂；而 alive() 只 ping /json/version（进程活着即 200），误判健康不处理。
# 从源头把 dtt 标签清理到只剩 1 个，attach 就不会卡。只动本守护专属 profile 的
# dtt 标签（窗口是隐藏的、用户不会手动开标签），不碰用户其它浏览器。
def cdp_page_tabs():
    """列出 CDP 里 dtt 站点的 page 标签 [{id,title,url}]；异常返回 None。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/json/list" % PORT, timeout=5) as r:
            tabs = json.loads(r.read().decode("utf-8", "replace"))
        return [t for t in tabs if isinstance(t, dict) and t.get("type") == "page"
                and "dtt.bigcatking.cc" in str(t.get("url", ""))]
    except Exception:
        return None


def prune_dtt_tabs(log=None, keep=1):
    """关闭多余的 dtt page 标签，只保留 keep 个；返回关闭数。HTTP 层操作，
    即使 Playwright attach 已卡死也能执行（/json/close 不依赖 attach）。"""
    tabs = cdp_page_tabs()
    if tabs is None or len(tabs) <= keep:
        return 0
    closed = 0
    for t in tabs[keep:]:
        tid = t.get("id")
        if not tid:
            continue
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/json/close/%s" % (PORT, tid),
                                        timeout=5) as r:
                r.read()
            closed += 1
        except Exception:
            pass
    if closed and log:
        log("清理重复 dtt 标签 %d 个（保留 %d，防 CDP attach 卡死）" % (closed, keep))
    return closed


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
    _log_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dtt_cdp_guard.log")

    def log(msg):
        line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
        try:
            with open(_log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        print(line, flush=True)

    if not acquire_mutex():
        log("已有 dtt CDP 守护在运行，本实例退出（不干扰现有 Edge/登录巡检）")
        return
    log("dtt CDP 守护启动，端口 %d" % PORT)
    # v1.30.68：登录态巡检独立后台线程（daemon，随守护退出）。设 DTT_AUTO_LOGIN=0 可关闭。
    if os.environ.get("DTT_AUTO_LOGIN", "1") != "0":
        t = threading.Thread(target=login_watch_loop, args=(log,), daemon=True,
                             name="dtt-login-watch")
        t.start()
        log("登录态自动巡检已启用（每 %ds，失败退避 %d-%ds）" %
            (_LOGIN_CHECK_INTERVAL, _LOGIN_RETRY_BACKOFF, _LOGIN_MAX_BACKOFF))
    last_start = 0
    while True:
        if alive():
            # v1.30.72：每次巡检顺手清理重复 dtt 标签（防 attach 卡死），再幂等藏窗。
            try:
                prune_dtt_tabs(log)
            except Exception as e:
                if log:
                    log("标签巡检异常（不影响主循环）：%s" % e)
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
