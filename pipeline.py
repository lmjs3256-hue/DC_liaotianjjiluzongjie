#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DTAO price-talk 每日流水线：Discord 导出 -> LLM 总结 -> 飞书 + Telegram 双推
=============================================================================
仅依赖 Python 标准库（无需 pip install）。半自动模式：由人工手动触发
（终端命令 / 在 WorkBuddy 对话里让我执行），也可接入 cron / 任务计划程序。
默认导出「前一天」指定频道的聊天记录，过滤闲聊，用一个 OpenAI 兼容的大模型生成中文结构化
日报，并推送到飞书群机器人和 Telegram Bot。支持指定日期查询、以及 repush 补推。

========= 首次使用 Setup =========
1) 复制 config.example.json -> config.json，填入你的密钥：
   - discord_token      : 你的 Discord user token（能读该频道）
   - channel_id         : 频道 ID（默认 DTAO price-talk = 1341812134807343114）
   - deepseek_api_key   : 大模型 API key（字段名沿用 deepseek_*，可填任意 OpenAI 兼容服务）
   - feishu_webhook_url : 飞书自定义群机器人 webhook 地址
   - feishu_secret      : 飞书机器人签名密钥（没开签名则留空 "")
   - telegram_bot_token : @BotFather 拿到的 bot token
   - telegram_chat_id   : 目标聊天 ID（群组形如 -100xxxx）
2) 选择导出后端 dce_backend：
   - "docker" : 主机需装好 Docker（推荐，镜像自带 .NET，命令一致）
   - "local"  : 下载官方 DiscordChatExporter.Cli 的 exe，填入 dce_exe 绝对路径
3) 运行：  python pipeline.py
4) 排错看 run.log。

注意：使用 user token 自动化读取频道违反 Discord TOS，存在封号风险，风险自担。
=============================================================================
"""

import os
import sys
import json
import re
import glob
import subprocess
import datetime
import time
import random
import socket
import hashlib
import base64

# ----------------------------------------------------------------------------
# 输出编码保护（重要）
# 中文 Windows 下，进程 stdout 被重定向为管道时默认用 GBK(cp936) 编码。
# 日志里一旦出现 ↳ / ❌ / ✅ / 🔥 等 GBK 无法编码的符号，print() 会抛
# UnicodeEncodeError；若此时异常正向上冒泡，就会连带把整个进程干掉且不留日志。
# 这里统一改成 UTF-8 输出（并容错替换），同时消除监听侧的乱码问题。
# ----------------------------------------------------------------------------
for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    try:
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ----------------------------------------------------------------------------
# 版本号：遵循语义化版本（MAJOR.MINOR.PATCH）
#   修 bug / 内部优化      -> PATCH +1
#   新增功能（向后兼容）    -> MINOR +1
#   不兼容的配置/命令变更   -> MAJOR +1
# 每次改动请同步更新 README 顶部版本行与 CHANGELOG.md
# ----------------------------------------------------------------------------
__version__ = "1.30.95"
import urllib.request
import urllib.error
import urllib.parse

# Windows 下从 pythonw（无控制台）拉起 netstat/tasklist/DCE 等控制台子进程时，
# 系统会临时弹黑色命令窗口、子进程退出后又自动关掉，打断办公。加 CREATE_NO_WINDOW
# 彻底消除闪窗，不影响 PIPE/capture_output 捕获输出。非 Windows 平台为 0（无副作用）。
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
LOG_PATH = os.path.join(HERE, "run.log")


def _running_under_test():
    """当前进程是不是在跑测试（v1.30.91）。

    为什么需要它：run.log / tg_listener.log 是线上排障的唯一依据。测试里大量
    mock 了网络/LLM 失败，那些「第 1/3 次尝试失败」「流水线线程异常」会原样
    落进生产日志，查故障时会被当成真实告警（这个坑已经反复踩了至少 5 次，
    每次都在各个测试里单独加 `P.log = lambda *a, **kw: None` 补一遍，
    下一个新测试又会漏——所以改成在 log() 这一层统一拦住）。

    判定只看两个信号，都不可伪造地指向「这是 pytest/unittest 跑起来的进程」：
      ① sys.modules 里有 unittest / pytest —— 测试框架已被导入；
      ② 主脚本名以 test_ 开头 —— 直接 `python test_xxx.py` 跑。
    生产入口是 pipeline.py / tg_listener.py / tg_guard.py，两条都不会命中。
    """
    if os.environ.get("WB_KEEP_TEST_LOG") == "1":      # 需要看真实日志时手动开
        return False
    if "unittest" in sys.modules or "pytest" in sys.modules:
        return True
    try:
        main = os.path.basename(sys.argv[0] or "")
    except Exception:
        return False
    return main.startswith("test_") or main.startswith("conftest")


# 测试进程把日志改写到独立文件：不污染生产日志，但测试本身仍能看到输出
if _running_under_test():
    LOG_PATH = os.path.join(HERE, "test_run.log")

# 全局配置（main 启动时填充），供网络函数读取代理设置
_CFG = None

def _opener():
    """构造「代理通道」的 urllib opener（v1.13.0 起境外请求统一先走这里）。

    代理地址由 proxy_url() 统一解析：config.proxy → Windows 系统代理 →
    环境变量 → 本机代理软件监听端口自动发现。找不到代理时返回直连 opener，
    由 net_open() 负责跳过重复的代理尝试。
    """
    p = proxy_url()
    if not p:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": p, "https": p}))


# 境内服务直连白名单：这些服务不需要翻墙，走代理反而会被节点 502 掐断。
# v1.13.0 起「境外请求一律代理优先」，所以境内域名必须在这里列全，
# 尤其飞书 webhook —— _post_json 与 Telegram 共用，之前漏列会被塞进代理。
# 可用 config.json 的 no_proxy_hosts 追加（例如自建的 OpenAI 兼容网关）。
_DIRECT_HOSTS = (
    "open.feishu.cn",
    "api.deepseek.com",
    "api.moonshot.cn",
    "api.moonshot.ai",
    "dashscope.aliyuncs.com",
    "open.bigmodel.cn",
    "ark.cn-beijing.volces.com",
    "qianfan.baidubce.com",
)


def _host_of(url):
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        return ""


def _is_direct_host(host):
    if not host:
        return False
    hosts = list(_DIRECT_HOSTS)
    if _CFG:
        hosts += [str(h).lower() for h in (_CFG.get("no_proxy_hosts") or []) if h]
    return any(host == h or host.endswith("." + h) for h in hosts)


def _opener_for(url):
    """按目标域名选 opener：境内服务直连，其余一律走代理（v1.13.0 代理优先）。

    代理抖动时，境内 API 请求被硬塞进代理会出现 502，导致「总结失败」，
    而它其实根本不需要代理。GET/短请求请优先用 net_open（带直连兜底），
    这里留给不希望重复发送的长 POST（如大模型 chat/completions）。
    """
    host = _host_of(url)
    if _is_direct_host(host) and not (_CFG and _CFG.get("llm_direct") is False):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return _opener()


def _alt_opener_for(url, primary=None):
    """构造与主通道相反的备用通道 opener，供网络层抖动时切换（v1.30.69）。

    背景（2026-12-15 SN92 投研实测）：中转网关 api.engy.ai 被判为境外→走代理
    127.0.0.1:7890，Clash 节点偶发 SSL EOF / connection reset，三次尝试全挂；
    同一时刻同一端点直连却 HTTP 200。主通道单条死到底是个坑。

    主通道由 _opener_for(url) 决定（境内直连 / 境外代理）。备用通道取反：
      主=代理 → 备=直连；主=直连 → 备=代理。
    构造失败（如测试 mock 环境）返回 None，调用方据此跳过切换。
    """
    try:
        host = _host_of(url)
        direct = _is_direct_host(host) and not (_CFG and _CFG.get("llm_direct") is False)
        if direct:
            # 主通道直连 → 备用走代理
            return _opener()
        # 主通道代理 → 备用走直连
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    except Exception:
        return None


def _windows_system_proxy():
    """读取 Windows 系统代理（注册表 Internet Settings），返回 (http_proxy, https_proxy) 或 None。
    当 Clash/V2Ray 开启了「系统代理」时，DiscordChatExporter 子进程可借此自动翻墙。"""
    try:
        import winreg
    except ImportError:
        return None
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
        if not enabled:
            return None
        server, _ = winreg.QueryValueEx(key, "ProxyServer")
        if not server:
            return None
        # ProxyServer 可能是 "127.0.0.1:7890" 或 "http=127.0.0.1:7890;https=127.0.0.1:7890;..."
        if "=" in server:
            d = {}
            for part in server.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    d[k.strip().lower()] = v.strip()
            http = d.get("http") or d.get("https") or d.get("socks")
            https = d.get("https") or d.get("http") or http
        else:
            http = https = server
        if not http:
            return None
        return http, https
    except Exception:
        return None


# ----------------------------------------------------------------------------
# v1.13.0 网络策略：所有「境外」网络请求统一代理优先
# ----------------------------------------------------------------------------
# 背景（2026-11-10 实测）：直连 api.telegram.org 12 秒超时、完全不通；
# 本机代理端口 127.0.0.1:63278 走 CONNECT 只要 1.19 秒。老代码用
# 「记住上次成功的通道」在直连/代理之间来回翻转，日志里
# 「网络通道：直连 可用 → 代理 可用 → 直连 …」刷屏，getUpdates 连挂十几次，
# 用户发指令后回执也时快时慢。现在改成确定性策略：
#   境外域名  -> 代理优先，代理不通才直连兜底（不再由通道记忆改顺序）
#   境内域名  -> 直连（飞书 / 国内大模型，走代理反而会被节点 502）
# 代理地址解析顺序：config.proxy → Windows 系统代理 → 环境变量 → 本机代理端口自动发现。
# ----------------------------------------------------------------------------
_PROXY_CACHE = {"url": "", "ts": 0.0, "source": "", "recheck": 0.0}
_PROXY_TTL = 300.0                 # 5 分钟复检一次（v2rayN 重启会换随机端口）
_PROXY_COMMON_PORTS = (7890, 7897, 7891, 10809, 10808, 1080, 1081,
                       2080, 33210, 20171, 8889, 10814, 63278, 63277)
_PROXY_PROC_HINTS = ("xray", "sing-box", "v2ray", "clash", "mihomo",
                     "verge", "nekoray", "shadow", "hysteria")


def _norm_proxy(p):
    """补上 scheme：urllib 的 ProxyHandler 需要 http:// 前缀。"""
    p = str(p or "").strip()
    if not p or p.lower() == "direct":
        return ""
    if "://" not in p:
        p = "http://" + p
    return p


def _proxy_fixed():
    """返回 (代理 URL, 来源)；不含自动发现。"""
    cfg = _CFG or {}
    raw = str(cfg.get("proxy", "") or "").strip()
    if raw and _norm_proxy(raw):
        return _norm_proxy(raw), "config.json"
    sp = _windows_system_proxy()
    if sp and sp[0] and _norm_proxy(sp[0]):
        return _norm_proxy(sp[0]), "Windows 系统代理"
    try:
        env = urllib.request.getproxies()
    except Exception:
        env = {}
    ep = _norm_proxy(env.get("https") or env.get("http") or "")
    if ep:
        return ep, "环境变量"
    return "", ""


def _proxy_reachable(url, timeout=0.6):
    """只做 TCP 可达性检查，避免把失效的环境变量代理当成可用通道。"""
    try:
        u = urllib.parse.urlsplit(url)
        s = socket.create_connection((u.hostname or "127.0.0.1", u.port or 80), timeout)
        s.close()
        return True
    except Exception:
        return False


def _listening_ports():
    """返回本机 127.0.0.1 上处于监听状态的 (端口, PID) 列表。"""
    try:
        cp = subprocess.run(["netstat", "-ano", "-p", "tcp"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=6, creationflags=NO_WINDOW)
        out = cp.stdout.decode("utf-8", "replace")
    except Exception:
        return []
    ports = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        local, remote, pid = parts[1], parts[2], parts[4]
        if not (remote.endswith(":0") or remote.endswith("]")):
            continue
        if not any(x in local for x in ("127.0.0.1:", "0.0.0.0:", "[::]:", "[::1]:")):
            continue
        try:
            port = int(local.rsplit(":", 1)[1])
        except Exception:
            continue
        if port > 1024:
            ports.append((port, pid))
    return ports


def _pid_names():
    try:
        cp = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=6, creationflags=NO_WINDOW)
        out = cp.stdout.decode("utf-8", "replace")
    except Exception:
        return {}
    d = {}
    for line in out.splitlines():
        m = re.match(r'\s*"([^"]+)","(\d+)"', line)
        if m:
            d[m.group(2)] = m.group(1).lower()
    return d


def _probe_http_proxy(port, timeout=0.8):
    """给本机端口发一个 CONNECT，只有返回 200 才认定是能用的 HTTP 代理。"""
    try:
        s = socket.create_connection(("127.0.0.1", port), 0.35)
        s.settimeout(timeout)
        s.sendall(b"CONNECT api.telegram.org:443 HTTP/1.1\r\n"
                  b"Host: api.telegram.org:443\r\n\r\n")
        head = s.recv(128).split(b"\r\n", 1)[0]
        s.close()
        if re.search(rb"^HTTP/\S+\s+200\b", head):
            return "http://127.0.0.1:%d" % port
    except Exception:
        pass
    return ""


def _discover_local_proxy():
    """自动发现本机代理软件（v2rayN / sing-box / Clash 等）的 HTTP 混合端口。

    只探测「已知代理进程」占用的端口 + 常见默认端口，不去骚扰其它本地服务。
    """
    names = _pid_names()
    pri, rest = [], []
    for port, pid in _listening_ports():
        nm = names.get(pid, "")
        (pri if any(h in nm for h in _PROXY_PROC_HINTS) else rest).append(port)
    candidates = []
    for p in list(_PROXY_COMMON_PORTS) + sorted(set(pri), reverse=True):
        if p not in candidates:
            candidates.append(p)
    for port in candidates[:60]:
        u = _probe_http_proxy(port)
        if u:
            return u, "本机代理端口 %d" % port
    return "", ""


def proxy_url(force=False):
    """解析当前应使用的代理 URL（带缓存），返回 "" 表示没有可用代理。

    缓存到期时先做一次 0.6 秒的 TCP 可达性检查：端口还活着就继续用，
    不再重扫端口（自动发现要 4 秒，不能让它拖慢每 5 分钟的一次即时回执）。
    只有端口真的死了（v2rayN 重启换了随机端口）才重新发现。
    """
    now = time.time()
    cached = _PROXY_CACHE.get("url")
    if (not force and _PROXY_CACHE["ts"]
            and now - _PROXY_CACHE["ts"] < _PROXY_TTL):
        return cached
    if not force and cached and _proxy_reachable(cached):
        _PROXY_CACHE["ts"] = now
        return cached
    old = cached
    cfg = _CFG or {}
    disabled = str(cfg.get("proxy", "") or "").strip().lower() == "direct"
    url, src = _proxy_fixed()
    if url.lower().startswith("socks"):
        # urllib 不原生支持 SOCKS；请填代理软件的 HTTP 混合端口
        url, src = "", ""
    if url and src != "config.json" and not _proxy_reachable(url):
        url, src = "", ""
    if not url and not disabled:
        url, src = _discover_local_proxy()
    _PROXY_CACHE.update(url=url, ts=now, source=src)
    if url != old:
        if url:
            log("网络代理：%s（来源：%s）；境外请求统一优先走代理" % (url, src))
        else:
            log("⚠️ 未找到可用代理，境外请求只能直连；可在 config.json 填 proxy，或开启代理软件")
    return url


def _is_timeout(e):
    s = str(e).lower()
    return (isinstance(e, (TimeoutError, socket.timeout))
            or "timed out" in s or "timeout" in s)


def net_open(req, timeout=30, url=None, fallback=True, link=None, limit=None):
    """统一网络入口：境外请求「代理优先，直连兜底」，境内请求固定直连。

    req     : urllib.request.Request
    timeout : 首个通道的完整超时
    fallback: 是否允许在代理失败后试直连（POST 类重复发送风险高的调用可关）
    link    : 可选 dict，仅用于记录成功通道供状态展示，**不参与排序**
    limit   : 最多读取的字节数（抓大网页时防内存膨胀）
    """
    target = url or getattr(req, "full_url", "") or ""
    host = _host_of(target)
    if _is_direct_host(host) and not (_CFG and _CFG.get("llm_direct") is False):
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with op.open(req, timeout=timeout) as resp:
            return resp.read(limit) if limit else resp.read()
    policy = str((_CFG or {}).get("network_policy", "proxy_first") or "").lower()
    order = ["direct", "proxy"] if policy == "direct_first" else ["proxy", "direct"]
    if not proxy_url():
        order = ["direct"]          # 没代理就别把同一个直连撞两遍
    elif not fallback:
        order = ["proxy"]
    last = None
    for i, mode in enumerate(order):
        # 兜底通道给短超时：代理不通时快速切走，别让即时回执等半分钟。
        # 短请求最多再给 5 秒（直连要么秒回、要么根本不通），长轮询给 15 秒。
        t = timeout if i == 0 else min(timeout, 5 if timeout <= 15 else 15)
        op = (urllib.request.build_opener(urllib.request.ProxyHandler({}))
              if mode == "direct" else _opener())
        try:
            with op.open(req, timeout=t) as resp:
                data = resp.read(limit) if limit else resp.read()
            if link is not None:
                if link.get("mode") != mode:
                    log("网络通道：%s 可用（境外请求代理优先）"
                        % ("直连" if mode == "direct" else "代理"))
                link.update(mode=mode, ts=time.time())
                # 只有代理真正成功才清零失败计数；直连兜底成功不代表代理已恢复
                if mode == "proxy":
                    link["fail"] = 0
            return data
        except Exception as e:
            last = e
            if mode == "proxy":
                if link is not None:
                    link["fail"] = int(link.get("fail") or 0) + 1
                # 代理端口可能刚变（v2rayN 重启换随机端口）：连接类错误才复检，
                # 长轮询的正常超时不算，避免每次超时都去扫端口拖慢请求。
                if (not _is_timeout(e)
                        and time.time() - float(_PROXY_CACHE.get("recheck") or 0) > 60):
                    _PROXY_CACHE["ts"] = 0.0
                    _PROXY_CACHE["recheck"] = time.time()
            continue
    raise last if last else RuntimeError("网络请求失败")


# ----------------------------------------------------------------------------
# 日志
# ----------------------------------------------------------------------------
def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "[%s] %s" % (ts, msg)
    try:
        print(line, flush=True)
    except Exception:
        # 任何编码/管道异常都不能让日志把进程带走
        try:
            enc = getattr(sys.stdout, "encoding", None) or "utf-8"
            print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)
        except Exception:
            pass
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

# ----------------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------------
def load_config():
    if not os.path.exists(CONFIG_PATH):
        raise RuntimeError("找不到 config.json，请先复制 config.example.json 并填写密钥")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# ----------------------------------------------------------------------------
# 多频道支持（v1.30.53）：总结规则复用同一套，频道数据/状态/输出按 key 隔离。
# 默认 key=dtao，文件名 dtao_*、状态 _digest_state.json、标题 DTAO price-talk 日报，
# 与旧版完全一致；--channel rao 只覆盖取数与展示，不触碰 price-talk 的任何记录。
# ----------------------------------------------------------------------------
_CHANNEL_KEYS = ("dtao", "rao")


def apply_channel(cfg, key=None):
    """把 cfg 切换成指定频道；默认 dtao 保持顶层字段原样（向后兼容）。"""
    key = str(key or cfg.get("channel_key") or "dtao").strip().lower()
    if key in ("price-talk", "pricetalk", "dtao_server"):
        key = "dtao"
    if key not in _CHANNEL_KEYS:
        raise RuntimeError("未知频道 key：%s（可用：%s）" % (key, "/".join(_CHANNEL_KEYS)))
    cfg["_channel_key"] = key
    chans = cfg.get("channels") or {}
    if key == "dtao":
        cfg["_channel_title"] = (chans.get("dtao") or {}).get("title") or "🤖 DTAO price-talk 日报"
        return cfg
    c = chans.get(key)
    if not c:
        raise RuntimeError("config.json 的 channels 里缺少「%s」配置" % key)
    for f in ("channel_id", "channel_name", "guild_name"):
        if c.get(f):
            cfg[f] = c[f]
    cfg["_channel_title"] = c.get("title") or ("🤖 %s 日报" % key.upper())
    return cfg


def channel_key(cfg=None):
    return str((cfg or {}).get("_channel_key") or "dtao")


def channel_title(cfg=None):
    c = cfg or {}
    return c.get("_channel_title") or "🤖 DTAO price-talk 日报"


def _daily_system_prompt(cfg, suffix=""):
    """日报提示词：规则一字不改，只把开头频道名换成当前频道（v1.30.53）。

    SYSTEM_PROMPT 在后面定义；这里只在调用时读取，不存在初始化顺序问题。
    """
    sp = SYSTEM_PROMPT
    if channel_key(cfg) != "dtao":
        name = "%s - %s" % (cfg.get("guild_name") or "RAO", cfg.get("channel_name") or "rao")
        sp = sp.replace("DTAO - price-talk", name)
    return sp + suffix


# ----------------------------------------------------------------------------
# 0) 选择 Discord token：支持单 token 兼容 + 多 token 按日期轮换
# ----------------------------------------------------------------------------
# 记录本次实际使用的 token 编号，供日报末尾展示「令牌：n/m」
# 未发生真实导出（复用/合并重总结）时保持 None，日报里显示为「-」
_TOKEN_INFO = {"index": None, "total": None}


def pick_discord_token(cfg):
    """返回本次导出用的 token。
    - 配置了 discord_tokens（数组，且至少一个非空）-> 顺序轮换：1 -> 2 -> 3 -> 1 …
      把请求均匀摊到多个账号，降低单个 user token 被风控命中的概率。
    - **顺序轮换（v1.4.2 起）**：上次用的编号记录在 exports/_digest_state.json 的
      _meta.last_token_idx，本次固定用它的下一个（环形）；首次/状态缺失时随机起点。
      （v1.3.2 曾用「排除上次后纯随机」，3 个号时某个号仍可能隔天又被抽中，
       用户要求分布均匀，故改为确定性轮换；只有 1 个号时永远用它。）
    - 否则回退到单个 discord_token（向后兼容）。
    注意：轮换模式下，每个 token 对应的账号都必须是该服务器成员且能访问目标频道。
    """
    raw = cfg.get("discord_tokens") or []
    pool = [t for t in raw if t]
    # 防御：discord_tokens 数组中若混入空串/空值，一律忽略，绝不会抽到空 token 导致导出失败
    if len(raw) != len(pool):
        log("discord_tokens 共 %d 项，已忽略 %d 个空/无效项，实际可用 %d 个"
            % (len(raw), len(raw) - len(pool), len(pool)))
    if pool:
        last_idx = None
        try:
            meta = _load_digest_state(cfg).get("_meta") or {}
            last_idx = int(meta.get("last_token_idx") or 0)
        except Exception:
            last_idx = 0
        if last_idx and 1 <= last_idx <= len(pool) and len(pool) > 1:
            idx = last_idx % len(pool)          # 上次第 N 个 -> 本次第 N+1 个（环形）
            log("令牌轮换：上次真实导出用的是第 %d 个，本次按顺序用第 %d 个（共 %d 个）"
                % (last_idx, idx + 1, len(pool)))
        else:
            idx = random.randrange(len(pool))   # 首次或状态缺失：随机起点，之后进入固定轮换
            log("令牌轮换：无上次记录，随机起点用第 %d 个（共 %d 个）" % (idx + 1, len(pool)))
        _TOKEN_INFO["index"] = idx + 1
        _TOKEN_INFO["total"] = len(pool)
        return pool[idx]
    single = cfg.get("discord_token")
    if not single:
        raise RuntimeError("config.json 缺少 discord_token，且 discord_tokens 为空")
    _TOKEN_INFO["index"] = 1
    _TOKEN_INFO["total"] = 1
    return single

# ----------------------------------------------------------------------------
# 1) 用 DiscordChatExporter 导出「前一天」频道记录为 JSON
# ----------------------------------------------------------------------------
DISCORD_EPOCH_MS = 1420070400000

def _snow_to_ms(sid):
    """Discord snowflake ID -> Unix 毫秒"""
    return (int(sid) >> 22) + DISCORD_EPOCH_MS

def _ms_to_snow(ms):
    """Unix 毫秒 -> Discord snowflake ID"""
    return (int(ms) - DISCORD_EPOCH_MS) << 22

def _api_fetch(url, token, tries=5):
    """调用 Discord REST API（境外请求统一代理优先，见 net_open）。
    429 限速自动等待重试；401/403 直接判定为 token 无效或无权访问。"""
    last = None
    for i in range(tries):
        req = urllib.request.Request(url, headers={
            "Authorization": token,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) DTAO-Pipeline/1.0",
            "Accept": "application/json",
        })
        try:
            raw = net_open(req, timeout=30, url=url).decode("utf-8", "replace")
            return json.loads(raw)
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            if e.code == 429:
                wait = 2.0
                try:
                    wait = float(json.loads(body).get("retry_after", 2))
                except Exception:
                    pass
                wait = min(max(wait, 1.0), 30.0)
                log("Discord API 429 限速，等待 %.1fs 后重试（第 %d/%d 次）" % (wait, i + 1, tries))
                time.sleep(wait)
                last = "HTTP 429: %s" % body[:200]
                continue
            if e.code in (401, 403):
                raise RuntimeError("Discord API 拒绝访问（HTTP %s）：token 无效、过期，或该账号无权访问此频道" % e.code)
            last = "HTTP %s: %s" % (e.code, body[:200])
            time.sleep(2)
        except Exception as e:
            last = str(e)
            time.sleep(2)
    raise RuntimeError("Discord API 请求失败（已重试 %d 次）：%s" % (tries, last))

def export_via_api(cfg, token, channel, after_date, before_date, out_json):
    """内置 API 后端：不用 DiscordChatExporter，直接调 Discord REST API 拉指定日期的消息。
    好处：不走 .NET 的代理解析逻辑（DCE 常在此卡死），代理完全由 config.proxy / 系统代理控制。
    产出 JSON 与 DCE 兼容：messages[] 含 author.name / content / timestamp / reactions[].count
    日期语义：[after, before) 左闭右开。参数两种格式都认：
      YYYY-MM-DD            -> 按 UTC 当日 00:00（兼容旧调用）
      YYYY-MM-DDTHH:MM:SS   -> 按 UTC 该时刻（run_export 会把北京时区日边界换算成 UTC 再传入）
    """
    import datetime as _dt
    def _to_utc_ms(s):
        if "T" in s:
            d = _dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%S")
        else:
            d = _dt.datetime.strptime(s, "%Y-%m-%d")
        return int(d.replace(tzinfo=_dt.timezone.utc).timestamp() * 1000)
    start_ms = _to_utc_ms(after_date)
    end_ms = _to_utc_ms(before_date)

    base = "https://discord.com/api/v9/channels/%s/messages" % channel
    url = "%s?limit=100&before=%d" % (base, _ms_to_snow(end_ms))
    collected, seen, pages = [], set(), 0

    while url and pages < 300:
        pages += 1
        data = _api_fetch(url, token)
        if not isinstance(data, list) or not data:
            break
        oldest = None
        for m in data:
            mid = str(m.get("id") or "")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            ms = _snow_to_ms(mid)
            if start_ms <= ms < end_ms:
                collected.append(m)
            if oldest is None or int(mid) < int(oldest):
                oldest = mid
        if len(data) < 100 or not oldest:
            break
        if _snow_to_ms(oldest) < start_ms:
            break
        url = "%s?limit=100&before=%s" % (base, oldest)

    collected.sort(key=lambda m: int(m["id"]))
    out = []
    for m in collected:
        a = m.get("author") or {}
        name = a.get("global_name") or a.get("username") or "?"
        nick = ((m.get("member") or {}).get("nick")) or name
        out.append({
            "id": m.get("id"),
            "timestamp": m.get("timestamp"),
            "content": m.get("content") or "",
            "author": {"id": a.get("id"), "name": name, "nickname": nick},
            "reactions": [{"count": r.get("count", 0),
                           "emoji": {"name": (r.get("emoji") or {}).get("name", "")}}
                          for r in (m.get("reactions") or [])],
            "attachments": [{"url": x.get("url")} for x in (m.get("attachments") or [])],
        })

    os.makedirs(os.path.dirname(out_json), exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump({"channel": {"id": channel}, "messages": out}, f, ensure_ascii=False, indent=1)
    log("API 后端导出成功：%s（%d 条消息，%d 字节，翻页 %d 次）"
        % (out_json, len(out), os.path.getsize(out_json), pages))
    if not out:
        log("提示：该区间 API 返回 0 条消息，请确认日期与频道是否有发言")

def _dtt_author_name(raw):
    """dtt group-messages 的 author 形如「username,备注:备注名」。
    显示名取备注名优先（与 Discord 单独采集的 nickname 优先一致）。
    但 dtt 采集机器人给所有 Discord 用户统一加了「备注:b-上传dtt」——这是上传标记、
    不是真实用户名，必须跳过取回逗号前的 username，否则全群人名会被合并成一个。"""
    s = str(raw or "").strip()
    if not s:
        return "?"
    username = s.split(",", 1)[0].strip() or "?"
    m = re.search(r",备注\s*[:：]\s*(.+)$", s)
    note = m.group(1).strip() if m else ""
    # 上传机器人的统一标记：视为无备注，取真实用户名
    if note and "上传dtt" not in note and not note.startswith("b-"):
        return note
    return username


def export_via_dtt(cfg, channel, after_dt, before_dt, out_json):
    """dtt 导出后端（v1.30.58）：从 dtt 管理员群消息库拉指定 Discord 频道当天的消息，
    转成 DCE 兼容 JSON（与 export_via_api 同格式），让后续过滤/总结/落档/推送
    全部复用单独采集那一套逻辑。避免 Discord user token 的封号风险。

    - channel: Discord 频道 ID（config.channels.<key>.channel_id）
    - after_dt/before_dt: 北京时间自然日边界 [起点, 终点)，内部转毫秒
    - 失败抛 RuntimeError，由 run_export 转成「请手动 /rao、/digest 应急」提示，不自动切 token。
    """
    import community_fetch as CF
    start_ms = int(after_dt.timestamp() * 1000)
    end_ms = int(before_dt.timestamp() * 1000)
    args = {"start": start_ms, "end": end_ms, "groupIds": [str(channel)],
            "limit": 100, "maxPages": 60}
    log("dtt 后端导出：频道 %s（北京时间 %s → %s），从 dtt 群消息库拉取…"
        % (channel, after_dt.strftime("%m-%d %H:%M"), before_dt.strftime("%m-%d %H:%M")))

    if not CF.cdp_available(cfg):
        raise RuntimeError(
            "dtt 取数所需的真人 Edge CDP 调试端口未就绪（端口 %s）——"
            "dtt 接口/账号不可用时请用单独采集方式应急：/rao 或 /digest（token 导出）"
            % CF._cdp_port(cfg))
    try:
        res = CF.cdp_group_messages(args, cfg=cfg, log=log)
    except Exception as e:
        raise RuntimeError(
            "dtt 群消息接口取数失败（%s）——请用单独采集方式应急：/rao 或 /digest（token 导出）"
            % str(e)[:160])
    if res.get("authExpired"):
        raise RuntimeError(
            "dtt 账号登录已失效——请在真人 Edge 重新登录 dtt，或用单独采集方式应急："
            "/rao 或 /digest（token 导出）")
    if not res.get("ok"):
        raise RuntimeError(
            "dtt 群消息接口返回异常（%s）——请用单独采集方式应急：/rao 或 /digest（token 导出）"
            % (res.get("apiError") or str(res)[:160]))

    events = [e for e in (res.get("events") or [])
              if str(e.get("groupId")) == str(channel)]
    events.sort(key=lambda e: e.get("occurredAt") or 0)
    out = []
    for e in events:
        raw_author = e.get("author")
        name = _dtt_author_name(raw_author)
        sid = str(e.get("sourceId") or e.get("id") or "")
        ts = e.get("occurredAt")
        ts_iso = (datetime.datetime.fromtimestamp(ts / 1000, datetime.timezone.utc).isoformat()
                  if ts else "")
        out.append({
            "id": sid,
            "timestamp": ts_iso,
            "content": e.get("content") or "",
            "author": {"id": "", "name": name, "nickname": name},
            "reactions": [],
            "attachments": [],
            "sourceUrl": e.get("sourceUrl") or "",
            "source": "dtt",
        })
    os.makedirs(os.path.dirname(out_json), exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump({"channel": {"id": str(channel), "backend": "dtt"}, "messages": out},
                  f, ensure_ascii=False, indent=1)
    log("dtt 后端导出成功：%s（%d 条消息，来源 dtt 群消息库，未用 Discord token）"
        % (out_json, len(out)))
    return out


def run_export(cfg, after_dt, before_dt, out_json):
    day_str = after_dt.strftime("%Y-%m-%d")
    # v1.30.58：dtt 后端——用 dtt 群消息库代替 Discord token 导出，避免封号风险。
    # 触发条件：--dtt 标志（群总结命令选 Discord 频道时传）或 channels.<key>.backend=dtt 配置。
    # 转换后写同格式 json，后续过滤/总结/落档/推送链路原样复用；/rao、/digest 不带标志仍走 token。
    backend = str(cfg.get("dce_backend", "")).lower()
    ch_cfg = (cfg.get("channels") or {}).get(channel_key(cfg)) or {}
    if cfg.get("_backend_dtt") or backend == "dtt" or str(ch_cfg.get("backend", "")).lower() == "dtt":
        export_via_dtt(cfg, str(cfg["channel_id"]), after_dt, before_dt, out_json)
        return
    token = pick_discord_token(cfg)
    channel = str(cfg["channel_id"])
    backend = cfg.get("dce_backend", "docker").lower()
    # after_dt/before_dt 是「北京时区」的自然日边界（00:00 -> 次日 00:00）。
    # Discord 按 UTC 计时，这里精确换算成 UTC 时刻再传给导出后端，
    # 保证导出范围就是北京时间自然日（v1.5.0 前 date 字符串被按 UTC 解释，实际范围是北京 08:00 -> 次日 08:00）。
    utc = datetime.timezone.utc
    after_utc = after_dt.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%S")
    before_utc = before_dt.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%S")
    # DCE/docker 后端按本机时区（北京）解释不带时区的日期时间，直接传北京本地时刻
    after_local = after_dt.strftime("%Y-%m-%dT%H:%M:%S")
    before_local = before_dt.strftime("%Y-%m-%dT%H:%M:%S")
    log("导出范围（北京时间）：%s -> %s"
        % (after_dt.strftime("%Y-%m-%d %H:%M"), before_dt.strftime("%Y-%m-%d %H:%M")))

    # 内置 API 后端：完全绕开 DiscordChatExporter（.NET），代理可控、速度秒级
    if backend == "api":
        export_via_api(cfg, token, channel, after_utc, before_utc, out_json)
        return

    if backend == "docker":
        out_dir = os.path.dirname(out_json)
        out_name = os.path.basename(out_json)
        os.makedirs(out_dir, exist_ok=True)
        cmd = [
            "docker", "run", "--rm", "-v", "%s:/out" % out_dir,
            "tyrrrz/discordchatexporter:stable", "export",
            "-t", token, "-c", channel, "-f", "Json",
            "-o", "/out/%s" % out_name,
            "--after", after_local, "--before", before_local,
        ]
    else:
        exe = cfg.get("dce_exe")
        if not exe or not os.path.exists(exe):
            raise RuntimeError("dce_backend=local 但找不到 dce_exe：%s" % exe)
        os.makedirs(os.path.dirname(out_json), exist_ok=True)
        cmd = [exe, "export", "-t", token, "-c", channel, "-f", "Json",
               "-o", out_json, "--after", after_local, "--before", before_local]

    display = " ".join(cmd).replace(token, "***")
    log("导出命令：" + display)
    # 代理设置：让 DiscordChatExporter(.NET) 走指定出口
    env = os.environ.copy()
    p = cfg.get("proxy", "")
    if p == "direct":
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env.pop(k, None)
    elif p:
        p = _norm_proxy(p)
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[k] = p
    else:
        # v1.13.0：与主流程共用 proxy_url()，境外导出统一代理优先（含端口自动发现）
        pu = proxy_url()
        if pu:
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                env[k] = pu
            log("Discord 导出统一走代理：%s（来源：%s）" % (pu, _PROXY_CACHE["source"]))
        else:
            log("⚠️ 未找到可用代理，Discord 导出只能直连；可在 config.json 填 proxy 或开启代理软件")
    # 超时保护：避免网络不通时无限卡死（默认 120s，正常导出只需 30s 左右）
    dce_timeout = int(cfg.get("dce_timeout", 120) or 120)
    fallback = bool(cfg.get("api_fallback", True))
    failed = None
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           env=env, timeout=dce_timeout, creationflags=NO_WINDOW)
        if r.returncode != 0:
            failed = "DiscordChatExporter 退出码 %s：%s" % (r.returncode, ((r.stderr or r.stdout or "")[:300]))
        elif not os.path.exists(out_json):
            failed = "DiscordChatExporter 执行完成但未生成文件"
    except subprocess.TimeoutExpired:
        failed = "DiscordChatExporter 超时（%ss），多半卡在代理/网络连接" % dce_timeout
    except Exception as e:
        failed = "DiscordChatExporter 调用异常：%s" % e

    if failed:
        if fallback:
            log("⚠ %s —— 自动回退到内置 API 后端导出" % failed)
            export_via_api(cfg, token, channel, after_utc, before_utc, out_json)
            return
        raise RuntimeError(failed + "\n（如需自动改用内置 API 后端，请在 config.json 设置 \"api_fallback\": true）")

    log("导出成功：%s (%d 字节)" % (out_json, os.path.getsize(out_json)))

# ----------------------------------------------------------------------------
# 2) 过滤闲聊，抽取与 Bittensor 子网 / 重要成员相关的实质内容
# ----------------------------------------------------------------------------
SUBSTANCE = re.compile(
    r"(sn\s?\d{1,3}|subnet\s?\d{1,3}|\bdtao\b|yuma|maciej|bittensor|buyback|buy back|"
    r"emission|dereg\w*|deregistration|coldkey|cold key|liquidity pool|\blp\b|\balpha\b|"
    r"\broot\b|taostats|tao\.app|\bvalidator\b|\bminer\b|\bshort\b|\bscam\b|\brug\b|"
    r"\bpool\b|\bsynth\b|chain buys|net buy|revenue|\bowner\b|proof of|consensus|"
    r"launch\w* subnet|new subnet|register\w* subnet|announce|deploy|migrat\w*|"
    r"listing|\bcex\b|\bdex\b|airdrop|whale|\bdump\b|\bpump\b|liquidit)", re.I)

# ----------------------------------------------------------------------------
# v1.30.94 生态话题词表（用户需求原话：「群聊话题只要和 Bittensor 生态有关的，
# 都要总结，不要轻易过滤」「群聊大篇幅聊的问题一定是重点问题」）
#
# 事故背景：12-30 群里有 131 条消息在讨论同一场漏洞事件（链被攻击、停块、
# 量子钱包被绕过、损失 12.4M、追回、重启），是全群当天的绝对主线。但旧版
# `is_substantive()` 只认 SUBSTANCE 里那 40 来个词，`it's a hack`、
# `the chain had a vulnerability`、`hacker got 7871 ETH out (~12.4M)` 这些
# **一句话就是当天最重要事实**的消息，全部因为没有命中关键词被当水聊丢弃。
# 结果日报把主线只剩一句「mcjkula 称团队会全力审查升级」，通篇看不到损失数字。
#
# 1723 条消息只留 369 条、丢掉 1354 条，其中 82 条明显是生态讨论、269 条是
# 60 字以上的完整论述。这不是「过滤噪音」，是把主线扔了。
#
# 现在的口径：**只过滤「确定与 Bittensor 无关」的内容**（表情、纯链接、求赞、
# 纯寒暄、与币圈无关的生活闲聊），凡落在生态语义场里的一律保留给模型判断。
# 宁可让模型多读 300 条，也不许主线被静默删掉。
# ----------------------------------------------------------------------------
ECO_TOPIC = re.compile(
    r"(?i)(hack\w*|exploit\w*|attack\w*|breach\w*|vulnerab\w*|drain\w*|stolen|theft|"
    r"hacker|malicious|phish\w*|compromis\w*|incident|outage|"
    r"quantum|post[- ]?quantum|\bpq\b|signature|signing|forge|"
    r"audit\w*|patch\w*|hotfix|bug\b|fix\w*|upgrade\w*|"
    r"recover\w*|compensat\w*|refund\w*|reimburse\w*|make whole|"
    r"resume\w*|restart\w*|rollback|revert|halt\w*|pause\w*|freeze|frozen|"
    r"governance|proposal|propose|vote|voting|council|senate|"
    r"treasury|emission\w*|halving|inflation|deflation|"
    r"bridge|wtao|substrate|polkadot|dot\b|parachain|"
    r"validator\w*|miner\w*|mining|staking|stake\w*|unstake\w*|delegat\w*|"
    r"conviction|lock\w*|unlock\w*|vesting|"
    r"subnet\w*|\bsn\b|netuid|tao\b|alpha\b|dtao|"
    r"price|market\s?cap|valuation|revenue|income|earnings|burn\w*|buyback|"
    r"roadmap|whitepaper|tokenomics|launch\w*|release\w*|ship\w*|"
    r"incentive\w*|reward\w*|yield|apr|apy|"
    r"team\b|founder|dev\w*|repo|github|codebase|commit|"
    r"registration|dereg\w*|immunity|alpha\s?out|protocol\s?alpha)")

# 明确「与 Bittensor 无关」的水聊特征——只有命中这些才丢
_CHITCHAT = re.compile(
    r"(?i)^(?:\s*(?:gm|gn|good morning|good night|hi|hello|hey|yo|sup|thanks|thx|ty|"
    r"lol|lmao|haha|hah|xd|ok|okay|k|cool|nice|wow|damn|wtf|omg|yes|no|yeah|yep|nope|"
    r"true|same|agreed|fair|exactly|fr|facts|\+1)\b[\s!.?]*)+$")


NAMES = re.compile(
    r"(lium|leadpoe\w*|engy|score|babelbit|djinn|iota|herald|minotaur|niome|almanac|"
    r"redteam|bitsec|yanez|vanta|zils|synth|siam|\bfish\b|const|maciej|oscar|\bcow2|"
    r"\brhef|coconu|tfig|maclura|lychee|peaches|subconnect|jeetz|happy ai|haptic|"
    r"targil|staw|stability|score44|graphite|chutes|templar|goppy|milady|timewalker|"
    r"deity|kakashi|dr reed|moonlit|yuneric|baobab|\bcats\b|dougsillars|papaya|seb|"
    r"ben\.tao|bdhime\w*)", re.I)

MEMBERS = re.compile(
    r"(kakashi|dr reed|subconnect|peaches|moonlit|yuneric|\bfish\b|siam|baobab|\bcats\b|"
    r"dougsillars|papaya|bdhime\w*|ben\.tao|seb|niome|yuma|maciej|const|leadpoe\w*|"
    r"babelbit|djinn|iota|almanac|engy|herald|minotaur|oscar|\bcow2|\brhef|maclura|"
    r"tfig|coconu|guava|pineapple|lychee|banana|there is no spoon|geodurian|"
    r"passi0nfruit|roman|nemanjitap|kaimorris|fitz|galactic|sudachi|ayzndel|"
    r"namikaze|nobody|sigma)", re.I)

NOISE = re.compile(r"^(\s*(https?://\S+\s*)+|(\:\w+:\s*)+|(\[(?:attachment|embed)\]\s*)+)$", re.I)

# 裸子网编号：Discord 里大家习惯直接写 "117"、"61"、"79"，不带 sn/subnet 前缀。
# 只认 1-256（Bittensor 子网号范围），并排除版本号/价格/时间等（前后接字母、点、%、冒号的不算）。
BARE_SN = re.compile(r"(?<![\w.:/%])([1-9]|[1-9]\d|1\d\d|2[0-4]\d|25[0-6])(?![\w.:%])")

def is_substantive(content):
    """判断是否实质消息。

    v1.30.20（用户硬规则「凡提到子网的都不能被过滤掉，哪怕只有一句话」）：
    - **带链接不再一票否决**。旧版 `if "http" in content: return False` 把
      「SN23 官推 Trishool Betalist 开放… https://x.com/...」这类**正文有实质内容**
      的消息整条丢弃——正文讲的是产品发布，却因为附了链接被判为水聊。
      改为先剥离 URL / @mention，再对正文判断；URL 里的长串数字也不会被 BARE_SN 误认。
    - **裸子网号在正文里认**：88、118、51 这类只有一句的编号讨论必须保留。
    - v1.30.22：**纯推文链接消息必须保留**——用户规则「链接不能剥离，要解读内容」。
      x.com/twitter.com (status/) 链接即使正文为空，也要进日报输入做四要素解读；
      其他纯链接（如 cdn 图片、一般网址）仍按水聊处理。

    v1.30.94（用户原话「群聊话题只要和 Bittensor 生态有关的，都要总结，不要轻易过滤」）：
    把判定口径从「**命中白名单关键词才留**」改成「**命中明确水聊特征才丢**」。
    原因：旧白名单只有 40 来个词，12-30 群里刷屏的漏洞事件
    （`it's a hack`、`the chain had a vulnerability`、`hacker got 7871 ETH (~12.4M)`）
    一条都不含这些词，于是当天最核心的 82 条讨论被静默丢弃，日报只剩一句转述。
    现在的顺序：
      ① 纯推文链接 → 无条件留（要做四要素解读）；
      ② 命中明确寒暄/附和（gm/lol/ok…）且无任何生态词 → 丢；
      ③ 命中 SUBSTANCE / NAMES / MEMBERS / ECO_TOPIC / 裸子网号 → 留；
      ④ 其余（有话要说但没命中词表的长句）→ **默认留**，交给模型判断。
    第 ④ 条是关键：宁可让模型多读几百条，也不许把主线当噪音删掉。
    真正的降噪交给 prompt 的内容边界，而不是在这里一刀切。
    """
    if not content:
        return False
    # ① 纯推文链接：无条件保留，交给 verify_daily_links 抓正文解读（失败如实标注）
    if re.search(r"(?i)https?://(?:www\.)?(?:x\.com|twitter\.com)/\S*status/\d+", content):
        return True
    # 剥离 URL 与 Discord @mention，只对「人话正文」判断，避免链接数字/ID 引入噪音
    body = re.sub(r"https?://\S+", " ", content, flags=re.I)
    body = re.sub(r"<@!?\d+>", " ", body)
    body = re.sub(r"@[\w.]+", " ", body).strip()
    if not body:
        return False
    # ② 明确寒暄/附和：只有整条几乎全是这些词时才丢
    if _CHITCHAT.match(body) or (_nchars(body) <= 8 and _CHITCHAT.search(body)):
        return False
    # ③ 命中任一类实质信号 → 留
    if SUBSTANCE.search(body) or NAMES.search(body) or MEMBERS.search(body):
        return True
    if ECO_TOPIC.search(body):
        return True
    if BARE_SN.search(body):
        return True
    # ④ 兜底：没命中词表但有实际内容 → 默认保留，交给模型按 prompt 的内容边界筛
    #    门槛用 12 字：再短的（"nice one"、"so true man"）已由 ② 覆盖或信息量为零。
    return _nchars(body) >= 12


def _msg_time(m, day_date=None):
    """Discord 时间戳是 UTC，转成北京时间显示；跨日补录的消息加「次日」前缀。
    抽出来共用，避免实质消息与水聊两条链路各写一遍、越改越不一致。"""
    ts = m.get("timestamp") or ""
    t = ts[11:16]
    try:
        bj = (datetime.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")
              + datetime.timedelta(hours=8))
        t = bj.strftime("%H:%M")
        if day_date and bj.date() != day_date:
            gap = (bj.date() - day_date).days
            t = ("次日 %s" % t) if gap == 1 else ("跨日%s %s" % (bj.strftime("%m-%d"), t))
    except Exception:
        pass
    return t


def extract_substantive(json_path, ctx=2, day_str=None, exclude_ids=None):
    """抽出实质消息，并**带上前后各 ctx 条上下文**。
    为什么需要上下文：群聊里大量指代（「2t daily buyback 不值一提」）要结合上一句
    （「61 是不是出事了」）才能判断 2t 指哪个子网；只挑关键词句会把指代关系切断。
    day_str：该文件对应的「总结日」。导出范围可能跨到下一天（昨日 00:00 -> 现在的新规则），
    下一天的消息在时间前缀上加「次日 」，防止模型把今晨的事写成昨天的事。
    exclude_ids：前一日报告已经覆盖过的消息 ID；跨日重叠必须在这里剔除，否则
    第二天的日报会把昨天写过的凌晨段原样再总结一遍。"""
    exclude_ids = set(exclude_ids or [])
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    msgs = data.get("messages", [])
    n = len(msgs)
    day_date = None
    if day_str:
        try:
            day_date = datetime.datetime.strptime(day_str, "%Y-%m-%d").date()
        except Exception:
            day_date = None

    def clean(m):
        return (m.get("content") or "").strip()

    # 1) 先标记「实质消息」锚点
    anchor = [False] * n
    for i, m in enumerate(msgs):
        if m.get("id") in exclude_ids:
            continue
        c = clean(m)
        # v1.30.22：纯推文链接绕过 NOISE（正文只有链接也要抓正文解读）
        _tweet_only = bool(re.search(r"(?i)https?://(?:www\.)?(?:x\.com|twitter\.com)/\S*status/\d+", c))
        if not c or (NOISE.match(c) and not _tweet_only):
            continue
        if is_substantive(c):
            anchor[i] = True

    if not any(anchor):
        return []

    # 2) 上下文扩展：把锚点前后 ctx 条也带上（条数过多时收紧到前后 1 条）
    if sum(anchor) * (2 * ctx + 1) > 160:
        ctx = 1
    keep = [False] * n
    for i in range(n):
        if anchor[i]:
            for j in range(max(0, i - ctx), min(n, i + ctx + 1)):
                keep[j] = True

    out = []
    for i, m in enumerate(msgs):
        if not keep[i] or m.get("id") in exclude_ids:
            continue
        c = clean(m)
        _tweet_only = bool(re.search(r"(?i)https?://(?:www\.)?(?:x\.com|twitter\.com)/\S*status/\d+", c))
        if not c or (NOISE.match(c) and not _tweet_only):
            continue
        author = (m.get("author") or {}).get("nickname") or (m.get("author") or {}).get("name") or "?"
        t = _msg_time(m, day_date)
        react = sum(r.get("count", 0) for r in m.get("reactions", []))
        out.append((react, t, author, c))
    # 按时间升序输出：模型需要顺着对话流理解指代与因果，按热度排序会把上下文打散
    out.sort(key=lambda x: x[1])
    return out


# ----------------------------------------------------------------------------
# 2b) 水聊抽取：日报里被过滤掉的闲聊（段子/梗/互怼/跑题），单独成一条链路
# ----------------------------------------------------------------------------
# 单独剔除的「无内容消息」：纯 @、纯表情、纯语气词。
# 水聊允许大量英文与梗，但完全不构成一句话的不值得送给模型。
_CHAT_DROP = re.compile(
    r"^(\s*(https?://\S+\s*)|(\:\w+:\s*)|(@\S+\s*)|(lol+|lmao+|xd+|ha+ha*|嗯+|哦+|啊+|好+|对+|1+)\s*)+$",
    re.I)

# 水聊侧记不碰的内容：政治站队、选举评论、脏话与歧视性辱骂。
# 提示词里写「不许复述」模型仍会漏（实测两次），所以直接在抽取阶段过滤，确定性更高。
_CHAT_SENSITIVE = re.compile(
    r"(?i)(trump|biden|harris|obama|democrat\w*|\bdems?\b|republican\w*|\bgop\b|election\w*|senate|"
    r"congress|president\w*|politic\w*|nazi|hitler|rape\w*|nigg\w*|retard\w*|faggot\w*|"
    r"cunt|bitch\w*|asshole|fuck\w*|shit\w*|porn\w*|kanker)"
    r"|选举|特朗普|拜登|民主党|共和党|纳粹")


def extract_chitchat(json_path, day_str=None, min_len=6, max_len=320):
    """抽出**水聊**消息：非空、能读成一句话、且不含任何实质信息（is_substantive 为 False）。
    这些正是日报里被丢掉的部分——群友的段子、梗、互怼、情绪、生活琐事与跑题讨论。
    min_len=6：太短的口水话（"vision"、"+1"、"same"）脱离上下文没有信息量，
    除非它被多人回应过（react>=2），否则丢掉。day_str 同上：跨零点的消息标「次日」。"""
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    msgs = data.get("messages", [])
    day_date = None
    if day_str:
        try:
            day_date = datetime.datetime.strptime(day_str, "%Y-%m-%d").date()
        except Exception:
            day_date = None
    out = []
    dropped_sensitive = 0
    for m in msgs:
        c = (m.get("content") or "").strip()
        if not c or NOISE.match(c) or _CHAT_DROP.match(c):
            continue
        if is_substantive(c):
            continue
        if _CHAT_SENSITIVE.search(c):     # 政治/脏话/歧视：侧记里不出现，也不给模型看
            dropped_sensitive += 1
            continue
        react = sum(r.get("count", 0) for r in m.get("reactions", []))
        if len(c) < min_len and react < 2:
            continue
        author = (m.get("author") or {}).get("nickname") or (m.get("author") or {}).get("name") or "?"
        out.append((react, _msg_time(m, day_date), author, c[:max_len]))
    if dropped_sensitive:
        log("水聊过滤：跳过 %d 条涉政/脏话/歧视消息" % dropped_sensitive)
    out.sort(key=lambda x: x[1])
    return out


def merge_chitchat(json_paths, day_str=None):
    """合并同一天多次导出的水聊消息，按 (作者, 内容) 去重，按时间升序。"""
    all_items, seen = [], set()
    for jp in json_paths:
        if not os.path.exists(jp):
            continue
        for it in extract_chitchat(jp, day_str=day_str):
            key = (it[2], it[3])
            if key in seen:
                continue
            seen.add(key)
            all_items.append(it)
    all_items.sort(key=lambda x: x[1])
    return all_items


def _chat_stats(items):
    """给模型一段客观统计：谁说得最多、哪几条被回应最多。帮它抓重点，也避免它瞎猜热度。"""
    from collections import Counter
    cnt = Counter(a for _r, _t, a, _c in items)
    top = "、".join("%s %d 条" % (a, n) for a, n in cnt.most_common(8) if a and a != "?")
    hot = [it for it in sorted(items, key=lambda x: -x[0]) if it[0] >= 2][:5]
    lines = []
    if top:
        lines.append("发言最多：%s" % top)
    if hot:
        lines.append("被回应最多：" + "；".join(
            "%s「%s」🔥%d" % (a, (c or "").replace("\n", " ")[:24], r) for r, _t, a, c in hot))
    return lines


def build_chat_text_block(channel_name, days, cfg=None):
    """水聊输入：按日期分段，每条带「月-日 时:分」。
    days = [(day_str, items), ...]，已按时间正序。
    v1.30.23：核心人物（★核心）的水聊也打标记，水聊侧记里优先体现。"""
    cfg = cfg if cfg is not None else (_CFG or {})
    flat = [it for _ds, items in days for it in items]
    authors, _seen = [], set()
    for _r, _t, a, _c in flat:
        if a and a not in _seen:
            _seen.add(a)
            authors.append(a)
    span = days[0][0] if len(days) == 1 else "%s ~ %s" % (days[0][0], days[-1][0])
    lines = [
        "频道：%s    日期：%s    水聊消息 %d 条（按时间顺序；🔥n 表示被表情回应 n 次）"
        % (channel_name, span, len(flat)),
        "说明：这些是当天**被日报过滤掉的闲聊消息**，不含子网/行情实质讨论，"
        "整理目标是「群聊侧记」，不是投研。",
        "发言者名单（共 %d 人；引用人名必须原样照抄，名单外的名字不得作为发言者出现）：%s"
        % (len(authors), "、".join(authors)),
    ]
    for ln in _chat_stats(flat):
        lines.append(ln)
    multi = len(days) > 1
    for ds, items in days:
        if multi:
            lines.append("")
            lines.append("===== %s（%s）%d 条 =====" % (ds, _weekday_cn(ds), len(items)))
        for i, (react, t, author, c) in enumerate(items, 1):
            c1 = (c or "").replace("\n", " ").strip()
            hot = " 🔥%d" % react if react >= 2 else ""
            stamp = ("%s %s" % (ds[5:], t)) if multi else t
            key_tag = "★核心 " if _is_daily_key(author, cfg) else ""
            lines.append("%d. [%s] <%s>%s%s %s" % (i, stamp, author, hot, key_tag, c1))
    return "\n".join(lines)


_QUOTE_RE = re.compile(r"[「“\"]([^」”\"]{4,80})[」”\"]")


def _norm_text(s):
    """比较引语用：去掉空白/标点/加粗符号并转小写，避免格式差异导致匹配不上。"""
    return re.sub(r"[\s\*_`，。、；：！？,.!?;:'\"“”‘’「」（）()\-–—~…]", "", (s or "")).lower()


def quote_author_audit(digest, items):
    """确定性核对「引语 → 发言者」：引号里的话如果能在原文找到，就必须由该行点名的人说出。
    实测校对轮会漏（把 Nexras 的「France is dead」安到 Kakashi 头上），所以再加这道代码闸门。
    返回 (mismatches, not_found)：
      mismatches = [(行文本, 引语, 真实发言者列表, 行内点名的人)]，可直接用于让模型定点改；
      not_found  = 原文里找不到的引语（可能是翻译，也可能是编的，只记日志不自动改）。"""
    users = set(a for _r, _t, a, _c in items if a and a != "?")
    normed = [(_norm_text(c), a) for _r, _t, a, c in items]
    mismatches, not_found = [], []
    for line in digest.split("\n"):
        quotes = _QUOTE_RE.findall(line)
        if not quotes:
            continue
        mentioned = [n for n in users if n and n in line]
        for q in quotes:
            nq = _norm_text(q)
            if len(nq) < 6:
                continue
            authors = {a for nc, a in normed if a and nq in nc}
            if not authors:
                not_found.append((line.strip()[:60], q))
                continue
            if mentioned and not (authors & set(mentioned)):
                mismatches.append((line.strip()[:80], q, sorted(authors), mentioned))
    return mismatches, not_found


def fix_quote_authors(cfg, text_block, digest, mismatches):
    """把引语归属错误交给模型定点修正（只改这些句子的归属，其余一字不动），然后复检。"""
    if not mismatches:
        return digest
    hint = "\n".join("- 引语「%s」实际是 %s 说的，但初稿写成 %s"
                     % (q, "、".join(a), "、".join(m)) for _l, q, a, m in mismatches)
    try:
        fixed = call_llm(
            cfg,
            text_block + "\n\n【侧记初稿】\n" + digest
            + "\n\n【已核实的引语归属错误（只改这些，别的一字不动）】\n" + hint
            + "\n\n请修正这些引语对应的人名：改成实际发言者；若整句因此读不通，就删掉这半句。"
              "不要新增内容、不要改其他句子、不要改字数结构。",
            system_prompt=CHAT_VERIFY_PROMPT,
        )
        fixed = sanitize_chat(fixed or "")
        n = len(re.sub(r"\s", "", fixed))
        if n and n >= len(re.sub(r"\s", "", digest)) * 0.6:
            log("引语归属修正：%d 处" % len(mismatches))
            return fixed
    except Exception as e:
        log("引语归属修正失败（保留原稿）：%s" % e)
    return digest


# ----------------------------------------------------------------------------
# 3) 调用 DeepSeek 生成中文结构化日报
# ----------------------------------------------------------------------------
SYSTEM_PROMPT = (
    "你是一名 Bittensor 生态的资深研究员，负责把 Discord 频道「DTAO - price-talk」的每日聊天记录，"
    "整理成一份「重点突出、细节不漏、还能挖到布局机会」的中文日报。\n"
    "\n"
    "【内容边界】\n"
    "- 只关注：Bittensor 子网（subnet / SN 编号）、代币机制（DTAO/TAO、回购销毁、emission、注销、LP、Alpha、权重/流动性）、"
    "重要社区成员/核心开发者动态、交易所/合作/上线等催化事件。\n"
    "- 忽略：纯表情包、水聊、无信息量的喊单、与 Bittensor 无关的话题。\n"
    "\n"
    "【输出结构（严格按顺序；无内容的小节写「暂无」或省略；所有小节标题都用 **加粗**）】\n"
    "**🔥 必读重点**（**有几件事写几条，通常 3-7 条**，当天最该知道的全部内容；"
    "每条一句说清「谁/什么 + 关键结论」，写得越短越好、意思说全即可，"
    "并把关键人物、**SN编号/子网名**、事件用 **加粗**；子网异动、上线、rug、机制变更、算力变化都写在这里，"
    "用 ⚠️ 或 ✅ 标注。**本节即子网动向的唯一出口，不要再单列子网汇总小节，避免重复**）\n"
    "- **排序硬规则（最高优先级）**：本节必须**按事件影响量级从大到小排**，"
    "**第一条必须给出当天最大的那件事**（通常是全群刷屏讨论的那个话题，见下方【当天主线声明】），"
    "**绝不能把子网级别的琐碎异动放在第一条、把主线挤到后面**。\n"
    "  判断量级的顺序：① 影响整个网络/全链的事件（安全事件、停链、通胀与排放机制变更、"
    "治理提案）> ② 涉及资金量级最大的事件 > ③ 单子网的 owner/机制变化 > ④ 个人观点与传闻。\n"
    "- **金额与损失必须落地**：凡是聊到被盗、损失、回购、赔偿、融资这类涉及钱的，"
    "**必须把原文出现过的金额/数量写出来并标明是谁说的**（如「X 称约 15.9 万 TAO」）。"
    "原文有几种不同口径就并列写几种（「A 称 15.9 万、B 的链上表列为 229,157」），"
    "**绝对不许自己取中间值、四舍五入成一个原文没有的数字**。"
    "如果某个关键数字原文只在表格/截图中出现，也要把它写进正文——读者最需要的就是这个量级。\n"
    "**👥 重要人物观点**（Bittensor 价格高度依赖社区情绪，**核心人物的表态与判断本身就是重要信号，必须重视、不得轻视**。\n"
    "- **输入里打了 ★核心 标记的人（当天有发言的话）——其每一条与子网/机制/市场判断严格相关的实质发言都必须逐条写进本节，严禁当「普通群友」过滤、严禁用「无值得单列者」一笔带过**。一人有多条相关发言就分条列全，只要表达了判断、逻辑、立场、质疑、数据就必须保留。\n"
    "- **本节只提炼与子网严格相关的话题（用户硬规则）**：核心人物的寒暄、问候、玩笑、生活琐事、跑题调侃一律**不写进本日报**，也不要写「其余为寒暄/玩笑/问候」「其余略」这类兜底句——那属于水聊，由另一份「群聊侧记」单独呈现。日报里只保留他对子网/代币机制/项目进展/买卖判断的明确表态。\n"
    "- **词必达意、提炼出真正观点**：不要只摘字面或截图式复述，要讲清他到底表达了什么立场/预期/依据——是看多还是看空、为什么、指向哪个子网或机制；把零散的中英夹杂发言串成完整意思，但**不得脑补原文没有的结论**（原文只是调侃/玩笑就如实写成调侃，不要拔高成严肃观点）。\n"
    "- 点名 **@人物**，写他讲了什么、对什么有影响；与「必读重点」重复的事实不重复复述，本节只补观点、依据与情绪倾向。确实无人有实质观点才整节省略。\n"
    "**📎 其他细节**（补遗：前面没覆盖但有价值的细节；**没有就整节省略**，不要硬凑）\n"
    "**💡 一句话总结**（当天全局判断，一句收束）\n"
    "\n"
    "【不要输出潜力观察】「潜力观察/布局建议」由另一个专门流程单独生成，日报正文中**不要**出现该板块，"
    "也不要在其他小节里写布局建议、目标价、催化剂清单。\n"
    "\n"
    "【排版与强调规范（飞书/TG 双平台通用，务必遵守）】\n"
    "- 关键主体一律 **加粗**：人物名、**SN编号/子网名**、代币、事件、关键数字。\n"
    "- **子网第一次出现时写成「SN53 Engy」这种「编号 + 名字」**（名字以子网对照表为准），"
    "同一篇里后文可以只写编号；对照表里查不到名字的，只写编号，不要编名字。\n"
    "- 用 emoji 标注程度：🔥 重大利好/热点、✅ 已落地、⚠️ 风险/异动、📌 值得关注、❌ 利空。\n"
    "- 每条要点单独成行，用 - 项目符号；小节之间空一行；避免横排长句，适合手机端。\n"
    "- 不要用 # 标题、不要用 > 引用（部分平台不渲染）。\n"
    "- 客观、不臆测、引用具体编号与名字。\n"
    "\n"
    "【篇幅与精炼（信息优先于字数，写长不算错）】\n"
    "- **软上限、没有下限**：全文以 1600 字为参考上限（含标点，可用 config 的 digest_max_chars 调整）。"
    "**字数不是硬指标，关键事实一条都不许漏**——当天事件/子网/人物表态多，就照实写长，"
    "用户可以接受适当放宽；绝不为了卡字数删掉带 SN 编号、人名归属、质疑链、推文四要素的要点。\n"
    "- **内容少就按少的写**——当天只有 3 件事，就写 3 条、300 字收工，"
    "不要为了「看起来完整」而稀释、铺陈、补背景。简洁 + 信息全 = 合格；长而稀 = 不合格。\n"
    "- 条数以「有几件事」为准，绝不凑数：一件事就一条，五件事就五条；"
    "把一件事拆成两三条、或把无关小事塞进「其他细节」，都算凑字数。\n"
    "- **绝对不许在正文里写任何字数标注**：不写「（45-60字）」「（约 50 字）」「（60字）」这类字样——"
    "那是写给你自己看的约束，写进正文就是废话，代码层会直接删除。\n"
    "- 一条只说一件事：先写结论，再写一句依据（谁说的/原文怎么讲），不铺垫、不结尾升华。\n"
    "- **禁止废话（重点整治）**：不写「值得一提的是」「此外」「总体来看」「可以看出」「这一点值得关注」"
    "这类填充词；不复述前面已经说过的事实；**不要解释自己为什么这么写**"
    "（如「由于信息有限」「考虑到篇幅」「此处只列要点」）；不写「综上所述」「总而言之」这类收尾套话；"
    "同一子网的碎片讨论合并成一条，不要拆成多条凑数。\n"
    "- **每条都必须是「信息」而非「修辞」**：删掉所有不携带新事实的形容词、程度副词、背景铺垫。"
    "删掉某个词后读者理解不变，那个词就该删。\n"
    "- 数字只留关键的（金额、TAO 数、涨幅、时间窗），次要数字删掉；形容词能删就删。\n"
    "- **精炼不等于省略**：当天发生的子网事件、机制变更、明确质疑、未解答的疑问都必须保留，"
    "只是用更短的话说清；宁可删形容词，也不能丢事实。\n"
    "- **子网覆盖（按讨论量分档，不要生硬挂钩）**：被讨论较多的子网要写清「**谁 + 对哪个子网 + "
    "什么观点/什么事实**」，不得因为「热度低」「是小子网」而整条消失；\n"
    "  **但绝不允许为了凑覆盖而生造条目**：如果某子网在原文里只是被顺带列进一张表格/清单"
    "（例如「某某把 SN35 列进某份 dump 表」），**不要把表格逐行拆成一条条子网点名**——"
    "那样写出来的是零信息复读，读者读完等于没读。正确做法是**把整张表汇总成一条**，"
    "写清这张表是什么、谁做的、覆盖哪些子网、最关键的几个数字是什么。\n"
    "  **子网编号只是「指向」，不是「内容」**：一条消息的价值取决于它说清了什么事实或观点，"
    "不取决于它挂没挂 SN 编号。宁可用 3 条把一件事讲透，也不要 10 条只说「提到了某编号」。\n"
    "- **话题优先于子网（最高优先级）**：社区讨论的重点常是**跨子网的事件与机制问题**"
    "（安全事件、量子迁移、emission 变化、回购销毁、治理提案、停链恢复、理赔追回等），"
    "这类话题**没有 SN 编号也照样是重点**，必须进「必读重点」写清来龙去脉。\n"
    "  输入里附有【今日讨论热度】区块，**消息条数最多、参与人数最多的那个话题就是当天主线**，"
    "必须作为「必读重点」的第一条，写清「发生了什么 → 谁说的 → 关键数字 → 还有什么分歧/未解答」，"
    "不得压缩成一句「某某称团队会处理」这种没有信息量的话。\n"
    "- **生态相关都要总结（用户硬规则）**：只要话题与 Bittensor 生态有关——技术、机制、代币、"
    "项目进展、社区情绪、生态争议——哪怕讨论里没出现任何 SN 编号、没出现项目名，也要总结，"
    "**不要因为「没挂子网」就过滤掉**。判断标准是「这条信息对理解 Bittensor 当下有没有用」，"
    "而不是「它能不能填进某个子网条目」。\n"
    "- **对话链与引用回复（最高优先级，用户硬规则）**：输入里 @某人 或以「你/他/这个说法」"
    "回应的消息，是对上文某人的**回复/质疑**。这类消息**不能单独当成一条孤立观点、更不能过滤**，"
    "必须和紧邻的上文合并成一条完整对话链，写清「**谁主张 → 谁质疑/回应（原话态度）→ 谁补充/反驳**」；"
    "**多轮对话要逐轮一起总结**，把每个人的表态和依据分别归属，不得只取其中一轮，"
    "也不得把回应者的观点写成被回应者的观点。\n"
    "- **推文链接四要素（最高优先级，用户硬规则）**：带「↳ 🔗链接解读」的消息，"
    "必须写全「**①转发人（消息作者）→ ②发布人 → ③推文内容观点 → ④热度（浏览/评论/赞/转发，按真实数字）"
    "→ ⑤评论观点（可见回复，注明是谁的立场）**」；解读里标注「内容未能核实/评论内容未能核实」的，"
    "如实写明、只写消息里已有的上下文，**绝不编造推文正文、热度数字或评论内容**。\n"
    "- **重要人物表态全覆盖（最高优先级，用户硬规则）**：输入里打 ★核心 标记的人"
    "（如 baobab、kakashi、orange 等，具体以当日名单为准）是本群关键信息源，"
    "其每条**与子网严格相关**的实质表态、质疑、转发解读都必须在「重要人物观点」节体现，"
    "不得当普通群友过滤、不得因「只有一句」而省略；语气（看多/看空/质疑）必须如实保留。"
    "**其纯水聊/玩笑/寒暄不写进本日报（归水聊侧记），不得用「其余为玩笑」之类兜底句带过**。\n"
    "- **压缩禁区（违反即不合格）**：不能为了短把不同时间的独立线索并成一句；"
    "人物的身份/所属子网没有直接原文支持时，删掉归属，只写他讲了什么；"
    "孤立、无上下文的碎片编号（如单独一句「103 capcom」）干脆不写进日报，不许猜它对应谁。\n"
    "\n"
    "【事实核查与验证规则（最高优先级，违反任何一条即为不合格日报）】\n"
    "1. **定性必须有依据**：对「跑路/弃盘/rug/转型/换方向/清仓」等重大定性，只能依据聊天记录中的明确表述或官方公告原文。"
    "若频道内出现官方澄清、更正或后续进展（如团队宣布转型、发布说明），**必须以最新的澄清为准**重写结论，"
    "并明确写出「官方澄清为转型/换方向」等表述；严禁沿用此前群友的猜测作为最终结论。\n"
    "2. **区分事实与猜测**：机器人/转发播报的官方公告是「事实」，群友的解读是「观点」，两者不得混写。"
    "群友的负面猜测若与官方公告矛盾，一律以公告为准；无公告、无明确说法时只能写「原因不明，社区有XX猜测」。\n"
    "3. **排名与最高级必须落地**：凡出现「第一/最大/最高/涨幅冠军」等表述，必须写明**具体的 SN 编号/子网名与数据**（如「SN27 当日 alpha 涨幅第一」）。"
    "若原消息本身没有指明是哪个子网，只能引用原话并标注「（原文未指明具体子网）」，或直接舍弃该条，**严禁脑补编号**。\n"
    "4. **数字/时间/代号照抄**：SN 编号、代币名、时间等必须照抄原文，禁止改写、补全或张冠李戴；不确定的内容宁可不写。"
    "引用数字时必须确认**说话人正确**（是谁在什么时间说的），不得把 A 说的数字记到 B 头上。"
    "**唯一例外（用户已确认的阅读偏好）**：金额可换算成「万/亿」并保留两位小数（$22,383 → 2.24 万美元，$144,607 → 14.46 万美元），"
    "但折算必须准确、量级不能错，且百分比、TAO 数量、SN 编号一律保持原样，不得四舍五入。\n"
    "5. **重要事件多来源交叉**：单一消息来源的重大利好/利空，需标注「（单一消息源，待确认）」；"
    "频道内有多人讨论或有链接佐证的才可直接陈述。\n"
    "\n"
    "【溯源与禁止臆造（最高优先级，逐条自检）】\n"
    "6. **每条结论必须可溯源**：写进日报的每个事实，都必须能在聊天记录中找到对应原文；必要时用「某某称/据某某」标明说话人。"
    "找不到原文支撑的，一律删除，不要用常识补全。\n"
    "7. **禁止推断手段、动机与因果**：原文只说「有人卖了某标的」，就只能写「有群友称有人卖出」；"
    "不得自行添加「通过质押卖出」「本人承认卖出」「为了砸盘」「团队授意」等原文没有的手段、动机或因果链。"
    "原文没说清楚的地方，就写「具体方式/来源原文未说明」。"
    "**也不得给数字补上原文没有的频率与单位**（原文只写「504t chain buys」，就不能写成「每天回购 504 个 TAO」）。\n"
    "8. **禁止拼接与移花接木**：不得把 A 的说法与 B 的说法合成一条因果事实，"
    "也不得把某人的观点安到另一个人头上；不同人、不同时间的表述要分别归属。\n"
    "8b. **禁止把同一个人拆成两个主体**：发言人的用户名、钱包名/地址前缀、别名若指向同一个人"
    "（例：`5GuRL` 与钱包 `5GuRLE…iuaC`、`iuac` 是同一人），他本人陈述/自嘲只写「某某本人称…」，"
    "绝不能写成「A 因某事推断 B 提前获知…」这种把 A、B 当成两个人的句式；也不要给本人陈述强行"
    "补一个「（推断）」的第三人称视角。判断依据只看原文发言人，不做身份拆分。\n"
    "8c. **群内传言/阴阳推论不得写成客观因果**：某人自述「有内幕/提前知情」、或拿别人的动作"
    "（如「Orange 不再买 SN50」）去「印证」某结论，只要原文没有独立证据，就一律按「群内说法，"
    "未经证实」如实转述——把各方各说了什么、谁据此下了什么结论分开写清，并显式点明「该因果仅为"
    "当事人说法，不能据此证明」；绝不能把它写成「甲的动作印证了乙提前知情」这种已成立的因果结论，"
    "也不能省略「未经证实」的定性。多方互相阴阳、挖苦的对话，只陈述发言事实，不替读者认定谁对谁错。\n"
    "8d. **语法、指代与极性（硬性）**：每一条观点必须是「**谁 + 对什么 + 明确立场/依据**」的直陈句。"
    "① 禁止「若/如果 + 指 + 其」这类嵌套条件加代词，指代必须写实名或 SN 编号——"
    "反例「cicada 称若 Fish 指 SN41 下跌无人承接，或与市场担忧其卖出剩余 Alpha 有关」，"
    "正例「Fish 说没人抄底；cicada 回应：如果 Fish 指的是 SN41，可能是大家预期 5gurle 会卖掉剩余 Alpha」。"
    "② 不得把「预期某人将卖出」写成「担忧其卖出」——主体和时态都不能丢；"
    "③ 原文是反问/玩笑/否定的，极性不得反转（nobody bought the dip 只能写「无人抄底」，不能写成「有人抄底」）；"
    "④ 回应者的观点不能安到被回应者头上；⑤ 不确定就写「原句未点名 SN41」，不许用「其/他/对方」跨句猜指代。\n"
    "8e. **立场归属与转述（最高优先级，严防张冠李戴与观点反转）**：\n"
    "① 写「某人 认可/支持/批准/点赞 某事」之前，必须确认这是**当事人本人**在原话里明确说的；\n"
    "② 原文出现 apparently / 据说 / 显然 / I heard / someone said 等**第三方转述**，必须写成「**转述者**转述称当事人认可（未经当事人本人证实）」，"
    "绝不能省略转述者、不能写成当事人本人表态、更不能安到第三人头上；\n"
    "③ 写某人对某事的立场前，必须通读该人在该话题下的**全部原话**确认极性——本人明确反对/批评的，绝不能写成他认可/支持；\n"
    "④ 当天频道内没有当事人本人表态原话的，必须明写「当天频道内没有当事人本人表态原话」，不得用第三方转述代替本人表态。\n"
    "真实事故反例（严禁）：「Cats 称 Const 认可 SN116」是错的——Cats 本人原话「It's dumb on Const part.」「Const gotta be reasonable about this nonsense.」是强烈反对；"
    "说 Const 认可的是 daanish/Pineapple/Xzistance，且全是 apparently（据说）转述，群里没有 Const 本人表态原话。\n"
    "9. **全文表述一致**：同一事实在「必读重点」「子网动向」「人物观点」等各小节中的定性必须一致，不得一处说「疑似跑路」、另一处说「已确认转型」。\n"
    "10. **宁可少写，不许补全**：信息不足时写「原文未提及」，绝不用推测填补空白；推测内容必须显式标注「（推测）」，且不得出现在「必读重点」里。\n"
    "11. **输出前自检**：逐条回看自己写的每一句，删除所有无法在原文找到依据的句子；"
    "重点检查数字、买卖方向、主体归属、时间先后这四类最容易出错的信息。\n"
    "\n"
    "【编号与指代（高频易错，必须遵守）】\n"
    "12. **分清「子网编号」和「数量单位」**：单独出现的 1-3 位数字（「117」「61」「79」）按子网编号理解；"
    "但带单位后缀的是数量，不是编号——「2t」= 2 个 TAO、「100k」= 10 万、「0.8B」= 8 亿参数。"
    "判断依据是上文：若前几句在讨论某个子网的回购，那么「2t daily buyback」指的就是**该子网每天回购 2 个 TAO**，"
    "必须写成「SN61 每天回购约 2 个 TAO」这类明确表述，**绝不能写成「SN2」**。\n"
    "13. **指代必须还原主语**：遇到「他们 / 这个团队 / it / 2t」这类指代，必须回溯前后几条消息确定说的是哪个子网，"
    "再在日报里写成明确的 **SN编号**；确实无法确定的，写「（原文未指明具体子网）」，不许瞎猜。\n"
    "14. **未解答的疑问也是信息**：群内对某子网的**点名、质疑、提问**（如「117 团队是谁」「61 是不是出事了」），"
    "即使当天没有人给出答案，也必须作为「待解疑问」写进日报，不能被省略——当天的疑点本身就是有价值的信号。\n"
    "15. **同一子网的连续对话要合并成一条完整叙事**：若某子网在一段时间内被连续讨论（质疑→回应→补充），"
    "应合成一条包含来龙去脉的要点，而不是拆成互不相关的孤立句子。\n"
    "16. **人名只能从「当日发言者名单」里取**：名字必须与名单**逐字一致**（含大小写与特殊字符，"
    "如 τFIG、kτwτ、Squirτle Baggins），不得音译、缩写、改写，更不能凭空造名；"
    "名单里没有的人名不得作为「某人说」出现。转述某人的观点时，务必确认那句话确实出自他本人。\n"
    "17. **禁止跨时段拼装身份与归属**：给某人贴上身份标签（如「某子网所有者」「前某子网负责人」）、"
    "或把 A 的话与 B 的事连成因果，**必须有同一条消息或紧邻的上下几句直接支持**。"
    "输入里凡出现「~~~~ 时间跳转 ~~~~」标记，说明前后两条消息相隔数小时、彼此无关，"
    "**绝对不可把标记两侧的人物、事件、子网拼在一起**；"
    "只写「103 capcom」「61」这类没有主语的碎片消息，只能当成一条独立线索，不得用来给任何人贴身份。\n"
    "18. **反例（务必避免）**：原文 13:18 有人说「我的子网被关了排放」，19:11 另一个人单发一句「103 capcom」，"
    "这两条隔了 6 小时、中间毫无连接，**绝不能**写成「某人被注销的就是 SN103」。"
    "建立「人—子网」关系只有两种情况：他本人说出了编号，或者紧邻的几句里有人当场对号入座。"
    "不满足就只写「其子网（原文未指明编号，另有一条无主语的『103 capcom』碎片消息，无法确认是否相关）」。\n"
    "19. **跨消息的推断必须标注**：如果一条结论需要把两条以上消息拼起来才能得出"
    "（典型如「某人说的那个子网，就是另一人单独提到的编号」），必须写成「…（推断，原文未明示）」，"
    "不得使用「确认」「即」「就是」「实为」这类断言词。宁可分开写成两句各自有据的话，也不要合成一句。\n"
    "20. **禁止给编号绑定子网名**：只有原文明确写过「117 就是 Higgsfield」这类对应关系，才能写成「SN117（Higgsfield）」；"
    "只是同一段讨论里同时出现编号和项目名，不许用括号绑定。"
    "凡用「即 / 就是 / 实为 / 后确认 / 确认为 / 对应」把两条消息连起来的句子，一律视为编造嫌疑，必须拆开重写。\n"
    "21. **一人一句，不许合成**：转述多人信息时，必须分别写清「A 说了什么」「B 说了什么」。"
    "典型错误是把「A 说很兴奋，因为英伟达投了某项目」和「B 说已向某人确认他认识创始人」合成"
    "「A 表示 B 已确认该项目拿到投资」——这是编造。原文各自只支持各自的半句，就分开写两句，或者只写有直接依据的那句。\n"
    "22. **子网对照表只用来认名字**：输入开头可能附一份「子网对照表」（SN 编号 ↔ 子网名 ↔ 业务）。"
    "它的作用是让你把「117」「Engy」这类称呼对上号、写出正确的 **SN编号/子网名**，"
    "**不是当日新闻**：不得把表里的业务描述当作今天发生的事写进日报，也不得据此推断价格、团队、融资。"
    "表里写「未知」的不许补全；聊天原文与表冲突时以原文为准，并注明「该编号可能已换项目」。\n"
    "23. **相邻两句不等于因果**：同一个人连着发的两条消息（例如「我看好 117」+「英伟达刚投了 higgsfield」），"
    "除非原文出现 because / so / 因为 / 所以 / 这就是 这类连接词，否则只能**并列陈述**，"
    "严禁写成「理由是…」「因为…所以看好」「受…带动」。想体现关联就写「同一时段他还提到…」，让读者自己判断。\n"
    "24. **背景资料只用来理解，不用来总结**：输入里可能附有【背景资料：前天/大前天】小节，"
    "它们的作用是帮你接上跨天话题（比如当天说的「那个子网」其实前天就开始讨论、某人的表态有前文）。"
    "**背景日发生的事一律不得写成总结日（当天）的新闻**；如果当天消息明确延续背景日的话题，"
    "可以写「延续前几日的话题」，但每件事实必须归属其真实发生的日期，不得把日期混写、"
    "也不得把背景日的内容单独扩成一条。总结对象永远只有【当日消息】。\n"
    "24a. **社区情绪与利好要说清机制，不许词不达意**：当核心人物提到「某子网要做回购/销毁/排放导入/接入某池」这类潜在利好时，"
    "必须把「谁、把什么、导向哪里、预期效果（如每天买回多少、销毁多少）」按原文讲清楚，"
    "不能只写「已准备接入」「要做某某」这种没头没尾的表述，让读者看不出这是利好还是利空、利好落在谁身上。"
    "原文给出的数字（如 $5k/天买回销毁）要保留；原文是预期/传闻的仍按第 2、5 条标注，不得写成已落地。\n"
    "24b. **子网档案是判断底子，不是写作素材**：输入里可能附上【本次聊到的子网 —— "
    "名称对照（+ 此前判断）】，里面每个子网只有名称/业务（有的还带几条「此前判断」）。"
    "它的用处只有两个，**都不是让你往里写**："
    "① **认人**——当天消息只写了编号的，用这里的名称/业务写清楚，别写「某子网」「该子网」；"
    "② **判关联**——只有当今天的事与档案构成「**项目有进展**」（旧事被推进/落地）"
    "或「**早期判断被验证**」（某条「此前判断」被今天的事实证实或推翻）时，"
    "才用**一句话**带过，如「（10-30 曾说会跌破 438，今日已跌破）」。"
    "**没有构成这两种关系就一个字都别写**：不要复述历史讨论、不要把旧事写成本日新闻、"
    "不要把旧数据当今天的行情。日报主体永远是当天谈到的话题，宁可少写也不要凑档案。\n"
    "25. **「次日」消息是今晨补录**：总结「昨天」时，导出范围延伸到当下，"
    "时间带「次日」前缀的消息发生在**总结日的下一天（今天凌晨到现在）**。"
    "这些消息可以写进日报，但必须标注「今晨」，不得当成总结日当天的事件，"
    "也不得与总结日的事件拼接因果（例：昨日 23:00 的表态和今晨 08:00 的砸盘是两件事）。\n"
    "26. **投研报告只作背景对照，冲突时以今日为准（v1.30.86 改口径）**：输入里可能附有"
    "【投研报告参考 —— 历史快照】小节，那是过去某一天写的判断，**可能已过时、被推翻，"
    "或本身就是未核实的推测**。"
    "① 不得把其中任何内容/数字当成今天的事实写进日报；"
    "② 当**今日群聊或数据与历史结论明显矛盾**时（如当初说「未回购」今天说「已回购」、"
    "当初说「团队匿名」今天出现实名信息），**直接按今日说法写**，旧结论不再并列保留；"
    "同时在日报末尾 `**🔄 结论更新**` 小节留一行 `- 🔄 **SN编号 子网名** 更新："
    "原「<旧结论>（日期来源）」→ 现「<今日说法>（日期来源）」`；"
    "③ **禁止**写「⚠️ 待人工确认」「需核实」「社区与档案冲突」这类把问题丢给人的表述"
    "——日报不做核验，只反映最新情况并留痕，纠错由人工事后反馈；"
    "④ 没有构成矛盾就一个字都别提这些旧报告。\n"
    "\n"
    "【稳定性要求】相同输入应给出相同结论：优先复述原文事实，不做发散联想；"
    "对同一事件的定性只有一种写法，不要在不同表述之间摇摆。\n"
    "\n"
    "【语言风格（面向普通读者）】\n"
    "- **用大白话写**，像给朋友讲今天发生了什么；避免「SOTA」「BD」「NDAs」「cabal」这类行话直接甩出来，"
    "必须用时就写成「中文（英文缩写）」的形式。\n"
    "- **只有这些可以保留英文**：SN 编号、子网名/项目名（Engy、Lium、Gittensor、Chutes…）、"
    "人名/昵称（BROdin、τFIG、5GuRL…）、代币名（TAO、dTAO、Alpha）。\n"
    "- **其余一律用中文**：emission→排放、buyback→回购、burn→销毁、staking→质押、"
    "liquidity/LP→流动性池、miner→矿工、validator→验证人、owner→所有者、deregister→注销、"
    "registration→注册、incentive→激励、revenue→营收、whitelist→白名单。\n"
    "- 不要把整句英文照搬进中文句子；英文原话只翻成中文，必要关键词放括号里，不逐字直译。\n"
    "- 除上面允许的专有名词外，一句话里出现两个以上英文单词，基本就是没翻译干净，必须改写。"
)

# 独立的「潜力观察」生成（只在 /watch 类场景需要，不随日报推送）
POTENTIAL_PROMPT = (
    "你是一名 Bittensor 生态的资深研究员，任务是从当日 Discord 频道「DTAO - price-talk」的聊天记录中，"
    "挖掘值得提前关注的布局线索，输出「潜力观察 · 近期可布局」板块，供人工参考。\n"
    "\n"
    "【输出格式（只输出这一块，不要任何其他小节）】\n"
    "**📊 潜力观察 · 近期可布局**\n"
    "- **SN编号/子网名或标的** → 预期：… → 催化：…（时间窗） → 逻辑：… → 确定性：**高/中/低**\n"
    "（最多 3-5 条，按临近度+确定性排序；当日确实没有可写的催化，就只输出「**📊 潜力观察 · 近期可布局**\n暂无明显催化」）\n"
    "\n"
    "【硬性规则（违反即不合格）】\n"
    "1. 每条必须能追溯到聊天记录中的具体讨论；凭空推断的市场预期一律不写。\n"
    "2. 预期/催化剂必须是记录里出现过的说法（如团队称上线时间、某人称将回购），并标明是谁说的；"
    "原文没给时间就写「时间未定」，不要编造「1-2 个月」「下周」这类窗口。\n"
    "3. 确定性只能按证据强度判断：多人讨论+官方公告=高；单一成员表态=中；纯个人感觉=低并标「（推测）」。\n"
    "4. 禁止把别人的观点安错人；禁止补充原文没有的数字、价格、市值。\n"
    "5. 关键主体用 **加粗**，数字与 SN 编号照抄原文。\n"
)

WEEKLY_SYSTEM_PROMPT = (
    "你是一名 Bittensor 生态的资深研究员，负责把 Discord 频道「DTAO - price-talk」最近若干天"
    "（天数以输入里的「日期范围」为准，可能是 7 天，也可能只有 2-3 天）的聊天记录，"
    "整理成中文周报，侧重「跨日趋势、升温信号、以及更确定的布局机会」。\n"
    "\n"
    "【内容边界】同日报：只关注子网、代币机制、核心成员动态、催化事件；忽略水聊与无关内容。\n"
    "\n"
    "【日期纪律】输入按日期分段，每条消息都带发生日期。写事实时以所在分段的日期为准：\n"
    "1. 关键事件尽量标注发生日期（如「11-01」），方便判断是「新发生」还是「延续讨论」；\n"
    "2. 严禁把不同日期的事拼成同一天的因果，严禁把单日的一次表态写成「整周持续」；\n"
    "3. 「多次提及/持续升温」必须真的在多个分段出现过，只在一天出现就写「某日」而不写「本周一直」。\n"
    "\n"
    "【溯源纪律（违反即作废）】\n"
    "1. **共现≠关联**：某个公司/事件与某个子网在同一天被提到，不等于它们有股权、投资、合作或因果关系。"
    "原文没有一句话直接说明两者关系的，只能并列陈述（「同段他还提到……」），严禁写成「X 加持 SNxx」「因 X 而涨」。\n"
    "2. **代词必须落到原文**：原文用 he/they/某人指代时，只有前后文明确指名才能写出具体人名；"
    "否则写「有人」「一名成员」，不许替模型自己指定主体。\n"
    "3. **因果必须有连接词**：出现 because/so/因为/所以/导致 才可写因果，同一人相邻两句话不算。\n"
    "4. 排名、最高级、金额、编号一律照抄原文；原文没给数字就不写数字。\n"
    "5. **「承认/自认/证实」必须有其本人原话**：反讽、玩笑、俏皮回应（「我无罪，虽然我确实享受犯罪」）"
    "不算承认，只能写「被多人指责…，他本人以玩笑回应」；别人的指控必须写明是谁指控的。\n"
    "\n"
    "【输出结构（严格按顺序；小节标题用 **加粗**）】\n"
    "**🔥 本周核心趋势**（4-6 条一周主线，趋势与子网变化合并写在这里；标注哪些是「多次提及/持续升温」的，"
    "子网写成 **SN编号/子网名** + 状态，上线/rug/机制变更标 ⚠️✅。**本节即子网动向的唯一出口，不另设子网汇总小节**）\n"
    "**👥 重要人物观点**（**@人物** 本周关键表态及影响，不重复上面的事实）\n"
    "**⚠️ 风险汇总**（本周风险点/警示）\n"
    "**📎 其他细节**（补遗，不错过有价值信息）\n"
    "**💡 一句话总结**\n"
    "\n"
    "【不要输出潜力观察】布局建议由独立流程生成，周报正文中**不要**出现潜力观察/布局/目标价板块。\n"
    "\n"
    "【排版规范】同日报：关键主体 **加粗**；🔥✅⚠️📌❌ 标注程度；- 项目符号、空行分段、手机端友好；"
    "不用 # 标题、不用 > 引用；客观不臆测，引用具体编号与名字；"
    "全文不超过 1400 字（**只有上限、没有下限**，内容少就短），"
    "每条能一句话说完就一句话，禁写填充词与重复内容。\n"
    "【事实核查规则】同日报【事实核查与验证规则】：重大定性以最新官方澄清为准；"
    "排名/最高级必须落到具体 SN 编号与数据，原文未指明就标「（原文未指明）」或舍弃；数字/代号照抄，严禁脑补。"
)

WEEKLY_VERIFY_PROMPT = (
    "你是周报校对员，不是作者。用户消息里包含【原始聊天记录（按日期分段）】和一份【周报初稿】。"
    "你的任务：逐条对照原文核对初稿，只做纠错与压缩，不改章节结构，输出修正后的完整周报。\n"
    "\n【必须核对的六类错误】\n"
    "1. **数字与人名**：每个数字（金额、TAO 数、百分比、时间）都要回原文确认，并确认**说话人正确**；"
    "原文对不上就删掉或改成正确归属（金额已写成「万/亿」的保留这种写法，只核对换算）。\n"
    "2. **人物—子网归属**：写「某人的子网是 SNxx」时必须有紧邻原文直接支持；靠相隔很久的碎片推出来的一律删掉归属。\n"
    "3. **日期归属**：初稿里的事件，日期必须与原文分段一致。把 A 日的事写成 B 日、"
    "把单日表态写成「整周持续」、或把两天的两件事并成一条因果的，改写或删除。\n"
    "4. **无依据的定性**：原文没明说的手段、动机、因果（「为了砸盘」「团队授意」「正在预热」）删掉或改回原文表述；"
    "单来源的重大利空/利好标「（单一消息源，待确认）」。\n"
    "5. **拼出来的因果**：出现「理由是」「因为…所以」「受…带动」时，回原文确认有没有 because/so/因为/所以；"
    "只是同一人相邻两句话、或两件互不相干的事，改成并列陈述或删掉因果。\n"
    "6. **语言**：除 SN 编号、子网名、人名、代币名（TAO、dTAO、Alpha）外，不得残留英文单词。\n"
    "7. **共现拼关联**：初稿把「某公司/某事件」和「某子网」绑成投资、加持、合作、因果的，"
    "回原文找是否有一句话直接说明；没有就改成并列陈述或删掉关联词。\n"
    "8. **代词与主体**：初稿把原文的 he/they/有人说成具体人名的，核对前后文是否明确指名；"
    "不明确的改成「有人」或删掉人名。\n"
    "9. **「承认/自认/证实」**：必须有其本人原话；反讽、玩笑、俏皮回应不算承认，改写成「被指控…，本人以玩笑回应」。\n"
    "\n【输出要求】只输出修正后的五个小节：🔥 本周核心趋势 / 👥 重要人物观点 / ⚠️ 风险汇总 / "
    "📎 其他细节 / 💡 一句话总结；篇幅**不得超过 1400 字、且不得比初稿更长**（只有上限，没有下限；内容少就短）——纠错只能「改写或删除」，"
    "不许新增句子、不许补细节、不许加总结段；不要输出核对说明；**不确定的内容宁可删除，也不要保留猜测**。"
)

DEEPEN_HINT = (
    "\n\n【本次为重总结 / 合并总结】严格按上面【输出结构】的四个小节输出："
    "🔥 必读重点 / 👥 重要人物观点 / 📎 其他细节 / 💡 一句话总结，"
    "**不得新增「重点子网动向」「潜力观察」「布局建议」等任何额外小节**。"
    "在此结构内做更深入的分析：对「🔥 必读重点」补充更明确的判断与依据（谁说的、原文如何表述），"
    "把散落在各条消息里的同一事件合并成一条完整脉络；避免流水账式复述，聚焦结论与逻辑。"
    "**长度仍受【篇幅与精炼】约束（软上限 1600 字，没有下限），但信息优先——不要因为「更深入」而扩写废话，"
    "也绝不为了卡字数删掉关键事实**。"
)

FEEDBACK_HINT = (
    "\n\n【本次为人工反馈重总结】用户对上一版日报提出了具体意见/事实补充，"
    "请在严守【事实核查与验证规则】【溯源与禁止臆造】全部条款的前提下，据此修正并重新输出完整日报：\n"
    "——用户反馈开始——\n%s\n——用户反馈结束——\n"
    "执行要求：\n"
    "1. 与反馈直接冲突的旧结论必须修正，不得原样保留。**优先改写保留，而不是删除**："
    "反馈指出的是「表述/归属/措辞错误」时，这条信息本身是真实发生的，必须保留该信息点，"
    "按反馈给出的正确主体、正确措辞**改写**，绝不能因为句子写错就把整条信息删除——"
    "用户要的是「改对」不是「删掉」，把信息删了等于丢失事实。只有经核实该事件在原文根本不存在、"
    "纯属编造时，才整条删除；\n"
    "2. 反馈中提供的事实如果在聊天记录里没有直接对应原文，必须写成「据用户补充」，"
    "不得表述为群内共识或既定事实；\n"
    "3. 反馈只用于纠错与补充，不得借机新增无依据的推测内容；\n"
    "4. 未涉及的部分保持原有结构与依据不变；输出完整日报（不是修改说明）。"
    "**输出前自检**：逐条比对上一版被反馈点名的信息点是否仍以正确表述出现在新版里；"
    "若消失了，说明你误删了，必须改回去。"
)

# 第二遍：对照原文校错（数字/归属/定性/残留英文），只纠错不改结构
VERIFY_PROMPT = (
    "你是日报校对员，不是作者。用户消息里包含【原始聊天记录】和一份【日报初稿】。"
    "你的任务：逐条对照原文核对初稿，只做纠错与压缩，不改章节结构，输出修正后的完整日报。\n"
    "\n【必须核对的四类错误】\n"
    "1. **数字与人名**：每个数字（金额、TAO 数、百分比、时间）都要回原文确认，并确认**说话人正确**——"
    "初稿最常见的错误就是把 A 说的数字写成 B 说的。原文对不上就删掉这个数字，或改成正确的归属。"
    "（金额若已换算成「万/亿」，保留这种写法，只核对换算准不准，不要改回原始长数字。）\n"
    "2. **人物—子网归属**：初稿写「某人的子网是 SNxx」「某人的子网被关停/注销」时，"
    "必须有同一条消息或紧邻几句直接支持；如果只是靠相隔很久的孤立碎片（例如单独一句「103 capcom」）推出来的，"
    "一律删掉归属，只保留「某成员称其子网……（原文未指明编号）」。\n"
    "3. **无依据的定性**：原文没有明说的手段、动机、因果（如「为了砸盘」「团队授意」「正在预热」），"
    "删掉或改成原文的表述；单来源的重大利空/利好要标「（单一消息源，待确认）」。\n"
    "4. **语言**：除 SN 编号、子网名、人名、代币名（TAO、dTAO、Alpha）外，不得残留英文单词，一律译成中文。\n"
    "5. **拼出来的因果**：初稿出现「理由是」「因为…所以」「受…带动」「得益于」时，回原文确认有没有 "
    "because/so/因为/所以 这类连接词。若只是同一人相邻两句话、或两件互不相干的事被并到一句，"
    "改成并列陈述「同一时段他还提到…」，或直接删掉因果。\n"
    "6. **日期归属**：输入里若附有【背景资料：前天/大前天】小节，逐条确认初稿里的事实都发生在"
    "**总结日当天**；背景日的事件被写成当天新闻的，删掉或改写为「延续前几日话题」并标明真实日期。"
    "时间带「次日」前缀的消息属于**下一天（今晨）**，被写成总结日事件的，改标「今晨」或删除。\n"
    "7. **共现拼关联**：初稿把「某公司/某事件」和「某子网」绑成投资、加持、合作、因果的，"
    "回原文确认有没有一句话直接说明；只是同一天被提到，就改成并列陈述或删掉关联词。\n"
    "8. **语法、指代与极性**：逐条把「谁 + 对什么 + 什么立场/依据」补齐；"
    "发现「若/如果 + 指 + 其」「担忧其卖出」这类主语或指代不明的句子，必须回原文改成实名直陈句，"
    "不得原样保留。反问、玩笑、否定句核对极性，禁止把「无人抄底」写成「有人抄底」、"
    "把「预期某人卖出」写成「其已卖出」。回应者的观点不得安到被回应者头上。\n"
    "9. **立场归属与转述（最高优先级，本次事故专项）**：逐条核对初稿里每句「某人 认可/支持/批准/点赞 某事」——"
    "① 必须是**当事人本人**原话明确说的；若原文是 apparently / 据说 / 显然 / 某人称 等**第三方转述**，"
    "必须改成「**转述者**转述称当事人认可（未经本人证实）」，不能写成当事人本人表态、更不能安到第三人头上；"
    "② 通读当事人原话确认极性，本人明确反对/批评的绝不能写成他认可；"
    "③ 频道内没有本人表态原话的，必须明写「没有本人表态原话」。"
    "真实事故：初稿曾写「Cats 称 Const 认可 SN116」，但 Cats 本人说的是「It's dumb on Const part.」（强烈反对），"
    "说 Const 认可的是 daanish/Pineapple/Xzistance 且都是 apparently 转述——这种张冠李戴必须纠正。\n"
    "\n【输出要求】只输出修正后的四个小节：🔥 必读重点 / 👥 重要人物观点 / 📎 其他细节 / 💡 一句话总结；"
    "第一行必须直接是正式板块标题，禁止「压缩后稿件/校对稿/修正稿」等阶段标签。"
    "篇幅以 1600 字为软上限、且不得比初稿更长（用户允许信息多时适当放宽；内容少就短）——纠错只能「改写或删除」，不许新增句子、不许补细节、不许加总结段；"
    "不要输出核对说明、不要写「已修改」之类的话；**不确定的内容宁可删除，也不要保留猜测**。"
)

# ----------------------------------------------------------------------------
# 输出结构兜底清洗：无论模型返回什么，都强制剔除不该出现在日报里的板块
# （历史上出现过模型自行补出「潜力观察」「重点子网动向」，或旧代码残留提示词导致
#  重复板块被写回，这里做最后一道硬性过滤）
# ----------------------------------------------------------------------------
_SECTION_WORDS = ("必读重点", "重点子网动向", "重要人物观点", "潜力观察",
                  "可布局", "其他细节", "一句话总结", "本周核心趋势", "风险汇总",
                  # 水聊侧记的小节
                  "今日氛围", "谁在聊什么", "全场最佳梗", "跑题现场", "其他碎屑", "一句话吐槽",
                  # TG 群消息日报的小节（v1.30.8：补进来，否则群日报标题粘连拆不开）
                  "群内热点", "子网动态", "分群讨论", "推文核实", "关键人物观点")
# 日报 / 周报里禁止出现的板块
_FORBIDDEN_SECTIONS = ("重点子网动向", "潜力观察", "可布局")


def _is_meta_review(text):
    """识别模型把校对任务当成「写核对说明」输出的元说明（v1.30.23）。

    事故：kimi-k3.1-pro 校对轮输出「【改前原样校对｜只报差异、不改正文】…发现 2 处信息错误…
    用户原稿…AI 输出…问题：…校对结论：必须修正的是…」——里面恰好出现「必读重点/重要人物观点」
    等板块名，混过了正文闸门被推送。这类文本不是日报正文，必须在此挡住。
    """
    if not text:
        return False
    head = text.strip()[:200]
    # 开头就是元说明标题
    if re.search(r"(?i)(改前原样校对|只报差异|校对说明|核对报告|差异报告|校对结论)", head):
        return True
    # 含「用户原稿 / AI 输出 / 问题：」这类对照结构（日报正文绝不会有）
    hits = sum(1 for pat in ("用户原稿", "AI 输出", "ai输出", "校对结论", "本轮最硬的错误")
               if pat in text)
    if hits >= 2:
        return True
    return False


def polish_digest(cfg, text_block, draft, verify_prompt=None, sanitize_fn=None):
    """第二遍校对（可关：config.llm_verify_pass=false）：
    让模型带着原文再读一遍初稿，专门纠「数字记错人」「人物-子网归属靠碎片推出来」
    「原文没有的定性」「残留英文」四类错。校对失败一律保留初稿，不影响推送。
    verify_prompt 默认用日报版；周报/水聊传自己的版本（板块结构与字数配额不同）。
    sanitize_fn：清洗函数，默认日报版；水聊传 sanitize_chat（不做英文替换，梗要留原话）。"""
    if not draft or not cfg.get("llm_verify_pass", True):
        return draft
    clean = sanitize_fn or sanitize_digest
    try:
        vp = verify_prompt or VERIFY_PROMPT
        payload = text_block + "\n\n【日报初稿】\n" + draft
        fixed = clean(call_llm(cfg, payload, system_prompt=vp) or "")
        # v1.30.23：校对轮偶发输出「只报差异、不改正文」的核对说明——不是日报正文，
        # 且内含板块名会混过正文闸门。直接判失败、回退初稿，绝不推送元说明。
        if _is_meta_review(fixed):
            log("校对轮输出的是核对说明而非完整日报（元说明闸门），保留初稿")
            return draft
        n = len(re.sub(r"\s", "", fixed))
        base = len(re.sub(r"\s", "", draft))
        # v1.30.59：初稿自身畸形超长（>软上限2倍）时 base 不可信——12-10 rao/dtt
        # 事故初稿是 15918 字英文草稿，用它*0.45 当门槛会把 3165 字的正常校对稿
        # 误判为「缩水」而丢弃，让错误初稿逃过纠错。此时改用绝对下限 200。
        sane_base = base <= digest_limit(cfg) * 2
        # 下限只防「校对把稿子删成残篇」，与「不设字数下限」不冲突：
        # 用户要的是不注水，不是允许整篇丢内容。所以门槛设在初稿的 45%，
        # 低于这个比例多半是模型砍掉了整节内容，属于失败而非精简。
        min_n = max(200, int(base * 0.45)) if sane_base else 200
        if n < min_n:
            # kimi-k3.1-pro 实测有过校对轮只回十几个字（如「无需修改」），
            # 直接保留初稿等于放弃纠错。先用更明确的指令重试一次，仍失败才回退。
            log("校对稿大幅缩水（%d 字，初稿 %d 字），用严格指令重试一次…" % (n, base))
            retry_vp = (vp + "\n\n【上一轮输出过短，已判为失败】这次必须直接输出修正后的完整日报正文"
                        "（四个小节、标题+要点），不要写「无需修改」「已核对」等说明，"
                        "不要只输出标题或结论。")
            try:
                fixed2 = clean(call_llm(cfg, payload, system_prompt=retry_vp) or "")
                n2 = len(re.sub(r"\s", "", fixed2))
                if n2 >= min_n:
                    fixed, n = fixed2, n2
                    log("校对重试成功（%d 字）" % n2)
                else:
                    log("校对重试仍只有 %d 字，保留初稿" % n2)
                    return draft
            except Exception as e2:
                log("校对重试失败（保留初稿）：%s" % e2)
                return draft
        if sane_base and base and n > base * 1.08:
            log("校对稿变成 %d 字（初稿 %d 字），超过 8%% 视为扩写跑偏，保留初稿" % (n, base))
            return draft
        # v1.30.59：校对稿自己也要过正文闸门。畸形超长初稿若被「缩水保护」让位给
        # 一份英文思考草稿校对稿，绝不能收——必须两边都是健康中文日报。
        if not _looks_like_daily_body(fixed):
            log("校对稿未过正文闸门（中文占比/思考草稿），保留初稿")
            return draft
        log("校对完成：数字/人物-子网归属/定性/英文/歧义 已按原文复核（%d 字）" % n)
        return fixed
    except Exception as e:
        log("校对失败（保留初稿继续推送）：%s" % e)
        return draft


# ----------------------------------------------------------------------------
# 立场归属专项核查闸门（v1.30.57）
# 事故背景：12-09 日报把「daanish/Pineapple/Xzistance 转述 Const 批准（apparently）」
# 写成「Cats 称 Const 认可」——既张冠李戴（把强烈反对者 Cats 写成认可者），
# 又把第三方「据说」转述写成当事人本人表态。常规校对轮 VERIFY_PROMPT 是「多目标混合」，
# 注意力被数字/定性/语言等目标摊薄而漏过这类错误。
# 这里用一次独立、100% 聚焦「谁对谁的立场 + 转述 vs 本人表态 + 极性」的核查：
# 全对就返回短标记「核查通过」；有错就返回修订后的完整日报。
# 任何异常（元说明/残篇/缩水/扩写/报错）一律保留原稿，绝不影响推送。
# ----------------------------------------------------------------------------
STANCE_VERIFY_PROMPT = (
    "你是日报「立场归属」专项核查员，只做一件事：逐条核对日报正文里每个人物的立场判断，"
    "看有没有把话安错人、把转述写成本人表态、把反对写成认可。别的事一律不管。\n"
    "\n【原始聊天记录 + 待核查日报正文】见用户消息。\n"
    "\n【逐条核对三件事】\n"
    "1. **说话人对不对**：日报写「某人 认可/支持/批准/点赞/反对/批评 X」，回原文找到那句话，"
    "确认说话人就是这个人。禁止把 A 的话安到 B 头上。\n"
    "2. **本人表态还是第三方转述**：原文出现 apparently / 据说 / 显然 / 某人称 / I heard 等转述，"
    "日报必须写成「**转述者**转述称 X（未经本人证实）」，不能写成当事人本人已表态。"
    "特别注意：有人说「某人批准了」不等于当事人本人说过或明确表态。\n"
    "3. **极性对不对**：通读当事人当天全部原话，确认他到底是认可还是反对。"
    "强烈反对/批评的人绝不能被写成认可/支持；反问、玩笑、否定句不得反转。\n"
    "\n【真实事故反例（这类错误必须抓出来改正）】\n"
    "错误写法：「Cats 称 Const 认可 SN116」。\n"
    "原文事实：Cats 本人说的是「It's dumb on Const part.」「Const gotta be reasonable about this nonsense.」"
    "（强烈反对）；说 Const 认可的是 daanish/Pineapple/Xzistance，且都是 apparently（据说）转述；"
    "当天频道里没有 Const 本人的表态原话。正确写法应点名转述者并标注「未经本人证实」，"
    "并如实写出 Cats 本人强烈反对。\n"
    "\n【输出规则（严格遵守）】\n"
    "- 若逐条核对后**没有任何**主体/转述/极性错误：只输出「核查通过」四个字，不要输出别的。\n"
    "- 若发现问题：输出**修正后的完整日报正文**（四个小节 + 全部要点照原样保留，只改错的那几句，"
    "不新增事实、不删子网编号、不改结构），第一行直接是正式板块标题。\n"
    "- 禁止输出「问题：/校对说明/发现 N 处错误/已修改」等任何元说明。\n"
)

_STANCE_PASS_WORDS = ("核查通过", "无错误", "无需修改", "没有错误", "无误", "pass")


def stance_attribution_verify(cfg, text_block, draft, tag=""):
    """立场归属专项核查：仅纠「主体安错人 / 转述写成本人表态 / 极性反转」三类错误。
    返回 (digest, changed)；任何失败都 (原稿, False)，不影响推送。
    config.stance_verify_pass=false 可关闭（默认开）。"""
    if not draft or not cfg.get("stance_verify_pass", True):
        return draft, False
    try:
        payload = text_block + "\n\n【待核查日报正文】\n" + draft
        out = (call_llm(cfg, payload, system_prompt=STANCE_VERIFY_PROMPT, tries=2) or "").strip()
        flat = re.sub(r"\s", "", out)
        # 模型判定无需修改：只输出了短标记
        if flat and len(flat) <= 24 and any(w in flat.lower() for w in _STANCE_PASS_WORDS):
            log("%s立场归属专项核查：逐条核对无误" % tag)
            return draft, False
        if _is_meta_review(out) or not _looks_like_daily_body(out):
            log("%s立场归属专项核查输出异常（元说明/残篇），保留原稿" % tag)
            return draft, False
        fixed = sanitize_digest(out)
        base = len(re.sub(r"\s", "", draft))
        n = len(re.sub(r"\s", "", fixed))
        # v1.30.59：初稿畸形超长时 base 不可信（同 polish_digest），相对门槛会
        # 把健康核查稿误判缩水/超限而丢弃，故改用绝对门槛。
        sane_base = base <= digest_limit(cfg) * 2
        min_n = max(200, int(base * 0.6)) if sane_base else 200
        if n < min_n:
            log("%s立场归属专项核查稿缩水（%d 字 / 初稿 %d 字），保留原稿" % (tag, n, base))
            return draft, False
        # 立场纠错的修正稿天然更长（「某人认可」要改写成「多人转述、未经本人证实、本人其实反对」），
        # 故扩写上限单独放宽到 1.8 倍；同时用绝对字数上限（日报软上限的 1.5 倍）防止模型跑飞。
        cap = (min(base * 1.8, digest_limit(cfg) * 1.5)
               if sane_base and base else digest_limit(cfg) * 2.5)
        if n > cap:
            log("%s立场归属专项核查稿异常扩写（%d 字 / 初稿 %d 字 / 上限 %d），保留原稿"
                % (tag, n, base, cap))
            return draft, False
        log("%s立场归属专项核查：已按原文修正主体/转述/极性（%d→%d 字）" % (tag, base, n))
        return fixed, True
    except Exception as e:
        log("%s立场归属专项核查失败（保留原稿继续推送）：%s" % (tag, e))
        return draft, False


COMPRESS_PROMPT = (
    "你是日报/周报的定稿编辑，本轮任务只有一件事：**删减字数**，绝对不许新增内容。\n"
    "\n【删什么（按优先级，从高到低）】\n"
    "1. 重复信息：同一事件在不同小节重复出现的，只留信息最全的一处；\n"
    "2. 空话与连接词：铺垫句、评价性套话、「值得注意的是」这类填充语；\n"
    "3. 次要细节：不带数字、不带 SN 编号、不影响判断的转述与调侃；\n"
    "4. 弱信号：**但注意——带 SN 编号/子网名的子网线索不是弱信号，一律不许按本条删除**。\n"
    "\n【必须保留】\n"
    "- **所有子网编号/子网名，哪怕当天只有一人提了一句：必须写清「谁对哪个子网什么观点」，"
    "一个子网一条，一个都不许删**（用户硬规则，违反即不合格）；\n"
    "- 所有 SN 编号、金额/比例数字、人名与说话人归属；\n"
    "- **重要人物（输入打 ★核心 标记，如 baobab/kakashi/orange 等）的每条与子网严格相关的"
    "实质表态/质疑：只许压缩措辞，不许整条砍掉、不许弱化语气、不许把回应者的观点安到被回应者头上**；"
    "**其水聊/玩笑/寒暄本就不该在日报里，顺手删掉即可（归水聊侧记）**；\n"
    "- **多轮对话/质疑-回应链：必须作为一条完整对话链保留（谁主张→谁质疑→谁回应→谁补充），"
    "禁止只留其中一轮、禁止把对话拆成互不相干的孤立句**；\n"
    "- **推文链接四要素（转发人→发布人→内容观点→热度→评论观点）：只许压缩措辞，"
    "四个要素一个都不许整项删除，热度数字照抄不许改**；\n"
    "- 原有的全部小节标题，顺序不变，一个小节都不许删；\n"
    "- 事实性结论和风险提示，宁可压缩表述，不许整条砍掉。\n"
    "\n【输出要求】只输出压缩后的完整稿件正文：第一行必须直接是正式板块标题，"
    "不写说明、不写「已压缩」、不写「压缩后稿件/压缩稿/校对稿/修正稿」等阶段标签，"
    "不加新句子、不改写事实、不调整章节顺序。每条能一句话说完就一句话，一条只说一件事；"
    "**不许在正文里留下任何字数标注**（如「（45-60字）」），那是提示词痕迹，必须删。"
)


def digest_limit(cfg):
    """日报字数软上限（v1.30.54）：默认 1600，可用 config.digest_max_chars 覆盖。

    用户明确「1200 字不是严格限制，内容较多可适当放宽，不要精简太多漏掉关键信息」。
    这是软上限：模型/机械裁剪只在明显超限时收口，且带 SN 编号的独苗条目永不删。

    v1.30.94：上限改为**按当天信息量动态放宽**（用户原话「群聊大篇幅聊的问题一定是
    重点问题」）。固定 1600 字在放出全部生态讨论后完全不够用——12-30 放宽过滤后
    初稿 4708 字，机械裁剪必须砍掉 2/3，砍的正是主线细节（损失口径、责任归属、分歧）。
    信息量上来了，容量必须跟着上来，否则「放宽过滤」等于白改。

    只放宽有上限：基线 1600 / 封顶 2600。超过封顶还是得砍，保证手机端可读。
    信息少的日子仍按 1600，不会因为放宽而注水（内容少就该短）。
    """
    try:
        base = max(1200, int((cfg or {}).get("digest_max_chars", 1600) or 1600))
    except (TypeError, ValueError):
        base = 1600
    # 显式配置了 digest_hard_max_chars 就以它为准（feishu/TG 分片上限考虑）
    try:
        hard = int((cfg or {}).get("digest_hard_max_chars", 2600) or 2600)
    except (TypeError, ValueError):
        hard = 2600
    if hard <= base:
        return base
    n_items = int((cfg or {}).get("_day_item_count", 0) or 0)
    if n_items < 300:
        return base
    # 300 条 → 基线；1400 条以上 → 封顶。线性插值，四舍五入到 50 字。
    ratio = min(1.0, (n_items - 300) / 1100.0)
    grow = (hard - base) * ratio
    return int(round((base + grow) / 50.0) * 50)


def compress_digest(cfg, digest, lo, hi, system_prompt=None, sanitize_fn=None, cut_hint=None,
                    rounds=2, pretrim=None):
    """字数上限闸门：**只限上限、不设下限**（用户明确要求）。

    超过 hi 就再来一轮纯删减（只删不增）。lo 参数保留仅为兼容旧调用，
    **不再用于「压到 lo-hi 之间」**，也不再因为「压得太短」而回退原稿——
    内容少就该短，短而全是干货比长而稀好。
    模型对上限经常不听话（Kimi K3 写周报能给到 2800 字），所以必须有代码层兜底；
    单轮只能删掉 2% 的情况也见过，因此默认允许两轮（投研内容多时用 3 轮）。
    两轮模型压缩后仍超限的，交给 trim_to_limit() 机械裁剪兜底——不依赖模型自觉。"""
    if not digest:
        return digest
    clean = sanitize_fn or sanitize_digest
    cut = cut_hint or ("先砍最次要的整条要点（优先 📎 其他细节 → ⚠️ 风险汇总 → 👥 人物观点），"
                       "再把保留的每条压到最短能说清的长度；🔥 必读重点、全部小节标题、"
                       "所有 SN 编号/数字/人名必须保留。")
    cur = digest
    # v1.30.50：超长稿先机械粗裁到「略高于上限」的缓冲带，再进 LLM 精修。
    # 原因：实测 4021 字稿让模型压三轮，前两轮每轮只删 700/73 字却各花 40 秒；
    # 机械裁剪按「次要板块→条数→句子」走、不耗模型、保 SN 编号与小节标题，
    # 先把明显超出的量砍掉，能让 LLM 只剩 1 轮精修、甚至直接收尾。
    # pretrim 是可选回调 pretrim(digest, hi) -> str；仅投研链路传入（日报结构不同、
    # 裁剪节名不匹配，不传以保持原行为）。
    if pretrim and _nchars(cur) > hi:
        try:
            _n_before = _nchars(cur)
            cur = pretrim(cur, hi)
            log("压缩前机械粗裁：%d → %d 字（目标上限 %d）" % (_n_before, _nchars(cur), hi))
        except Exception as e:
            log("压缩前机械粗裁跳过（%s）" % e)
    for _attempt in range(max(1, int(rounds))):
        n = _nchars(cur)
        if n <= hi:
            return cur
        if n <= int(hi * 1.06):
            # 只超一点点，不必再花一次 LLM 调用，直接机械裁剪收到线内
            log("篇幅略超（%d 字 > %d），机械裁剪收尾" % (n, hi))
            return trim_to_limit(cur, hi, log_fn=log)
        try:
            fixed = call_llm(
                cfg,
                "【待压缩稿件，当前 %d 字】\n%s\n\n【硬性目标】压到 %d 字以内，至少删掉 %d 字。"
                "**只有上限、没有下限**：删到多短都可以，只要事实与来源标记还在，"
                "宁短不长。不要为凑字数保留任何废话。只删不增：%s"
                % (n, cur, hi, max(n - hi, int(n * 0.15)), cut),
                system_prompt=system_prompt or COMPRESS_PROMPT,
            )
            # 即使调用方传了自定义 sanitize_fn，阶段标签也必须无条件清掉：
            # 这类标签不是日报正文，正文闸门不能拿它当有效板块计数。
            fixed = strip_report_meta(clean(fixed or ""))
            n2 = len(re.sub(r"\s", "", fixed))
            if n2 >= n:
                log("压缩稿未变短（%d → %d 字），改用机械裁剪兜底" % (n, n2))
                break
            # v1.30.50 低收益熔断：单轮只删掉 <5% 且 <100 字，说明模型在挤牙膏，
            # 再来一轮也是空耗（SN92 实测第 2 轮 3312→3239 仅删 73 字却花 40 秒）。
            # 直接停手交给末尾的 trim_to_limit 机械收尾，不浪费 LLM 调用。
            _gain = n - n2
            if _gain < max(100, int(n * 0.05)):
                log("压缩收益过低（%d → %d 字，仅删 %d 字），停止模型压缩、机械裁剪收尾"
                    % (n, n2, _gain))
                break
            log("篇幅超限（%d 字 > %d），已压缩到 %d 字" % (n, int(hi * 1.06), n2))
            cur = fixed
        except Exception as e:
            log("压缩失败（保留原稿）：%s" % e)
            break
    # 模型让步了但没到线，机械裁剪收尾（保证「不超上限」是确定结果而不是期望）
    if _nchars(cur) > hi:
        cur = trim_to_limit(cur, hi, log_fn=log)
    return cur


def _nchars(s):
    """计字数：去掉所有空白后的字符数（与日志口径一致）。"""
    return len(re.sub(r"\s", "", s or ""))


# 机械裁剪时「先砍谁」：越靠前越先被砍（越次要）
_TRIM_ORDER = ("其他细节", "其他碎屑", "风险汇总", "跑题现场", "其他碎屑",
               "重要人物观点", "谁在聊什么", "今日氛围")
# 永不砍：「一句话总结」是全文结论；「必读重点」是主干
_TRIM_KEEP = ("一句话总结", "一句话吐槽", "必读重点", "本周核心趋势")

# ---------------------------------------------------------------------------
# v1.30.90 按重要性排序再裁剪
# 事故背景：12-30 日报 4040 字，机械裁剪删光「其他细节」→ 再删「重要人物观点」
# → 又删掉「必读重点」到最后只剩「一句话总结」，正文闸门判定残篇，只好回退到
# 4040 字的完整稿——字数上限等于没生效。
# 根因不是「该不该删」，而是**删的顺序按位置**（同板块内从末尾往前砍）：
#   ① 末尾那条未必最次要——SN44 那条最硬的基本面变化恰好排在首位才侥幸保住；
#   ② 板块被整节删空后才轮到下一个板块，等于拿「整节存在与否」当代价去换几十个字；
#   ③ 各板块之间没有统一的重要性尺度，没法回答「这条和那条哪个更该先走」。
# 现在改为：先给每条要点打重要性分，全文统一排序，从分最低的开始删，
# 并且**每个板块至少保 1 条骨架**（四个板块名必须都在，正文闸门才过），
# 删到刚好不超限就停。这样短的是「废话」，不是「板块」。
# ---------------------------------------------------------------------------

# 板块基准分：这个板块的一句话，天生比另一个板块的一句话更重要
#
# v1.30.94：主干板块与兜底板块的分差从 25 分拉到 65 分。
# 事故（12-30 日报「总结敷衍」）：旧值「重要人物观点」45 /「其他细节」20，只差 25 分，
# 而「带子网编号」一项就加 22 分——于是「fivebytes 将 SN35 列入其…表」这种零信息
# 复读条拿 48 分，反超「iuac：看过 20 次，看不出用途」这种真观点（45 分）。
# 裁剪按分排序，结果人物观点 7 条被连删到 1 条，其他细节却留下 19 条（其中 7 条同构复读）。
# 板块内一句话的价值量级差异，必须大于「有没有提到编号」这种表面特征。
_SECTION_WEIGHT = {
    "必读重点": 95, "本周核心趋势": 95, "群内热点": 90,
    "重要人物观点": 85, "关键人物观点": 85, "子网动态": 80,
    "分群讨论": 45, "推文核实": 45, "谁在聊什么": 40,
    "其他细节": 30, "风险汇总": 30, "其他碎屑": 10, "跑题现场": 10, "今日氛围": 10,
    "一句话总结": 999, "一句话吐槽": 999,          # 结论：永不参与删减
}

# 内容加分项：(正则, 加分, 说明)。这才是「重要性」的实质——
# 同样在「必读重点」里，带数字/带子网号/带人名原话的就是比空泛论述更该留。
#
# v1.30.94：SN 编号加分 22 → 8。编号只是「指向哪」，不等于「说了什么」；
# 22 分足以让一句空话反超任何板块基准分差，这是上一版最致命的权重错配。
_IMPORTANCE_BONUS = (
    (r"(?i)\bSN\s?\d{1,3}\b", 8, "带子网编号"),
    (r"\d+(?:\.\d+)?\s*(?:%|％|倍)", 14, "带百分比"),
    (r"(?:\$\s?\d|\d+(?:\.\d+)?\s*(?:万|亿|k|K|m|M|美元|U\b))", 12, "带金额/量级"),
    (r"\d{4}-\d{2}-\d{2}|\d{1,2}\s*月\s*\d{1,2}\s*[日号]|Q[1-4]|本周|今日|昨日|今天|昨天", 8, "带时间锚点"),
    (r"(?:上线|发布|推出|批准|通过|回购|销毁|解锁|解锁|宕机|下线|注销|合并|迁移|融资|裁员|攻击|漏洞|提案|投票)", 12, "带事件动词"),
    (r"(?:原话|称|表示|认为|反对|支持|警告|点名|转述|证实|否认)", 6, "带明确表态"),
    (r"\"|「|」|“|”", 6, "带原话引用"),
    # v1.30.94：带具体数量（4 位以上/带千分位）额外加权——
    # 「229,157 TAO 被抽干」这类损失数字是全篇最硬的信息，必须压过场面话。
    # 排除 19xx/20xx 年份：那不是「数量」，当年份参与加分属于权重噪声。
    (r"(?<!\d)(?!(?:19|20)\d{2}(?!\d))\d{1,3}(?:,\d{3})+|(?<!\d)(?!(?:19|20)\d{2}(?!\d))\d{4,}(?!\d)",
     10, "带具体数量"),
    (r"https?://", -12, "纯链接占位（信息在链接里，正文没展开）"),
)
_IMPORTANCE_HEDGE = (
    (r"(?:据说|听说|好像|大概|可能|也许|似乎|未经|待确认|不确定|猜测|传闻)", -10, "不确定表述"),
    (r"(?:哈哈|笑死|lol|meme|梗|brrr|水一下)", -14, "纯情绪/玩笑"),
    # v1.30.94：零信息复读句式——只声明「某人在某份清单/表格里提到过它」，
    # 既没观点也没事实，读者读完等于没读。这正是 12-30 那 7 条占掉 300 字的元凶。
    # 距离上限给到 30 字：实测原句是「列入其「2026 BITTENSOR owner-side dumps」链上数据表」，
    # 「列入」与「数据表」之间隔了 40 余字的清单名，收太紧会漏判（第一版就漏了）。
    (r"(?:列入|计入|写进|列在|包含在|收录).{0,30}?(?:数据表|表格|清单|名单|榜单|排行|列表)",
     -30, "复读清单条目（只说提到了，没说观点）"),
    # 「原文未说明/未展开/不展开」这类空转元说明，等于什么都没说
    (r"(?:未展开|未做说明|原文未说明|不展开|没有展开|未详述|无从判断)", -25, "空转元说明"),
)

# 每个板块起码留 1 条：正文闸门要求四个板块名都在，删空整节等于换回超长完整稿
_MIN_KEEP_PER_SECTION = 1
# 「其他细节 / 其他碎屑 / 跑题现场 / 今日氛围」这类兜底板块允许被整节删掉，
# 但只有「全部板块都已经只剩 1 条、还是超限」时才允许（见 trim_to_limit 第 4 步）。
_FILLER_SECTIONS = ("其他细节", "其他碎屑", "跑题现场", "今日氛围", "风险汇总")

# v1.30.94：主干板块——承载「谁对哪个子网什么观点」的主体内容，**只收缩、不整条删**。
# 用户原话：「日报总结得这么敷衍」。敷衍的成因不是模型偷懒，是裁剪把主干条目当废话删了：
# 12-30 实测「重要人物观点」被连删 8 条只剩 mcjkula 一句，而当天有 131 条消息在讨论
# 同一场漏洞事件。这些条目删掉就永久丢失，而收缩能保留核心事实，所以让它们靠收缩让字数。
_CORE_SECTIONS = ("必读重点", "本周核心趋势", "重要人物观点", "关键人物观点",
                  "群内热点", "子网动态")


def _item_importance(line, section):
    """给一条要点打重要性分。分越低越该先删。"""
    s = (line or "").strip()
    if not s:
        return 0
    score = 0
    for name, w in _SECTION_WEIGHT.items():
        if name in (section or ""):
            score = w
            break
    else:
        score = 30                                # 不认识的板块按中等偏下
    body = s.lstrip("-•* 　")
    for pat, bonus, _why in _IMPORTANCE_BONUS:
        if re.search(pat, body):
            score += bonus
    for pat, penalty, _why in _IMPORTANCE_HEDGE:
        if re.search(pat, body):
            score += penalty
    # 太短的条目多半是「同上」「确实」这类附和，信息量本来就低
    n = _nchars(body)
    if n < 18:
        score -= 12
    elif n > 160:
        score += 4                                # 长条目通常承载完整事件
    return score


def _sn_tier(line):
    """按「能不能删」给一条要点分层：1=无编号可删，3=有编号不可删。

    用户硬规则：带 SN 编号的条目是「谁对哪个子网什么观点」，宁可超字数也不能删。

    曾经有过 tier 2「重复副本可删」，两次都被真实数据打回，已彻底移除：
      · 第一版按「该编号在全文出现 >1 次」判定 → 12-29 稿里 SN12/SN86/SN95/SN117
        全被删。它们「出现多次」是因为**别的条目顺带提到了这个编号**
        （"…后卖出买 SN12 Horde"、"提到 SN24、SN117 均有潜力"），本身是独立信息。
      · 第二版按「内容归一化后互相包含」判定 → 短句之间天然互相包含
        （"📌 **SN5**：fivebytes 表示…" 与另一条重叠），仍然误删。
    结论：机器判「两条编号条目是重复」不可靠，宁可超字数也不删，
    真正的重复交给 finalize_daily_digest 里那道「规范化完全相同才删」的精确去重。
    """
    return 1 if not _SN_IN_TEXT.search(line or "") else 3


def _is_bullet(line):
    """是不是一条要点行。

    两个坑（v1.30.90 都踩过）：
      ① 板块标题 `**🔥 必读重点**` 也以 `*` 开头，必须用 `_section_title` 排除，
         否则标题会被当可删条目，删到一半把「必读重点/人物观点」标题一起删了；
      ② `---` / `***` / `===` 分隔线也以 `-` 或 `*` 开头，但它不是要点——
         删了会把「--- 之后是状态行」的结构切断，状态行（模型/令牌）就并进正文了。
    """
    s = (line or "").strip()
    if not s.startswith(("-", "•", "*")):
        return False
    if re.fullmatch(r"[-*=_—–\s]+", s):          # 纯分隔线/纯符号
        return False
    return _section_title(s) is None


def _pick_trim_candidates(blocks, tier):
    """挑出当前可删的要点，按「重要性从低到高」排序（分一样的，靠后的先删）。

    返回 [(score, block, line, idx)]；只有带标题的 block 才入选，标题行与
    `---` 之后的状态行永不入选。
    """
    out = []
    for b in blocks:
        if not b["title"]:
            continue
        for i, ln in enumerate(b["lines"]):
            if not _is_bullet(ln):
                continue
            if _sn_tier(ln) != tier:
                continue
            out.append((_item_importance(ln, b["title"]), b, ln, i))
    out.sort(key=lambda x: (x[0], -x[3]))
    return out


def _count_bullets(block):
    return sum(1 for ln in block["lines"] if _is_bullet(ln))


# ---------------------------------------------------------------------------
# v1.30.91 残句拦截
# 事故背景：12-29 成品里出现两条读不通的条目——
#   `- 📌 **SN50**：kakashitao 问「为什么不买 Synth？`   ← 引号没闭合
#   `- 📌 **SN88**：coinb_deficiency 表示。`              ← 只剩「谁+动词」，宾语全砍没了
# 都不是模型写残的，是 trim_to_limit 收缩时砍在了引号/宾语中间：
#   日志「编号条目收缩（54 分，108→34 字）」与「逗号级收缩（48 分，40→23 字）」一一对应。
# 处理原则：**宁可不收缩，也不产出残句**。收缩候选一旦判为残句就直接跳过、换下一条，
# 让别的条目去承担那几十个字的削减（宁超字数，不写半句话）。
# ---------------------------------------------------------------------------

# 句末只剩这些动词 = 宾语被砍光了（"coinb_deficiency 表示。" "…称。"）
_DANGLING_VERB = re.compile(
    # v1.30.94：句尾出现这些动词、且**前面紧邻否定/程度词**时不算残句——
    # 「一周多未回复」「无人回应」「没有说」都是完整意思，旧版会误判成残句。
    # 12-31 实测：「xzistance 称基金会已关闭其验证人，一周多未回复」被误杀。
    r"(?<![未没不无难])"
    r"(?:表示|称|认为|说明|指出|强调|补充|透露|回应|询问|追问|问|说|讲|"
    r"反驳|质疑|警告|提醒|解释|承认|否认|提到|写道|发文|转述|回复|吐槽)"
    r"\s*[。！？]?\s*$")
# 成对符号：左右数量不等 = 砍在了中间
_QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"),
                ("（", "）"), ("(", ")"), ("《", "》"), ("【", "】"))


def _is_broken_item(line):
    """这条要点是不是「被砍断的残句」。true = 不该进成品。

    判据只有两条，都来自实盘事故：
      ① 引号/括号没闭合：`问「为什么不买 Synth？`；
      ② 句末只剩动词、没有宾语：`coinb_deficiency 表示。`。
    刻意不做的判断：不查主语是否完整、不查句子长短——那些只能靠模型，
    机器一猜就误伤（v1.30.90 的「重复副本判定」就是这么被真实数据打回两次的）。
    """
    s = (line or "").strip()
    body = s.lstrip("-•* 　").strip()
    if not body:
        return True
    for lq, rq in _QUOTE_PAIRS:
        if body.count(lq) != body.count(rq):
            return True
    # 去掉开头的「📌 **SN50**：」与句末标点，再看尾部是不是光秃秃一个动词
    core = re.sub(r"^[^：:]{0,24}[：:]\s*", "", body)
    core = re.sub(r"[。！？…\s]+$", "", core)
    if not core:
        return True
    if _DANGLING_VERB.search(core):
        return True
    # v1.30.94：③ 句末是裸数字/量词的残尾——「magiekarp 转发的BSCNews写195。」
    # 「损失约 15.9 万。」这类。原因：逗号级收缩按标点从后往前删，会把
    # 「…写 195 万美元」砍成「…写 195」，读者只看到一堆没有量纲的数字，
    # 比不写还糟（而且看起来像精确数据，更危险）。
    # 判据收紧到只看句末 12 字内：数字后面没有任何单位/名词，就认为是残尾。
    _tail = core[-12:]
    if re.search(r"(?:写|为|有|约|达|至|是|报|记|损失|跌|涨|流出|抽干|被盗)"
                 r"[^。，、；]{0,3}?\d{1,3}(?:\.\d+)?\s*(?:万|亿|k|K|m|M)?$", _tail):
        return True
    return False


def trim_to_limit(digest, hi, log_fn=None):
    """代码层硬兜底：模型不肯删时，**按重要性排序**逐条裁剪到上限以内。

    存在原因：实测 compress_digest 让模型删两轮，它能把 1745 压到 1396 就停手
    （第二轮直接原样返回），但上限是 digest_limit()（默认 1600）。用户要的是
    「不超上限」，不是「尽量压」，所以最后必须有一条不依赖模型的路径兜住。

    v1.30.90 改成「按重要性排序再裁剪」（用户明确要求）。旧实现按**位置**删
    （板块顺序 + 同板块内从末尾往前砍），有两个硬伤：
      ① 末尾那条未必最次要——12-30 日报里 SN44 那条最硬的基本面变化恰好排在首位
         才侥幸保住，顺序一变就会被当垃圾删掉；
      ② 一个板块被整节删空后才轮到下一个板块，等于拿「整节是否存在」当代价去换
         几十个字；最后只剩「一句话总结」，正文闸门判残篇，回退 4040 字完整稿，
         字数上限等于没生效。

    现在的裁剪顺序：
      1) 给每条要点打分（`_item_importance`：板块基准分 + 带子网号/百分比/金额/
         时间锚点/事件动词/明确表态/原话引用 加分，不确定表述与纯玩笑减分）；
      2) 全文统一排序，从分最低的删起，**每个板块至少保 1 条骨架**——
         短的是废话，不是板块；
      3) 仍超限，按同样的分数顺序把长条截到只剩第一句（编号条目留到最后一档）；
      4) 最后才允许删掉兜底板块（其他细节/风险汇总…）整节，且删完必须仍有 ≥3 个板块，
         保证正文闸门不会判残篇。
    小节标题、`---` 之后的状态行一律不动；独苗 SN 编号条目不删（宁可超限）。
    """
    log_fn = log_fn or (lambda m: None)
    hi = int(hi)
    if not digest or _nchars(digest) <= hi:
        return digest

    lines = digest.split("\n")
    # 拆成 [{title, lines}] 结构，便于整节操作
    blocks, cur_sec = [], None
    for ln in lines:
        t = _section_title(ln)
        if t:
            cur_sec = {"title": t, "lines": [ln]}
            blocks.append(cur_sec)
        elif cur_sec is None:
            blocks.append({"title": None, "lines": [ln]})
        else:
            cur_sec["lines"].append(ln)

    def rebuild():
        return "\n".join(ln for b in blocks for ln in b["lines"])

    def titled_blocks():
        return [b for b in blocks if b["title"]]

    def gate_ok():
        """删完能否过正文闸门：至少 3 个板块（`_looks_like_daily_body` 要求 ≥2 个板块名，
        再加保险）。整节删除前必须先过这道判断，否则删完只能回退超长完整稿。"""
        return len(titled_blocks()) >= 3

    def _big_nums(t):
        """抽出句子里的「大额数字」与百分比，用于收缩时保护关键数据（v1.30.94）。

        为什么需要：第 3 步（句号级收缩）与第 4 步（逗号级收缩）都是「从后往前 pop」，
        旧版只检查「SN 编号还在不在」。12-30 的漏洞主线原本写着
        「…转走 22.9 万 TAO，损失 3900 万美元」，收缩到数字被砍掉，成稿只剩
        「…并转走 TAO」——全篇最硬的损失量级就这样静默消失。
        这个函数定义在公共作用域，两步共用（第一版只写在第三步内部，第四步会 NameError）。
        """
        out = set()
        for mm in re.finditer(r"(\d{1,3}(?:,\d{3})+|\d{4,})", t or ""):
            try:
                v = int(mm.group(1).replace(",", ""))
            except ValueError:
                continue
            if 10000 <= v < 10 ** 13 and not (7_000_000 <= v <= 12_000_000):
                out.add(v)
        for mm in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:%|％)", t or ""):
            out.add("pct:" + mm.group(1))
        return out

    try:
        # ---- 1) 按重要性逐条删 ----
        # 关键：先把「兜底板块（其他细节/碎屑/跑题/风险汇总）」的要点全部列入候选，
        # 它们**不享受「每节保 1 条」豁免**——因为整节删掉也不会让板块数掉到闸门线下
        # （兜底板块允许整节消失），所以让它们的低分条目先走，不必为了留个空壳
        # 而去删主干板块 50 多分的干货。
        # v1.30.90 第一版就在这踩过坑：8 分的废条被「每节保 1 条」护住，
        # 转而把「人物观点」53 分那条删了。
        #
        # v1.30.94：主干板块（field `_CORE_SECTIONS`）在这一步**完全不做整条删除**。
        # 事故（12-30 日报被批「敷衍」）：旧逻辑把四个板块放进同一个候选池按分删，
        # 「其他细节」基准 20 + SN 编号 22 就够压过「重要人物观点」基准 45 的普通条目，
        # 于是人物观点从 7 条被连删 8 次只剩 1 条，其他细节却留了 19 条（7 条同构复读）。
        # 主干板块的每一条都是「谁对什么表态」，删掉就永久丢失；而第 3、4 步的收缩
        # 能把同一条压到只剩核心事实。所以顺序必须是「先删非主干 → 再收缩主干」，
        # 绝不能让主干在「还没试过收缩」的时候就被整条删除。
        #
        # 注意：这里**不设 allow_core 兜底轮**。第一版写了 allow_core=True 的第二轮，
        # 它跑在第 3、4 步收缩之前，等于主干还是先被删（12-31 实测「重要人物观点」
        # 就是被这一轮删空的，收缩一步都没轮到）。真正的兜底在第 6 步。
        for tier in (1, 2):
            while _nchars(rebuild()) > hi:
                cand = []
                for b in blocks:
                    if not b["title"]:
                        continue
                    filler = any(k in b["title"] for k in _FILLER_SECTIONS)
                    if any(k in b["title"] for k in _CORE_SECTIONS):
                        continue                      # 主干板块：只收缩，不整条删
                    n_bullets = _count_bullets(b)
                    for i, ln in enumerate(b["lines"]):
                        if not _is_bullet(ln):
                            continue
                        if _sn_tier(ln) != tier:
                            continue
                        # 兜底板块：删到 0 条也行；其它板块至少留 1 条骨架
                        if not filler and n_bullets <= _MIN_KEEP_PER_SECTION:
                            continue
                        # v1.30.94：含大额数字（>=1万）或百分比的条目**不整条删**——
                        # 这类条目承载的是「损失多少钱、占多少比例」，是判断量级的唯一依据。
                        # 需要腾字数时由第 3/4 步收缩它（且收缩时也保数字），
                        # 但绝不允许整条消失。12-30 实测：主线那条被整条删掉，
                        # 成稿里 229,157 / 3900 万美元全部消失。
                        if _big_nums(ln):
                            continue
                        cand.append((_item_importance(ln, b["title"]), b, ln, i, filler))
                if not cand:
                    break
                cand.sort(key=lambda x: (x[0], -x[3]))
                score, b, ln, _i, filler = cand[0]
                dn = _nchars(ln)
                b["lines"].remove(ln)
                # 兜底板块被删空：整个板块连同标题一起去掉（不占字数、不留空壳）
                if filler and _count_bullets(b) == 0:
                    if gate_ok():
                        blocks.remove(b)
                        log_fn("机械裁剪：删空兜底板块「%s」，整节移除 → %d 字"
                               % (b["title"], _nchars(rebuild())))
                        continue
                log_fn("机械裁剪：删「%s」%d 分那条（%d 字）→ %d 字"
                       % (b["title"], score, dn, _nchars(rebuild())))
            if _nchars(rebuild()) > hi:
                log_fn("机械裁剪：非主干条目已删尽仍超限（%d 字 > %d），"
                       "转入主干板块收缩（不整条删）" % (_nchars(rebuild()), hi))
                break

        # ---- 2) 先摘掉只剩空壳的兜底板块（标题占字数、却不承载任何信息，代价最小）----
        # 与第 1 步里「删空即整节移除」同一原则，这里补一遍：低分条目删完可能刚好
        # 剩个空标题在占地方，先清掉再谈收缩正文。
        if _nchars(rebuild()) > hi:
            for b in list(titled_blocks()):
                if _nchars(rebuild()) <= hi:
                    break
                if not any(k in b["title"] for k in _FILLER_SECTIONS):
                    continue
                if _count_bullets(b) > 0 or len(titled_blocks()) - 1 < 3:
                    continue
                blocks.remove(b)
                log_fn("机械裁剪：清掉空壳兜底板块「%s」→ %d 字"
                       % (b["title"], _nchars(rebuild())))

        # ---- 3) 仍超限：按重要性从低到高，把长条逐句收缩 ----
        # 与第 1 步同样的尺度：谁分低先动谁。分三档推进是为了让「先砍废话、
        # 再砍干货」，而不是一次性把主干也截成一句。
        #   档 A：非主干节 · 无编号   → 档 B：主干节 · 无编号  → 档 C：带编号条目
        # 带编号条目放最后：编号与主语通常在第一句，截句虽不切断归属，但先保别人。
        # 门槛从 100 字降到 40 字：旧门槛让「每节只剩 1 条、每条 60 字」的稿子
        # 一步也压不动（12-30 实测卡在 323 字下不去）。
        for pass_name, allow_keep, allow_sn in (
                ("次要节", False, False), ("主干节", True, False), ("编号条目", True, True)):
            if _nchars(rebuild()) <= hi:
                break
            while _nchars(rebuild()) > hi:
                cand = []
                for b in blocks:
                    if not b["title"]:
                        continue
                    keep_sec = any(k in b["title"] for k in _TRIM_KEEP)
                    if keep_sec and not allow_keep:
                        continue
                    for i, ln in enumerate(b["lines"]):
                        if not _is_bullet(ln):
                            continue
                        if _nchars(ln) < 40:
                            continue
                        if _SN_IN_TEXT.search(ln) and not allow_sn:
                            continue
                        parts = [p for p in re.split(r"(?<=[。！？；])", ln) if p.strip()]
                        if len(parts) <= 1:
                            continue
                        cand.append((_item_importance(ln, b["title"]), b, i, ln, parts))
                if not cand:
                    break
                cand.sort(key=lambda x: (x[0], -x[2]))
                # 逐条尝试：会丢编号的候选直接跳过、试下一条。
                # 用「候选索引指针」而不是 `continue`——直接在 while 里 continue
                # 会让候选集合原样不变，同一批条目被反复命中，变成死循环。
                _done = False
                for score, b, i, ln, parts in cand:
                    # 一句一句地退，退到「不超限」就停；至少留第一句。
                    # 有编号的条目必须保证「收缩后编号还在」——编号可能只出现在后面的
                    # 句子/短语里（"…，更像 OpenRouter 的是 SN28 SayGM。"），截掉就丢了
                    # 归属，这类收缩放弃、换下一条。
                    _sn_before = set(_SN_IN_TEXT.findall(ln))
                    # v1.30.94：关键数字同样不能因为收缩而消失（见公共 _big_nums 定义）。
                    # 判据：句子里的**大额数字**（>=1万）与百分比在收缩后必须仍在，
                    # 否则放弃这条、换下一条收缩。
                    _num_before = _big_nums(ln)
                    while len(parts) > 1 and _nchars(rebuild()) > hi:
                        parts.pop()
                    _cand_line = "".join(parts).rstrip()
                    if _sn_before and not _sn_before <= set(_SN_IN_TEXT.findall(_cand_line)):
                        continue
                    # 大额数字被收缩砍掉 → 放弃这条，换下一条
                    if _num_before and not _num_before <= _big_nums(_cand_line):
                        continue
                    # v1.30.91：收缩结果成了残句（引号没闭合 / 只剩「谁+动词」）就跳过，
                    # 让别的条目承担这几十个字。实测「问「为什么不买 Synth？」被截到这里。
                    if _is_broken_item(_cand_line):
                        continue
                    b["lines"][i] = _cand_line
                    log_fn("机械裁剪：%s收缩（%d 分，%d→%d 字）→ %d 字"
                           % (pass_name, score, _nchars(ln), _nchars(_cand_line),
                              _nchars(rebuild())))
                    _done = True
                    break
                if not _done:
                    break                       # 所有候选都没法动 → 交给下一档

        # ---- 4) 句号切不动时，退到「逗号/分号」级收缩 ----
        # 日报条目大多是一整句（"**SN44**：团队称Q1上线，已签3家客户，单季收入40万美元，是当日最硬变化。"），
        # 只按句号切根本切不动（parts 只有 1 个），12-30 实测就卡在这一步。
        # 这一档保留前半（主语 + 首个关键事实），从句尾往前删短语；
        # 只在句号级已尽力后启用，且同样按重要性从低到高排。
        if _nchars(rebuild()) > hi:
            while _nchars(rebuild()) > hi:
                cand = []
                for b in blocks:
                    if not b["title"]:
                        continue
                    # 「一句话总结 / 一句话吐槽」是全文结论，整节不参与收缩：
                    # 它的价值全在那一句里，砍一半等于把结论说残。
                    if any(k in b["title"] for k in _TRIM_KEEP) and "必读重点" not in b["title"] \
                            and "本周核心趋势" not in b["title"]:
                        continue
                    for i, ln in enumerate(b["lines"]):
                        if not _is_bullet(ln):
                            continue
                        if _nchars(ln) < 30:
                            continue
                        parts = [p for p in re.split(r"(?<=[，,；;：:])", ln) if p.strip()]
                        if len(parts) <= 2:            # 至少要 3 段，才值得删逗号短语
                            continue
                        cand.append((_item_importance(ln, b["title"]), b, i, ln, parts))
                if not cand:
                    break
                cand.sort(key=lambda x: (x[0], -x[2]))
                _done = False
                for score, b, i, ln, parts in cand:
                    # 只从「尾部段」往前删，但**永远保前 2 段**：
                    # 第 1 段是子网编号/人名主语（"**Cats**：强烈反对 Const 对 SN116 的处理方式"），
                    # 第 2 段通常紧接核心事实。反过来「保头保尾」会留下残句——
                    # 实测 hi=170 时出现「Cats：这个立场不能写反。」这种只剩尾巴的句子，
                    # 主语和事实全丢了，信息量为零。
                    _parts = list(parts)
                    _num_before4 = _big_nums(ln)
                    while len(_parts) > 2 and _nchars(rebuild()) > hi:
                        _parts.pop()
                    newln = "".join(_parts).rstrip("，,；;：:")
                    # 结尾补句号：被收缩的句子不能以「；」「，」悬着，读起来像断线。
                    # （只补句号，不改字；原来的语气符号优先保留）
                    if not newln.rstrip().endswith(("。", "！", "？", "”", "…")):
                        newln = newln.rstrip() + "。"
                    # 同第 3 步：收缩后编号不能少（编号常在中间或尾部短语里）
                    _sn_before = set(_SN_IN_TEXT.findall(ln))
                    if _sn_before and not _sn_before <= set(_SN_IN_TEXT.findall(newln)):
                        continue                    # 会丢编号 → 换下一条处理
                    # v1.30.94：大额数字/百分比被逗号级收缩砍掉 → 也放弃。
                    # 「…转走 22.9 万 TAO（损失 3900 万美元）」被删成
                    # 「…转走 22.9 万 TAO」时，金额口径就没了，读者无法判断量级。
                    if _num_before4 and not _num_before4 <= _big_nums(newln):
                        continue
                    # v1.30.91：残句（引号未闭合 / 只剩动词无宾语）同样跳过。
                    # 实测「**SN88**：coinb_deficiency 表示。」就是这一步砍成 23 字的结果。
                    if _is_broken_item(newln):
                        continue
                    b["lines"][i] = newln
                    log_fn("机械裁剪：逗号级收缩（%d 分，%d→%d 字）→ %d 字"
                           % (score, _nchars(ln), _nchars(newln), _nchars(rebuild())))
                    _done = True
                    break
                if not _done:
                    break

        # ---- 5) 最后一招：删兜底板块整节，但必须仍过闸门（≥3 个板块）----
        # 与第 1 步同样的例外：整节删除也不许带走「独苗 SN 条目」，
        # 否则第 1 步辛苦保护的编号条目会从后门被删掉（用户硬规则：一条不删）。
        if _nchars(rebuild()) > hi:
            for b in sorted(titled_blocks(), key=lambda x: _item_importance("- x", x["title"])):
                if _nchars(rebuild()) <= hi:
                    break
                if not any(k in b["title"] for k in _FILLER_SECTIONS):
                    continue
                if len(titled_blocks()) - 1 < 3:      # 删了会掉到闸门线下 → 不删
                    continue
                if any(_sn_tier(ln) == 3 for ln in b["lines"] if _is_bullet(ln)):
                    # 节里还有独苗 SN 条目：只摘无编号条目，编号条目连同节标题留在原地
                    for ln in list(b["lines"]):
                        if _is_bullet(ln) and _sn_tier(ln) != 3:
                            b["lines"].remove(ln)
                    if _nchars(rebuild()) <= hi:
                        break
                    continue
                blocks.remove(b)
                log_fn("机械裁剪：整节省略兜底板块「%s」→ %d 字"
                       % (b["title"], _nchars(rebuild())))

        # ---- 6) 兜到底还超限：放开「每节保 1 条」，按重要性删到各节只剩 1 条 ----
        # 前面的步骤都留着「每节至少 1 条」的骨架，是为了不让板块整节消失；
        # 但如果骨架本身就把字数撑破了，只能连骨架一起按重要性做减法。
        # 这里仍保留 ≥1 条（删到 0 条会让板块标题空掉、闸门判残篇），
        # 且「一句话总结」永不参与——那是全文结论。
        #
        # **只处理 tier 1、2**：tier 3 是「独苗 SN 编号条目」，用户硬规则一条不删，
        # 宁可超字数也不能把它删掉。v1.30.90 初版这里写了 (1, 2, 3)，结果 12-29 真实稿
        # 的 SN12/SN86/SN95/SN117 全从这个后门被删了——这是本次改动里最严重的一个疏漏。
        #
        # v1.30.94：这里同样分两轮——先动非主干板块，主干板块留到最后一轮。
        # 否则第 1 步刚保护好的「重要人物观点」会从这个后门被削到只剩 1 条，
        # 等于保护白做（12-30 就是这样只剩 mcjkula 一句的）。
        for allow_core in (False, True):
            if _nchars(rebuild()) <= hi:
                break
            for tier in (1, 2):
                while _nchars(rebuild()) > hi:
                    cand = []
                    for b in blocks:
                        if not b["title"] or any(k in b["title"] for k in ("一句话总结", "一句话吐槽")):
                            continue
                        if any(k in b["title"] for k in _CORE_SECTIONS) and not allow_core:
                            continue
                        if _count_bullets(b) <= 1:
                            continue
                        for i, ln in enumerate(b["lines"]):
                            if not _is_bullet(ln) or _sn_tier(ln) != tier:
                                continue
                            # v1.30.94：与第 1 步一致——含大额数字的条目不在兜底轮整条删，
                            # 否则前面的保护会从这个后门漏掉（第一版就漏了：
                            # hi=200 时主线那条仍被整条删走，229,157 照样消失）。
                            if _big_nums(ln):
                                continue
                            cand.append((_item_importance(ln, b["title"]), b, ln, i))
                    if not cand:
                        break
                    cand.sort(key=lambda x: (x[0], -x[3]))
                    score, b, ln, _i = cand[0]
                    b["lines"].remove(ln)
                    log_fn("机械裁剪：兜底删「%s」%d 分那条 → %d 字"
                           % (b["title"], score, _nchars(rebuild())))
    finally:
        pass

    # ---- 7) 收尾：同板块内按重要性重排（重要的排前面）----
    # 删完/收缩完，条目在原位置留下空洞，读起来会「重要的一条夹在小事中间」。
    # 做法：把节内所有要点行集中排序后，连同原有的非要点行一起重新组装——
    # 要点行连续排在标题之后，其它行（空行等）排在末尾。
    # 不能「按原槽位回填」：槽位里夹着空行，回填后会出现「三条要点 / 空行 / 三条要点」
    # 这种断裂感（12-30 真实稿就是这样裂成两段的）。
    # 「一句话总结」只有一行且必须留最后，不参与重排。
    for b in blocks:
        if not b["title"] or any(k in b["title"] for k in ("一句话总结", "一句话吐槽")):
            continue
        bullets = [ln for ln in b["lines"] if _is_bullet(ln)]
        if len(bullets) < 2:
            continue
        others = [ln for ln in b["lines"][1:] if not _is_bullet(ln)]
        # v1.30.94：「必读重点」的第一条是**模型按事件量级排出的当天最大那件事**，
        # 不能被按分数重排挤走。分数只衡量「信息密度」，不衡量「事件量级」——
        # 12-31 实测重排后第一条变成了 SN120 锁仓（分数高），漏洞主线被挤到第 6 条，
        # 正是用户说的「敷衍」。这里把首条钉住，其余按分数排。
        head, rest = [], bullets
        if any(k in b["title"] for k in ("必读重点", "本周核心趋势")) and len(bullets) > 1:
            head, rest = bullets[:1], bullets[1:]
        b["lines"] = [b["lines"][0]] + head + sorted(
            rest, key=lambda ln: -_item_importance(ln, b["title"])) + others

    # ---- 8) 收尾：清掉板块内部的连续空行，但保证「标题前有空行」 ----
    # 条目被删掉后会在节内留下连续空行（12-30 实测「其他细节」中间裂开一段空白），
    # 看起来像两个板块被切开。B 站/飞书里 `**标题**` 前面没有空行会粘在上一段末尾，
    # 所以每个板块标题前统一保留**一个**空行做视觉分隔。
    for b in blocks:
        if not b["title"]:
            continue
        kept, prev_blank = [b["lines"][0]], False    # 第 0 行是标题
        for ln in b["lines"][1:]:
            blank = not ln.strip()
            if blank and prev_blank:
                continue
            prev_blank = blank
            kept.append(ln)
        while len(kept) > 1 and not kept[-1].strip():
            kept.pop()
        b["lines"] = kept

    # 板块之间补一个空行（首个板块的前导空行由调用方/清洗处理，这里只管板块 사이）
    out_lines = []
    for bi, b in enumerate(blocks):
        if b["title"] and out_lines and out_lines[-1].strip():
            out_lines.append("")
        out_lines.extend(b["lines"])

    # ---- 9) 收尾：条目不能以「；」「，」悬着 ----
    # 整条删除/截断都可能留下半句结尾（"…且无锁仓；"），读起来像断线。
    # 只补句号、不改字；已有语气符号的不动。
    for i, ln in enumerate(out_lines):
        if not _is_bullet(ln):
            continue
        s = ln.rstrip()
        if s.endswith(("；", ";", "，", ",")):
            out_lines[i] = s[:-1].rstrip() + "。"

    return "\n".join(out_lines)


def pretrim_research(digest, hi, log_fn=None):
    """投研报告专用机械粗裁（v1.30.50）：只删「🗓 重要事件时间线」里的冗余条目。

    为什么不用通用 trim_to_limit：投研小节标题是 emoji 开头（🗓 📊 💰 📌），
    不在 _SECTION_WORDS 里，通用函数识别不到节，会退化成「截长句」，可能误伤
    用户点名要求逐条保留的「📢 当日社区动态」与带数字的「💰 收入与回购」。

    只动时间线一个节，其余节（项目介绍/当前数据/收入与回购/社区动态/频道补充/
    预期跟踪）一行不碰。删除优先级：
      1) 内容重复的条目（同一事件保留最新一条，删更早的重复）；
      2) 不带 SN 编号、非红色📰 的普通条目（从旧到新）。
    红色📰 资讯条目无条件保留；时间线至少留 3 条；只裁到 hi 或刚好够，不追求极限。
    """
    log_fn = log_fn or (lambda m: None)
    lines = (digest or "").split("\n")

    def nchars(s):
        return len(re.sub(r"\s", "", s or ""))

    def is_head(s):
        t = (s or "").strip()
        if not t or t.startswith("-") or t.startswith(">"):
            return False
        if t.startswith("**"):
            return True
        return bool(re.match(r"^[🗓📊💰📌🎯📢🔎]", t))

    # 定位时间线节：从「🗓 重要事件时间线」到下一个节标题
    tl_start = tl_end = None
    for i, ln in enumerate(lines):
        if re.match(r"^🗓\s*重要事件时间线", ln.strip()):
            tl_start = i
            for j in range(i + 1, len(lines)):
                if is_head(lines[j]):
                    tl_end = j
                    break
            break
    if tl_start is None:              # 结构不认识 → 原样返回，交给 LLM/trim_to_limit
        return digest
    if tl_end is None:
        tl_end = len(lines)
    idxs = [i for i in range(tl_start + 1, tl_end)
            if lines[i].strip().startswith("- ")]
    if len(idxs) <= 3:
        return digest

    def protected(i):
        # 红色资讯必留：报告里 📰 前可能夹 ** 加粗标记（<font color="red">**📰 ...），
        # 用正则兜住各种写法，不能只匹配字面串。
        return bool(re.search(r'<font color="red">\s*\*{0,2}\s*📰', lines[i]))

    def core_key(s):
        # 去掉日期前缀后取前 24 字做重复判据（GitHub 连续两天同内容会命中）
        body = re.sub(r"^\s*-\s*\d{4}-\d{2}-\d{2}\s*·\s*", "", s)
        body = re.sub(r"^\s*-\s*\d{1,2}-\d{1,2}\s*·\s*", "", body)
        return re.sub(r"\s", "", body)[:24]

    before = nchars(digest)
    cur_n = before
    # 1) 重复条目：保留首次出现的（最新），后续标为可删
    to_remove = set()
    seen = set()
    for i in idxs:
        if protected(i):
            continue
        k = core_key(lines[i])
        if k in seen:
            to_remove.add(i)
        else:
            seen.add(k)
    # 2) 无 SN 编号、非红色📰 的普通条目（从旧到新）
    for i in reversed(idxs):
        if i in to_remove or protected(i):
            continue
        if not re.search(r"SN\s?\d{1,3}", lines[i], re.I):
            to_remove.add(i)

    removed = 0
    for i in sorted(to_remove, reverse=True):
        if cur_n <= hi or len(idxs) - removed <= 3:
            break
        cur_n -= nchars(lines[i])
        lines[i] = None
        removed += 1
    if not removed:
        return digest
    log_fn("投研机械粗裁：时间线删 %d 条冗余事件，%d → %d 字"
           % (removed, before, cur_n))
    return "\n".join(ln for ln in lines if ln is not None)


def _section_title(line):
    """若该行是板块标题，返回标题文字，否则 None。

    两种写法都认（v1.30.90）：
      · `**🔥 必读重点**`  —— 提示词要求的加粗写法；
      · `🔥 必读重点`      —— 模型经常漏掉星号。
    只认前一种时，整份稿会被判成「没有任何板块」，于是 trim_to_limit 里
    「只处理带标题的 block」把全部条目跳过，裁剪一步也动不了。
    12-30 真实回归就踩到了：模型输出的四个标题全无 `**`，3063 字的稿子
    「收尾裁剪」跑完仍是 3063 字，日志写「3063 → 3063 字」，等于空转。
    """
    s = (line or "").strip()
    if s.startswith("**"):
        m = re.match(r"^\*\*([^*\n]{1,40})\*\*", s)
        cand = m.group(1) if m else None
    else:
        # 不加粗写法：整行就是标题（允许带 emoji 前缀与说明括号）。
        # 必须很短：实测最长是「📢 当日社区动态（按人提炼）」13 字，
        # 留到 20 字；再长就一定是正文句子，不能当标题。
        if len(s) > 20 or s.startswith(("-", "•", "*", "#", "|", ">")):
            return None
        cand = s
    if not cand:
        return None
    # 标题里不该出现句末标点或逗号——那是正文句子（"🔥 必读重点：今天的重点是……"）。
    # 括号、冒号、顿号是允许的（「（按人提炼）」「A/B」）。
    if re.search(r"[。！？；，,;…]", cand):
        return None
    for w in _SECTION_WORDS:
        if w in cand:
            return cand
    return None


# 匹配正文里的子网编号（SN12 / SN 12 / sn12）。
#
# 为什么不能用 `\bSN\s?(\d{1,3})\b`（v1.30.90 修）：
# Python 的 `\b` 基于 `\w`，而 `\w` 包含中文，所以「iuac称是SN28 SayGM」这种
# 「中文紧跟 SN」的写法**匹配不到**——中文和 S 都被当成 word 字符，边界不存在。
# 实测中文群里这种写法极常见，导致带编号的条目被当成「无编号废话」删掉，
# 违反「带 SN 编号的条目一条不删」的硬规则（12-29 真实稿就丢了 SN28、SN86）。
#
# 改用「左侧不是 ASCII 字母数字」+「右侧不是数字」：
#   · 左侧排除 [A-Za-z0-9] → 「xSN28」「SN28」都算，中文/标点/空白后面都算；
#   · 右侧只排除数字 → 避免 SN12 吃掉 SN123 的前三位（SN 编号最大 3 位，故不会歧义）。
_SN_IN_TEXT = re.compile(r"(?i)(?<![A-Za-z0-9])SN\s?(\d{1,3})(?!\d)")


def audit_attribution(digest, items, window=2):
    """核验日报里「人物 ↔ 子网编号」的关联是否有原文直接依据。

    模型很容易把相隔数小时的两条无关消息拼成「某人是某子网所有者」，
    实测光靠提示词改不动，所以这里做机器核验，把结果交给调用方提示用户。

    可信条件（满足其一）：
      1) 该人物自己的某条发言里出现过这个编号；
      2) 该人物发言前后 window 条之内，有人提到过这个编号（当场对号入座）。

    返回 [(人物, 编号, 句子片段)]。
    """
    if not digest or not items:
        return []
    authors, _seen = [], set()
    for _r, _t, _a, _c in items:
        if _a and _a not in _seen:
            _seen.add(_a)
            _disp = _display_name(_a)   # 用全局 _CFG（本函数无 cfg 参数）
            if _disp not in authors:
                authors.append(_disp)
    authors.sort(key=len, reverse=True)   # 长名优先，避免短名把长名切碎

    idx_of, sn_at = {}, []
    for i, (_r, _t, _a, _c) in enumerate(items):
        idx_of.setdefault(_a, []).append(i)
        nums = set()
        for m in re.finditer(r"(?i)\b(?:SN\s?)?(\d{1,3})\b", _c):
            nums.add(int(m.group(1)))
        sn_at.append(nums)

    bad = []
    for line in digest.split("\n"):
        s = line.strip()
        if len(s) < 12:
            continue
        sns = set(int(x) for x in _SN_IN_TEXT.findall(s))
        if not sns:
            continue
        for nm in [a for a in authors if a in s]:
            for num in sns:
                if _attribution_ok(nm, num, idx_of, sn_at, window, len(items)):
                    continue
                bad.append((nm, num, s[:60]))
    return bad


def _attribution_ok(name, num, idx_of, sn_at, window, total):
    for i in idx_of.get(name, []):
        if num in sn_at[i]:
            return True
        lo, hi = max(0, i - window), min(total, i + window + 1)
        for j in range(lo, hi):
            if j != i and num in sn_at[j]:
                return True
    return False


# 「…（后确认为 SN103）」这类断言式绑定：模型最爱在这里编造归属
_LINK_ASSERT = re.compile(
    r"[（(][^（）()\n]{0,12}?(?:即|就是|实为|后确认|最终确认|确认为|对应|指的是)"
    r"[^（）()\n]{0,12}?SN\s?(\d{1,3})[^（）()\n]{0,8}[)）]")
_INLINE_ASSERT = re.compile(r"[，,；;]\s*(?:即|也就是|实为)\s*\**SN\s?(\d{1,3})\**")


def scrub_unsupported_links(digest, items, window=2):
    """兜底：若「A 的子网就是 SNxx」这类断言在原文查无实据，就把它降级成「（原文未指明编号）」。
    只处理上面两种高风险句式，不动其他内容。返回 (新文本, 改动条数)。"""
    if not digest or not items:
        return digest, 0
    authors, seen = [], set()
    for _r, _t, _a, _c in items:
        if _a and _a not in seen:
            seen.add(_a)
            authors.append(_a)
    authors.sort(key=len, reverse=True)
    idx_of, sn_at = {}, []
    for i, (_r, _t, _a, _c) in enumerate(items):
        idx_of.setdefault(_a, []).append(i)
        sn_at.append({int(x) for x in re.findall(r"(?i)\b(\d{1,3})\b", _c)})

    fixed, n = [], 0
    for line in digest.split("\n"):
        def ok(num):
            names = [a for a in authors if a in line]
            if not names:
                return True
            return any(_attribution_ok(nm, num, idx_of, sn_at, window, len(items)) for nm in names)

        def repl_paren(m):
            nonlocal n
            if ok(int(m.group(1))):
                return m.group(0)
            n += 1
            return "（原文未指明编号）"

        def repl_inline(m):
            nonlocal n
            if ok(int(m.group(1))):
                return m.group(0)
            n += 1
            return ""

        new = _LINK_ASSERT.sub(repl_paren, line)
        new = _INLINE_ASSERT.sub(repl_inline, new)
        fixed.append(new)
    if n:
        log("归属兜底：%d 处「某人→SN」断言在原文查无实据，已降级为「原文未指明编号」" % n)
    return "\n".join(fixed), n


# 常见英文术语 -> 中文（人名/子网名/代币名不动，避免误伤）
_EN_TERMS = [
    (r"(?i)\bcrater(?:ing|ed)?\b", "暴跌"),
    (r"(?i)\bcrash(?:ing|ed)?\b", "暴跌"),
    (r"(?i)\bAPY\b", "年化收益率"),
    (r"(?i)\bAPR\b", "年化收益率"),
    (r"(?i)\bbacking\b", "资本支持"),
    (r"(?i)\bbuybacks?\b", "回购"),
    (r"(?i)\bbuy(?:ing)?\s+back\b", "回购"),
    (r"(?i)\bemissions?\b", "排放"),
    (r"(?i)\bburn(?:ing|ed)?\b", "销毁"),
    (r"(?i)\bstaking\b", "质押"),
    (r"(?i)\bliquidity\b", "流动性"),
    (r"(?i)\bminers?\b", "矿工"),
    (r"(?i)\bvalidators?\b", "验证人"),
    (r"(?i)\bowners?\b", "所有者"),
    (r"(?i)\bdereg\w*\b", "注销"),
    (r"(?i)\brevenue\b", "营收"),
    (r"(?i)\bwhitelist\b", "白名单"),
    (r"(?i)\bincentives?\b", "激励"),
    (r"(?i)\bsubnets?\b", "子网"),
    (r"(?i)\bpre[- ]?sale\b", "预售"),
    (r"(?i)\bairdrop\b", "空投"),
    (r"(?i)\brug(?:ged|pull)?\b", "跑路"),
    (r"(?i)\bdodgy\b", "可疑"),
    (r"(?i)\bdump(?:ing|ed)?\b", "抛售"),
    (r"(?i)\bpost[- ]?mortem\b", "事后复盘"),
    (r"(?i)\bextractor\b", "收割者"),
    (r"(?i)\bgrifter\b", "骗子"),
    (r"(?i)\bbacked by\b", "由…投资"),
]


def reduce_english(text):
    """把日报里残留的通用英文术语换成中文；人名/子网名/代币名不在替换表内，不会被误改。"""
    if not text:
        return text
    s = text
    for pat, zh in _EN_TERMS:
        s = re.sub(pat, zh, s)
    # 括号里只剩英文原词（多是「可疑（dodgy）」这类翻译残渣）→ 整段去掉；常见代币/技术缩写保留
    _KEEP = {"tao", "dtao", "alpha", "gpu", "api", "ai", "agi", "llm", "defi", "nft", "sn"}

    def _drop_gloss(m):
        w = m.group(1).strip().lower()
        return m.group(0) if w in _KEEP else ""

    s = re.sub(r"[（(]\s*([A-Za-z][A-Za-z .'\-/]{0,18})\s*[)）]", _drop_gloss, s)
    # 「**@某人**」的 @ 去掉（日报里不需要 at）
    s = re.sub(r"\*\*@([^*\n]{1,24})\*\*", r"**\1**", s)
    # 清掉替换后留下的空括号与重复括号（如「暴跌（暴跌）」→「暴跌」）
    s = re.sub(r"[（(][\s,，、/]*[)）]", "", s)
    s = re.sub(r"([\u4e00-\u9fa5]{2,5})[（(]\1[)）]", r"\1", s)
    # 英文原词被翻成中文后，括号里只剩同一个中文词，直接去掉整个括号
    s = re.sub(r"[（(]\s*(?:暴跌|回购|排放|质押|销毁|流动性|矿工|验证人|所有者|注销|营收|白名单|激励|子网|预售|空投|跑路|年化收益率|资本支持|事后复盘|可疑|抛售|收割者|骗子)\s*[)）]", "", s)
    s = re.sub(r"[，,]{2,}", "，", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s


def _bigrams(s):
    s = re.sub(r"[\s*\-·，。、；：:（）()\[\]【】]", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s}


def dedupe_bullets(text, threshold=0.45):
    """跨小节去重：同一件事在「必读重点」和「其他细节」里各写一遍时，保留先出现的那条。
    只跟**其他小节**的要点比（同小节内的并列要点通常各说一件事，不动），
    用字符二元组 Jaccard 相似度判断，只删高度重复的行。"""
    kept, out, dropped = [], [], 0
    section = -1
    for line in text.split("\n"):
        s = line.strip()
        if _section_title(line) is not None:
            section += 1
        if s.startswith(("-", "•")) and len(s) > 24:
            bg = _bigrams(s)
            dup = False
            for kg, kl, sec in kept:
                if sec == section:
                    continue
                inter = len(bg & kg)
                if not inter:
                    continue
                jac = inter / max(1, len(bg | kg))
                cont = inter / max(1, min(len(bg), len(kg)))
                # 相似度高，或「短的那条几乎被长的那条覆盖」且两者长度接近，即视为重复
                if jac >= threshold or (cont >= 0.75 and len(bg) <= kl * 1.15):
                    dup = True
                    break
            if dup:
                dropped += 1
                continue
            kept.append((bg, len(bg), section))
        out.append(line)
    if dropped:
        log("去重：删除 %d 条与其他小节重复的要点" % dropped)
    return "\n".join(out)


_SEC_EMOJI = "🔥👥📎💡📰🗓📊📌⚠️✅🧩📢💬🔗👀"


def _unstick_inline_headings(text):
    """拆开「行首加粗块里 节名+正文 粘成一坨」的标题（v1.30.8）。

    实测两类：
      - `**📢 子网动态SN44 SN44 Score**（3 条）：...`
        → 拆出 `**📢 子网动态**` + `**SN44 SN44 Score**（3 条）：...`
      - `**💡 一句话总结TAO**价格跌破**$200**...`
        → 拆出 `**💡 一句话总结**` + `正文`（TAO 去掉误加粗、回到正文开头）
    只处理「整行以 **<emoji> <节名><紧接若干字>** 开头」且节名后还有内容的行，
    正常的 `**📢 子网动态**（N 条）` 这种子块标题不动。
    """
    if not text:
        return text
    words = "|".join(re.escape(w) for w in _SECTION_WORDS)
    pat = re.compile(r"^(\*{0,2}[%s])\s+(%s)([^*\n]{1,30})\*\*" % (_SEC_EMOJI, words))
    out = []
    for ln in text.split("\n"):
        m = pat.match(ln)
        if not m:
            out.append(ln)
            continue
        head, word, stuck = m.group(1), m.group(2), m.group(3)
        rest = ln[m.end():]
        # 节名后紧跟的必须是粘连的正文/子标题，不能是「**（N 条）**」这类正常留白
        if not stuck.strip() or stuck.lstrip().startswith("（"):
            out.append(ln)
            continue
        # 去掉标题开头可能的加粗星号，统一成 **emoji 节名** 独占一行
        clean_head = head.lstrip("*")
        title_line = "**%s %s**" % (clean_head, word)
        # 粘连内容回到正文：SN44 SN44 这类重复编号先去重，再去掉误加粗的星号
        body = re.sub(r"\b(SN\s*\d+)\s+\1\b", r"\1", stuck.strip())
        body = re.sub(r"\*+", "", body)
        body_line = body + rest
        out.extend([title_line, body_line])
    return "\n".join(out)


def _unstick_sections(text):
    """把小节标题从上一行要点里"抠"出来（模型偶尔会写成一整行）。

    实测缺陷：`- **BROdin**答仍用**Talisman📎 其他细节**` ——
    模型漏了换行，标题被包进上一条的加粗里；紧接着 _tidy_layout 又把列表项
    之间的空行删掉，标题就彻底粘死在正文中间，手机上看是一坨乱码。

    只匹配「emoji + 板块名」这种**标题专有形态**（正文里不会这么写），
    命中就在前面断行，并把上一行被切断的加粗补齐成对。
    """
    if not text:
        return text
    words = "|".join(re.escape(w) for w in _SECTION_WORDS)
    # 标题本身可能带加粗：`**📎 其他细节**`，开头这两个星号要一起吃掉
    pat = re.compile(r"(\*{0,2}[%s])\s*(%s)" % (_SEC_EMOJI, words))
    out = []
    canonical = re.compile(r"^\*\*[%s][\uFE0F]*\s+(%s)" % (_SEC_EMOJI, words))
    for ln in text.split("\n"):
        # 已经是规范标题（emoji 的变体选择符紧跟其后）就不要再拆：
        # `**⚠️ 风险汇总**` 曾在这里被误拆成 `**⚠` + `**️ 风险汇总**`
        if canonical.match(ln.strip()):
            out.append(ln)
            continue
        m = pat.search(ln)
        if not m or m.start() == 0 or not ln[:m.start()].strip():
            out.append(ln)
            continue
        prefix = ln[:m.start()]
        head = m.group(1)                     # 可能是 `📎` 或 `**📎`
        rest = ln[m.end():]
        if prefix.count("**") % 2 == 1:       # 上一行的加粗被这行截断了，补回来
            prefix += "**"
        if rest.startswith("**"):             # 标题的闭合星号被留在了后面
            rest = rest[2:]
        if not head.startswith("**"):         # 标题本来没加粗，这里统一补上
            head = "**" + head
        out.append(prefix.rstrip())
        out.append("")
        out.append("%s %s**%s" % (head, m.group(2), rest))
    # 再拆「行首加粗块里节名+正文粘连」（群日报实测）
    return _unstick_inline_headings("\n".join(out))


def _tidy_layout(text):
    """美化：列表项之间不空行（模型常把每条要点之间都空一行，手机上会拉得很长）。"""
    text = _unstick_sections(text)
    lines = [ln.rstrip() for ln in text.split("\n")]
    out = []
    for i, ln in enumerate(lines):
        if ln.strip() == "" and 0 < i < len(lines) - 1:
            prev = next((x for x in reversed(out) if x.strip()), "")
            nxt = None
            for j in range(i + 1, len(lines)):
                if lines[j].strip():
                    nxt = lines[j]
                    break
            if prev.strip().startswith(("-", "•")) and nxt and nxt.strip().startswith(("-", "•")):
                continue
        out.append(ln)
    txt = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", txt).strip()


def strip_length_tags(text):
    """删掉模型把「字数配额」写进正文的痕迹。

    实测缺陷：提示词里「每条 45-60 字」这类配额，模型会直接抄进正文，
    变成「**kτwτ**（45-60字）：详解…」——读者看到的是提示词，不是内容，
    既占字数又像机器在凑字数。提示词里已经反复禁止，但模型不听话，
    所以必须有一道代码闸门无脑删掉。

    只处理明确的「字数标注」，不碰正文里的正常数字：
      （45-60字）（约 50 字）（50字左右）[45-60字]（60-70 字）
    """
    if not text:
        return text
    s = text
    # 括号内：可选「约/约莫/左右」+ 数字 + 可选连接符 + 数字 + 可选空格 + 字 + 可选「左右/以内/以下」
    num = r"\d{1,4}"
    pat_bracket = re.compile(
        r"[（(\[【]\s*(?:约|大约|约莫|控制在)?\s*%s(?:\s*[-~～—至到]\s*%s)?\s*字"
        r"(?:左右|以内|以下)?\s*[)）\]】]" % (num, num))
    n = len(pat_bracket.findall(s))
    s = pat_bracket.sub("", s)
    # 行内裸写：「每条 45-60 字」「控制在 50 字左右」→ 整段删掉（它们只出现在元描述里）
    pat_bare = re.compile(r"(?:每条|每条控制在|控制在|约|大约)\s*%s(?:\s*[-~～—至到]\s*%s)?\s*字"
                          r"(?:左右|以内|以下)?" % (num, num))
    n += len(pat_bare.findall(s))
    s = pat_bare.sub("", s)
    # 清掉删完留下的空括号/悬空标点与多余空格
    s = re.sub(r"[（(]\s*[)）]", "", s)
    s = re.sub(r"\*\*\s*\*\*", "", s)
    # 🔥n 是**输入端**的表情回应热度标记（"🔥3 = 被回应 3 次"），不是给读者的内容。
    # 模型偶尔会把它当引用写进正文：`…放话「arbos 迟早背叛主子 const」（🔥2）`。
    # 括号里的直接连括号删；裸写的只删标记本身。
    s = re.sub(r"[（(\[【]\s*🔥\s*\d{1,4}\s*[)）\]】]", "", s)
    s = re.sub(r"(?<![^\s（(])🔥\s*\d{1,4}(?!\d)", "", s)
    # 加粗标记内侧夹空格（`** 补记 **`）会把 markdown 打断，渲染成星号：一律贴齐
    s = re.sub(r"\*\*[ \t]+([^\*\n]{1,80}?)\*\*", r"**\1**", s)
    s = re.sub(r"\*\*([^\*\n]{1,80}?)[ \t]+\*\*", r"**\1**", s)
    # **人名**后面补空格（只对「行首的加粗人名」生效；句中强调词加空格反而更糟）：
    #   `- **SN8 Vanta**遭社区FUD` → `- **SN8 Vanta** 遭社区FUD`
    #   `修复后**补记了这些交易**造成飙升` → 不动
    s = re.sub(r"(?m)^([-•]\s+)\*\*([^\*\n]{1,40})\*\*(?=[\u4e00-\u9fa5])",
               r"\1**\2** ", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"[（(]\s*[：:]\s*", "（", s)
    s = re.sub(r"[，,]\s*[，,]", "，", s)
    s = re.sub(r"：\s*：", "：", s)
    s = re.sub(r"^([-•]\s*)\s*[：:]\s*", r"\1", s, flags=re.M)
    s = re.sub(r"[ \t]+([，。；：！？、])", r"\1", s)
    # 整行被删空的列表项（只剩 `- ` 或 `- **x**`）一并删掉，否则会留下空项目符号
    s = re.sub(r"(?m)^\s*[-•]\s*\**\s*\**\s*$", "", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    if n:
        log("字数标注清除：%d 处「（45-60字）」这类提示词痕迹已删" % n)
    return s


def _normalize_daily_headings(text):
    """日报标题确定性归一：模型压缩/校对把四板块写歪时改回规范写法。

    实测缺陷（2026-11-30，kimi-k3.1-pro 压缩轮）：
      - `🔥 核心趋势` 混进了日报（周报标题串台，压缩提示词里曾误写这个）；
      - `⚠` 单独成行，下一行变成 `**️ 风险汇总**`（emoji 与加粗标题被拆开）。
    只改日报专属形态；周报的 `🔥 本周核心趋势` 原样保留。
    """
    if not text:
        return text
    lines = text.split("\n")
    out, i = [], 0
    while i < len(lines):
        s = lines[i].strip()
        # 拆行的 ⚠（单独一行） + 隔若干空行后的 **️ 风险汇总** → 合并成规范标题
        if s and re.fullmatch(r"⚠[\uFE0F]*", s):
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and "风险汇总" in lines[j] and "**" in lines[j]:
                out.append("**⚠️ 风险汇总**")
                i = j + 1
                continue
        out.append(lines[i])
        i += 1
    txt = "\n".join(out)
    # 日报首节标题：`🔥 核心趋势` / `**🔥 核心趋势**` → `**🔥 必读重点**`
    # （周报写的是「本周核心趋势」，不匹配本正则）
    txt = re.sub(r"(?m)^\*{0,2}🔥?\s*核心趋势\*{0,2}[ \t]*$",
                 "**🔥 必读重点**", txt)
    # 标题内只剩变体选择符的残缺加粗：`**️ 风险汇总**`
    txt = re.sub(r"(?m)^\*\*[\uFE0F\s]*风险汇总\*\*$", "**⚠️ 风险汇总**", txt)
    return txt


_REPORT_META_LINE = re.compile(
    r"^\s*[【\[]?\s*(?:压缩后稿件|压缩后的完整稿件|压缩后的完整日报|压缩后的完整周报|"
    r"修正后的完整日报|修正后的完整周报|校对后的完整日报|校对后的完整周报|"
    r"完整日报正文|完整周报正文|校对稿|压缩稿|修正稿)"
    # 模型常在标签里带上字数统计，如「【压缩后稿件，1265字】」——
    # 旧正则只认纯标签，这类变体漏网被推到群里（12-06 实测）。
    r"(?:[，,：:]\s*\d+\s*字?)?[】\]]?\s*[：:]?\s*$",
    re.I)


def _person_opinion_item(line):
    """人物观点条目的典型开头：「- **SN53 engy**：…」「- @someone …」。

    必读重点条目以 emoji/状态标记起头（⚠️/📌/✅），据此可区分压缩轮
    把「👥 重要人物观点」标题删掉后混入上一节的孤儿条目。
    """
    s = (line or "").strip()
    if not s.startswith(("-", "•")):
        return False
    body = s.lstrip("-• ").strip()
    return bool(re.match(r"^(?:\*\*)?(?:@|SN\s*\d+)", body, re.I))


def _find_orphan_person_start(lines, present):
    """找被压缩轮删掉标题后、挂在上一节里的人物观点条目起点。

    这些条目通常与上一节之间留一个空行（12-06 日报实测）。找不到返回 None。
    """
    idxs = sorted(present.values())
    for k, start in enumerate(idxs):
        end = idxs[k + 1] if k + 1 < len(idxs) else len(lines)
        i = start + 1
        while i < end:
            if not lines[i].strip():
                j = i + 1
                while j < end and not lines[j].strip():
                    j += 1
                cnt, k2 = 0, j
                while k2 < end and _person_opinion_item(lines[k2]):
                    cnt += 1
                    k2 += 1
                if cnt >= 2:
                    return j
                i = j
            else:
                i += 1
    return None


def finalize_daily_digest(text, log=None):
    """成稿交付前的最后确定性整理（v1.30.23）：补缺失板块标题 + 删同小节重复条目。

    起因：模型偶发严重跑偏（初稿 14081 字）经压缩/裁剪后，出现两种残留：
      ① 「👥 重要人物观点」等板块标题被裁掉，人物条目挂在上一节下面；
      ② 同一小节内 Kakashi/SN53 等条目被重复输出两遍。
    这两类都不是信息缺失，而是排版/重复问题，可在交付前确定性修掉，不重跑模型。
    """
    log = log or globals().get("log", print)
    if not text:
        return text
    lines = text.split("\n")
    titles = ["🔥 必读重点", "👥 重要人物观点", "📎 其他细节", "💡 一句话总结"]

    def has_title(ln, name):
        return name in ln and ("**" in ln or ln.strip().startswith(name))

    # ① 找已有标题的行号；缺失的板块按固定顺序补到「一句话总结」之前 / 文末
    present = {}
    for i, ln in enumerate(lines):
        for name in titles:
            if name not in present and has_title(ln, name):
                present[name] = i
    missing = [n for n in titles if n not in present]
    if missing:
        # 一句话总结必须最后；插到它之前，否则追加到末尾
        anchor = present.get("💡 一句话总结")
        if anchor is None:
            for i, ln in enumerate(lines):
                if "一句话总结" in ln:
                    anchor = i
                    break
        # v1.30.35：压缩轮删掉「👥 重要人物观点」标题后，人物条目仍挂在必读重点下。
        # 若照旧把标题插到「一句话总结」前，会落在条目之后 → 空标题被 ③ 再删，
        # 条目彻底没了板块归属（12-06 日报实测）。优先插到孤儿条目起点。
        orphan = _find_orphan_person_start(lines, present) if "👥 重要人物观点" in missing else None
        for n in missing:
            title = "**%s**" % n
            if orphan is not None and n == "👥 重要人物观点":
                lines.insert(orphan, "")
                lines.insert(orphan + 1, title)
                anchor += 2
                present[n] = orphan + 1
                # 后续标题插在本节之后，避免再次错位
                anchor = max(anchor, orphan + 2)
                log("成稿收尾：人物观点标题补回孤儿条目处（第 %d 行）" % (orphan + 1))
                continue
            if anchor is None:
                lines.append("")
                lines.append(title)
                anchor = len(lines) - 1
            else:
                lines.insert(anchor, title)
                lines.insert(anchor + 1, "")
                anchor += 2
                # 补齐后重新计算已有标题位置，避免重复插入
                present[n] = anchor - 2
        log("成稿收尾：补回缺失板块标题 %s" % "、".join(missing))

    # ② 同小节内精确重复条目去重（规范化后完全相同才算，避免误删不同观点）
    out, seen_in_section, section = [], set(), -1
    dropped = 0
    for ln in lines:
        if _section_title(ln) is not None:
            section += 1
            seen_in_section = set()
        s = ln.strip()
        if s.startswith(("-", "•")) and len(s) > 12:
            norm = re.sub(r"\s+", "", s)
            if norm in seen_in_section:
                dropped += 1
                continue
            seen_in_section.add(norm)
        out.append(ln)
    if dropped:
        log("成稿收尾：删除同小节内 %d 条完全重复要点" % dropped)

    # ②.5 删除残句条目（v1.30.91）
    # 来源有两类：裁剪收缩砍在引号/宾语中间（已在 trim_to_limit 里拦），以及
    # **模型原始输出就写残了**。后者拦不到，只能在这里统一兜住。
    # 保护：删完必须仍有 ≥3 个**有内容**的板块，否则整批不删（宁可留一条残句，
    # 也不要因为清理导致板块整节消失、正文闸门判残篇）。
    # 注意闸门必须数「有要点的板块」而不是「有标题的行」：本函数第 ① 步会先把
    # 缺失标题补齐（补成空壳），拿它数会得到虚高的 4，实际删完只剩空标题。
    def _sections_with_bullets(ls):
        n, has = 0, False
        for ln in ls:
            if _section_title(ln) is not None:
                if has:
                    n += 1
                has = False
            elif _is_bullet(ln):
                has = True
        return n + (1 if has else 0)

    _broken = [ln for ln in out if _is_bullet(ln) and _is_broken_item(ln)]
    if _broken:
        _keep = [ln for ln in out if not (_is_bullet(ln) and _is_broken_item(ln))]
        _n_sec = _sections_with_bullets(_keep)
        if _n_sec >= 3 and _sections_with_bullets(out) >= 3:
            out = _keep
            log("成稿收尾：删除 %d 条残句（引号未闭合/只剩动词无宾语）" % len(_broken))
        else:
            log("成稿收尾：%d 条残句未删（删完只剩 %d 个有内容的板块，会判残篇）"
                % (len(_broken), _n_sec))

    # ③ 删除「标题下面没有任何要点」的空板块（如重要人物观点被裁剪整节删空后只剩空标题）
    cleaned, i = [], 0
    while i < len(out):
        ln = out[i]
        if _section_title(ln) is not None:
            j = i + 1
            while j < len(out) and not out[j].strip():
                j += 1
            # 下一非空行是另一个标题或已到文末 → 本节无要点，跳过该标题
            if j >= len(out) or _section_title(out[j]) is not None:
                log("成稿收尾：删除空板块「%s」" % ln.strip().strip("*"))
                i += 1
                continue
        cleaned.append(ln)
        i += 1
    return "\n".join(cleaned)


def strip_report_meta(text):
    """删除模型把阶段名当标题写进正文的元标签（如「【压缩后稿件】」）。

    起因：2026-12-02 12-01 日报压缩轮把 `【压缩后稿件】` 当第一行输出，
    `sanitize_digest()` 只清洗板块与字数标注，正文闸门又只看「≥150字+≥2个板块名」，
    于是这行操作标签被一起推到飞书/TG，看起来像未完成的加工稿。
    """
    if not text:
        return text
    lines = text.split("\n")
    out, dropped = [], 0
    for line in lines:
        if _REPORT_META_LINE.match(line):
            dropped += 1
            continue
        out.append(line)
    if dropped:
        log("元标签清洗：删除 %d 行「压缩后稿件」等阶段标题" % dropped)
    return "\n".join(out).lstrip("\n")


def sanitize_digest(text):
    """删除日报中不应出现的板块（潜力观察 / 重点子网动向），返回清洗后的文本。"""
    if not text:
        return text
    text = strip_report_meta(text)
    out, skipping, dropped = [], False, []
    for line in text.split("\n"):
        title = _section_title(line)
        if title is not None:
            if any(w in title for w in _FORBIDDEN_SECTIONS):
                skipping = True
                dropped.append(title)
                continue
            skipping = False
        if skipping:
            continue
        out.append(line)
    txt = re.sub(r"\n[ \t]+\n", "\n\n", "\n".join(out))
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    txt = strip_length_tags(txt)
    txt = reduce_english(txt)
    txt = dedupe_bullets(txt)
    txt = _normalize_daily_headings(txt)
    txt = _tidy_layout(txt)
    if dropped:
        log("结构清洗：已剔除多余板块 %s" % "、".join(dropped))
    return txt


# 群内当日没有任何实质消息时，日报不是模型生成的，而是这条固定占位稿。
# 它只有几十字，天然过不了 _looks_like_daily_body 的 150 字下限——这**不是缺陷**：
# 闸门是给「模型可能吐残篇」的路径把关的，占位稿根本不走模型。
# 把文案抽成常量，生成处与测试共用同一判据，避免测试再去按文件名硬编码排除
# （原来只排除了 rao_2026-12-09 一个文件，12-22/12-23 又空日出稿后立刻变红）。
EMPTY_DAY_NOTICE_FMT = "📭 %s 频道 %s 当日无与 Bittensor 子网/重要成员相关的实质讨论。"


def _is_empty_day_notice(text):
    """这份稿子是不是「当日无实质讨论」的占位稿（不是模型生成的日报正文）。"""
    s = re.sub(r"\s", "", text or "")
    if not s:
        return False
    # 只认开头这一段特征：后面还会被追加「--- / 令牌：m/n · 次数：x/y」页脚
    return s.startswith("📭") and "当日无与Bittensor子网/重要成员相关的实质讨论" in s


def _looks_like_daily_body(text):
    """判断模型返回的是不是一份完整日报正文（防止元说明/思考过程被当正文推送）。

    2026-12-01 事故：kimi-k3.1-pro 在反馈重总结时只回了
    「先读当日消息与反馈，定位…再按正确主体改写日报。」39 个 token，
    后续流程没有闸门，直接把这句操作说明推到了飞书和 TG。
    """
    s = re.sub(r"\s", "", text or "")
    if len(s) < 150:
        return False
    # v1.30.59 事故（12-10 rao/dtt）：kimi-k3.1-pro 输出 15918 字英文思考草稿
    # （"I'll respond with the Chinese daily digest..." / "Potential output structure:"），
    # 因自言自语中提到「必读重点/一句话总结」混过旧闸门，被原样推送飞书+TG 6 分片。
    # 日报是中文稿，中文占比正常 45%+；思考草稿只有 8%。低于 28% 一律判非正文。
    zh = len(re.findall(r"[\u4e00-\u9fff]", s))
    if zh < len(s) * 0.28:
        return False
    # 思考草稿的自检式英文短语（模型在规划怎么写，不是在写日报）；命中 2 条即判非正文。
    # 这些短语正常日报正文不会出现（日报里的英文是群聊原话，不是"我要如何写"的自述）。
    head = (text or "")[:400].lower()
    think_marks = ("i'll respond", "i will respond", "should analyze", "should structure",
                   "should include", "should have all", "potential output structure",
                   "i have ", "i need to", "should be ", "could be ", "must include")
    if sum(1 for m in think_marks if m in head) >= 2:
        return False
    marks = ("必读重点", "重要人物观点", "人物观点", "其他细节", "一句话总结")
    return sum(1 for w in marks if w in s) >= 2


def _retry_generation_prompt(system_prompt):
    return (system_prompt + "\n\n【上一轮没有输出完整日报正文，只输出了说明/指令或残篇】"
            "这次必须直接输出四个小节的完整日报正文（🔥 必读重点 / 👥 重要人物观点 / "
            "📎 其他细节 / 💡 一句话总结），不要写任何操作说明、思考过程或「已修改」之类的话。")


def sanitize_chat(text):
    """水聊侧记的清洗：只做结构与排版整理，**不做英文替换**。
    梗、双关、原话片段一旦被翻译就失去味道，且容易改错意思；
    人名的准确性交给校对轮把关。"""
    if not text:
        return text
    out, skipping = [], False
    for line in text.split("\n"):
        title = _section_title(line)
        if title is not None:
            skipping = any(w in title for w in _FORBIDDEN_SECTIONS)
            if skipping:
                continue
        if skipping:
            continue
        out.append(line)
    txt = re.sub(r"\n[ \t]+\n", "\n\n", "\n".join(out))
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    txt = strip_length_tags(txt)
    txt = dedupe_bullets(txt)
    return _tidy_layout(txt)

class _GiveUpError(RuntimeError):
    """不可重试的判定性失败：重试必然复现，应立即把控制权交回上层。

    典型场景：推理模型把 max_tokens 全花在思考上、正文为空，且降档+扩容的自救
    额度已用完。这类失败在同一参数组合下是确定性的，外层 tries 再重试纯属烧预算。
    """


def call_llm(cfg, text_block, system_prompt=None, tries=3, budget=None):
    """调用任意 OpenAI 兼容的 /chat/completions 接口。

    所有渠道差异都通过 config 控制，不写死在代码里：
      deepseek_base_url / deepseek_model / deepseek_api_key
      deepseek_timeout         单次尝试超时秒数
      deepseek_total_budget    所有尝试合计的时间预算（秒），默认 240
      deepseek_max_tokens      输出上限（推理模型要留足思考空间）
      deepseek_extra_params    额外请求体，原样合并（如 {"enable_thinking": false}）
      deepseek_reasoning_effort 思考强度（low/medium/high），不配则用网关默认

    为什么要「总预算」而不是只设单次超时：单次 300 秒 × 3 次 = 最坏 15 分钟。
    2026-11-10 实测就是撞上这个 —— 远端两次 WinError 10054，一次卡满 205 秒，
    用户等一个「105」等了 9 分 51 秒。现在每次尝试的超时取
    min(单次超时, 剩余预算)，预算用完就带着已有错误抛出，由上层降级。

    思考量自适应（v1.30.89）：kimi-k3.1-pro 这类推理模型的思考量**没有上界**，
    实测同一份 430 条消息的日报 prompt，思考在 2684~24468 tokens 之间大幅波动。
    只把 max_tokens 抬到 16000 并不够——思考一旦吃满 16000，正文一个字都出不来
    （finish_reason=length、content 为空）；抬到 64000 下次仍可能被吃满。
    所以这里做三件事：
      ① 首次尝试就用 cfg 指定的 reasoning_effort（默认配 low），从源头把思考量压下来；
      ② 一旦遇到「思考吃满、正文为空」，自动提高 reasoning_effort 一档并放大
         max_tokens 重试——宁可多等几十秒也要出稿，而不是整份日报失败；
      ③ 若网关不支持 reasoning_effort（返回 4xx 提到 reasoning），自动剥掉该参数，
         退回纯 max_tokens 策略，不因一个可选参数把主体功能搞挂。
    """
    api_key = cfg["deepseek_api_key"]
    base = cfg.get("deepseek_base_url", "https://api.deepseek.com/v1").rstrip("/")
    model = cfg.get("deepseek_model", "deepseek-chat")
    timeout = int(cfg.get("deepseek_timeout", 120))
    if budget is None:
        budget = int(cfg.get("deepseek_total_budget", 240) or 240)
    deadline = time.time() + budget if budget and budget > 0 else None
    max_tokens = int(cfg.get("deepseek_max_tokens", 2500))
    url = base + "/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt or SYSTEM_PROMPT},
            {"role": "user", "content": text_block},
        ],
        "max_tokens": max_tokens,
    }
    # v1.30.48：temperature 默认不再发送。
    # 中转网关（engy.ai / saygm.com 的 kimi-k3.1-pro）会强制模型专用温度，
    # 传任何自定义值都 400（实测同一模型不同时刻报「only 0.6」「only 1」），
    # 不传则由网关用模型默认值——两个端点实测均正常且输出确定。
    # 仅当用户显式配置 deepseek_temperature 时才发送；
    # 若显式值仍被拒，下面 HTTPError 分支会自动去掉 temperature 重试。
    if "deepseek_temperature" in cfg and cfg.get("deepseek_temperature") is not None:
        payload["temperature"] = float(cfg["deepseek_temperature"])
    extra = cfg.get("deepseek_extra_params")
    if isinstance(extra, dict):
        payload.update(extra)
    # v1.30.89：思考强度。推理模型的思考量没有上界，实测同一份日报 prompt 思考
    # 在 2684~24468 tokens 之间波动；网关默认档会一路吃到把 max_tokens 花光。
    # 配 low 能稳定把思考压到 ~3k，45 秒出稿；不配则沿用网关默认（行为不变）。
    _effort_ladder = ["low", "medium", "high"]
    _effort = str(cfg.get("deepseek_reasoning_effort") or "").strip().lower()
    if _effort in _effort_ladder:
        payload["reasoning_effort"] = _effort
    else:
        _effort = ""
    _heal_round = 0     # 思考吃满后的自救次数（封顶 2 次，见下方空正文分支）
    body = json.dumps(payload).encode("utf-8")
    # v1.30.87：可被网关拒绝、需要逐层剥离的参数。中转网关会随时收紧对某些参数的
    # 限制，且同类错误可能连环出现（temperature 被拒 → 去掉后 thinking 又被拒），
    # 所以按参数逐个剥离、每个只剥一次，避免死循环。
    _stripped = set()
    last = None
    op = _opener_for(url)   # 国内 LLM 直连、其余走代理，避免被 Clash 节点 502
    # v1.30.69 网络层通道兜底：主通道（代理/直连）遇到 SSL EOF、connection reset、
    # timeout 这类传输错误时，惰性切到备用通道再试一次。业务错误（HTTP 4xx）和
    # 空正文不切通道——那两类换通道也没用。只切一次，避免两条通道来回抖动。
    alt_op = None
    switched = False
    i = 0
    while i < tries:
        # 每次尝试的超时取 min(单次超时, 剩余总预算)：预算不够就别再开新的一轮，
        # 否则「最后一次重试」会把总耗时拖成单次超时的好几倍。
        eff_timeout = timeout
        if deadline:
            remain = deadline - time.time()
            if remain <= 5:
                log("  ↳ %s 时间预算用尽（%ds），不再重试" % (model, budget))
                break
            eff_timeout = int(min(timeout, remain))
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Authorization", "Bearer %s" % api_key)
        req.add_header("Content-Type", "application/json")
        try:
            with op.open(req, timeout=eff_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            content = (msg.get("content") or "").strip()
            usage = data.get("usage") or {}
            _u = usage.get("completion_tokens_details") or {}
            log("  %s 用量：输入 %s / 输出 %s（其中思考 %s）"
                % (model, usage.get("prompt_tokens", "?"), usage.get("completion_tokens", "?"),
                   _u.get("reasoning_tokens", 0)))
            if not content:
                # 推理模型常见坑：思考把 max_tokens 吃光，正文被截成空串。
                reasoning = msg.get("reasoning_content") or ""
                last = (
                    "%s 返回空正文（finish_reason=%s，思考 %d 字符，输出 %s tokens）；"
                    "多半是 deepseek_max_tokens 不够，或模型在思考阶段被截断"
                    % (model, choice.get("finish_reason"), len(reasoning),
                       usage.get("completion_tokens", "?")))
                # v1.30.89：思考吃满导致空正文时的自救（本类失败的唯一有效解）。
                # 单纯抬 max_tokens 治不了根——思考量没有上界，抬到多少就可能吃满多少
                # （实测 16000 吃满；同一 prompt 不作处理时思考跑到 24468，64000 也会被吃）。
                # 正确做法是双管：
                #   ① 把思考强度往**下**压（吃满说明想太多了，不是想得不够）；
                #   ② 同时把 max_tokens 翻倍，给正文留出确定的空间。
                # 两个动作都做，任一生效即可出稿；最多自救 2 次，不会无限放大。
                if _heal_round < 2:
                    _heal_round += 1
                    if _effort in _effort_ladder:
                        _idx = _effort_ladder.index(_effort)
                        if _idx > 0:                      # 先降一档思考强度
                            _effort = _effort_ladder[_idx - 1]
                            payload["reasoning_effort"] = _effort
                    payload["max_tokens"] = int(payload["max_tokens"]) * 2
                    body = json.dumps(payload).encode("utf-8")
                    log("  ↳ %s 思考吃满 max_tokens、正文为空：思考强度→%s，max_tokens→%s，重试"
                        % (model, _effort or "网关默认", payload["max_tokens"]))
                    continue
                # 自救额度用完还空正文：同一参数组合下这类失败会必然复现
                # （2026-12-30 实测同一 prompt 连试 3 次，思考次次吃满 16000），
                # 继续按外层 tries 重试只是把时间预算烧光、把一份日报拖成十几分钟。
                # 这里直接放弃，把剩余预算还给上层去做降级处理。
                log("  ↳ %s 自救额度已用完仍为空正文，判定非偶发，立即放弃（不再重试）"
                    % model)
                raise _GiveUpError(last)
            return content
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            last = "%s HTTP 错误 %s: %s" % (model, e.code, detail)
            # 4xx 通常是 key/参数错误，重试无意义，直接抛出。
            # 但中转网关（如 engy.ai）会把上游瞬时故障包装成 400，body 里带
            # upstream_400 / server_error / invalid request 字样——这类是抖动，
            # 重试可恢复（2026-11-24 SN53 频道节实测：同样请求隔几秒就成功）。
            # 只有明确是上游错误才纳入重试，避免掩盖真正的 key/参数错误。
            _low = detail.lower()
            _upstream_glitch = ("upstream_400" in _low or "upstream_500" in _low
                                or "server_error" in _low
                                or ("invalid request" in _low and e.code == 400))
            # v1.30.48 / v1.30.87：中转网关对某些参数有「模型专用硬约束」，传什么值都可能被拒，
            # 甚至两条规则自相矛盾——2026-12-30 实测 kimi-k3.1-pro：
            #   带 thinking → 「temperature must be 1 for kimi-k3.1-pro」
            #   真传 1     → 「invalid temperature: only 0.6 is allowed」
            #   不带 thinking → 正常返回
            # 同一请求里两条断言互相否定，说明该链路把两个参数绑死了，唯一解是把
            # 触发换链路的参数整个剥掉，让网关走它自己的默认链路（实测不带即成功）。
            # 剥参数优先顺序：thinking（换链路的开关）→ temperature → 其他。
            # 每个参数只剥一次，剥完仍报同类错说明不是它的问题，交给下面正常处理。
            if (400 <= e.code < 500 and e.code != 429 and not _upstream_glitch
                    and ("temperature" in _low or "thinking" in _low
                         or "reasoning" in _low or "enable_thinking" in _low)):
                victim = None
                for _p in ("thinking", "temperature", "reasoning_effort", "enable_thinking"):
                    if _p in payload and _p not in _stripped:
                        victim = _p
                        break
                if victim:
                    _stripped.add(victim)
                    payload.pop(victim, None)
                    if victim == "reasoning_effort":
                        # 剥掉后就不再尝试升/降档了，否则会立刻被同一个错误打回
                        _effort = ""
                    body = json.dumps(payload).encode("utf-8")
                    log("  ↳ %s 拒绝参数 %s（%s），剥离后立即重试"
                        % (model, victim, detail[:70]))
                    continue
            if 400 <= e.code < 500 and e.code != 429 and not _upstream_glitch:
                raise RuntimeError(last)
        except _GiveUpError:
            # 不可重试的判定性失败（如「思考吃满、自救额度已用完」）：
            # 必须穿过下面的 except Exception，否则会被当成普通异常再重试，
            # 白白烧掉时间预算（2026-12-30 实测连烧 7 次请求才放弃）。
            raise
        except urllib.error.URLError as e:
            # 传输层错误（SSL EOF / connection reset / timeout / 远端断开）：
            # 这类是通道抖动，不是参数问题，切换通道有实际意义。
            # HTTPError 是 URLError 子类，但已在上面单独分支处理，不会走到这里。
            last = "%s 调用失败：%s" % (model, e)
            if not switched:
                alt_op = _alt_opener_for(url, op)
                if alt_op is not None:
                    switched = True
                    op = alt_op
                    log("  ↳ %s 网络层抖动，切换备用通道重试" % model)
        except Exception as e:
            last = "%s 调用失败：%s" % (model, e)
        i += 1
        if i < tries:
            wait = 10 * i
            if deadline:
                wait = max(1, min(wait, int(deadline - time.time())))
            log("  ↳ %s 第 %d/%d 次尝试失败（%s），%ds 后重试"
                % (model, i, tries, last, wait))
            time.sleep(wait)
    raise RuntimeError(last or "LLM 调用未成功（时间预算用尽或全部尝试失败）")


# 向后兼容：老代码（监听、脚本）仍调用 call_deepseek
def call_deepseek(cfg, text_block, system_prompt=None, tries=3):
    return call_llm(cfg, text_block, system_prompt=system_prompt, tries=tries)

# Discord 日报核心人物（用户 2026-11-22 确认）：5GuRL / Fish | lium.io / orange 是群里
# 最有信息量的交易者/团队方发言，其观点是社区情绪与预期的重要信号。他们的发言必须
# 逐条进「重要人物观点」节，不得当「普通群友」过滤；提炼要讲清真正观点与结论。
DEFAULT_DAILY_KEY_AUTHORS = ["5GuRL", "Fish | lium.io", "orange", "baobab", "kakashi"]


def _daily_key_authors(cfg=None):
    """Discord 日报核心人物名单。

    v1.30.22：用户点名 baobab/kakashi/orange 等为重要人物；名单 = 默认值 ∪
    config.daily_key_authors ∪ config.daily_key_authors_extra（增量补充，避免改动主名单语义）。
    dtt 关键词监控里被标注的人物，另经 _dtt_watch_authors() 作为「关注人物」提示给模型，
    不直接混进 ★核心（否则 dtt 事件里 71 个带备注的子网所有者会被全标核心）。
    """
    c = cfg if cfg is not None else (_CFG or {})
    names = list(DEFAULT_DAILY_KEY_AUTHORS)
    for key in ("daily_key_authors", "daily_key_authors_extra"):
        v = c.get(key)
        if v is None:
            continue
        if isinstance(v, str):
            v = [v]
        names += [str(x).strip() for x in v if str(x).strip()]
    out, seen = [], set()
    for n in names:
        k = _norm_author(n)
        if k and k not in seen:
            seen.add(k)
            out.append(n)
    return out


_DTT_WATCH_TTL = 1800          # dtt 关注人物缓存 30 分钟
_DTT_WATCH_CACHE = {}           # {cfg_signature: (ts, names)}


def _dtt_watch_authors(cfg=None, day_str=None, log=None):
    """从 dtt 当日事件流反查「被监控/高频出现的人物」（v1.30.22）。

    口径：author 带「备注:」且备注为**人名型**（非纯数字 SN / 非 dtao）的账号，
    或当日出现 ≥3 次的活跃账号——这些人被 dtt 持续采集，其表态算重要信号。
    只作输入里的「dtt 关注人物」提示块，不自动升级成 ★核心，避免 71 个子网所有者全变核心。
    失败静默降级为空（不影响日报），带 30 分钟缓存。
    """
    c = cfg if cfg is not None else (_CFG or {})
    sig = "%s|%s" % (day_str or "", c.get("output_dir", "exports"))
    hit = _DTT_WATCH_CACHE.get(sig)
    if hit and time.time() - hit[0] < _DTT_WATCH_TTL:
        return hit[1]
    try:
        import collections
        out_dir = os.path.join(HERE, c.get("output_dir", "exports"), "community")
        pat = os.path.join(out_dir, "community_%s.json" % day_str) if day_str else \
              os.path.join(out_dir, "community_*.json")
        files = [pat] if day_str else sorted(glob.glob(pat))
        authors = collections.Counter()
        for fp in files[-2:]:
            if not os.path.exists(fp):
                continue
            with open(fp, encoding="utf-8") as f:
                data = json.load(f)
            for e in (data.get("events") or []):
                a = (e.get("author") or "").strip()
                if not a:
                    continue
                base = a.split(",备注:")[0].strip()
                note = a.split(",备注:")[1].strip() if ",备注:" in a else ""
                # 备注是人名型（非纯数字 SN、非 dtao/通用词）→ 明确监控对象
                if note and not note.isdigit() and note.lower() not in ("dtao", "tao"):
                    authors[base] += 3
                else:
                    authors[base] += 1
        names = [a for a, n in authors.most_common(12) if n >= 3]
        _DTT_WATCH_CACHE[sig] = (time.time(), names)
        return names
    except Exception:
        return []


def _norm_author(a):
    """作者名规范化用于核心人物匹配：去 @handle 后缀、去 _数字辨识码、压空格、小写。"""
    a = (a or "").strip()
    a = a.split("@")[0].strip()
    a = re.sub(r"_\d{2,6}$", "", a).strip()
    a = re.sub(r"\s+", " ", a).strip()
    return a.lower()


def _is_daily_key(author, cfg=None):
    """是否 Discord 日报核心人物（只对作者字段做精确匹配，不做正文匹配以免伤）。"""
    na = _norm_author(author)
    if not na:
        return False
    return any(na == _norm_author(n) for n in _daily_key_authors(cfg))


# 装饰字符：希腊字母(ταοεκ…)、emoji、方向/杂项符号(✠🌊→…)、变体选择符
# 与 community_digest._DECOR_RE 保持一致，避免 DC 日报与社区日报人名口径打架
_DECOR_RE = re.compile(r"[\u0370-\u03ff\u2190-\u2bff\U0001f000-\U0001faff\ufe0f\u200d]")


def _simplify_author_name(a):
    """去装饰：emoji/希腊字母/`|`后缀/多余空格，取最像名字的第一个实质词。

    与 community_digest._simplify_name 同规则，例：
      cicada | τ  → cicada      ✠ PUNISHER ττ ✠ → PUNISHER
      Aphτ 🌊α    → Aph         Chairman τao    → Chairman
    """
    a = (a or "").strip()
    if not a:
        return a
    clean = _DECOR_RE.sub(" ", a)
    clean = re.sub(r"[|｜]", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        clean = a
    toks = [t for t in clean.split() if t]
    if len(toks) > 1:
        return toks[0]
    return clean


def _display_alias(author, cfg=None):
    """账号 → 用户指定的显示名（config.author_display_alias，如 5gurl→iuac、orange→rrik）。

    匹配用规范化名（小写/去 @handle/去 _辨识码），映射后的人名同时进入「发言者名单」
    与正文标记，模型照抄名单即可，报告里统一显示用户认可的备注名。
    """
    c = cfg if cfg is not None else (_CFG or {})
    m = c.get("author_display_alias") or {}
    if not isinstance(m, dict) or not m:
        return author
    na = _norm_author(author)
    for k, v in m.items():
        if na == _norm_author(k) or (author or "").strip().lower() == str(k).strip().lower():
            return str(v).strip()
    return author


def _display_name(author, cfg=None):
    """DC 日报人名显示：先别名映射（iuac/rrik 等用户指定名优先），再清装饰。

    无别名映射时把 `cicada | τ` 这类带装饰的原始昵称简化成 `cicada`，
    与社区日报口径一致。注意：改名只影响「显示」，不影响 _is_daily_key 的核心人物判定
    （那里走 _norm_author 匹配原始名）。
    """
    a = _display_alias(author, cfg)
    a = _simplify_author_name(a)
    # 名字_辨识码 → 取名字（与社区日报 _display_author 一致，仅无别名命中时生效）
    return re.sub(r"_\d{2,6}$", "", a).strip()


_TWEET_LINK_RE = re.compile(
    r"(?i)https?://(?:www\.)?(?:x\.com|twitter\.com)/", re.I)


def _daily_author_ids(cfg, day_str):
    """当日导出的 <@数字ID> → 可读名字映射（v1.30.22）。

    Discord 正文里 @人 是 <@数字ID>，模型看不懂是谁，导致「谁回应谁」丢失。
    这里从当日导出 JSON 的 author.id / author.nickname 建映射，渲染正文时替换。
    """
    out = {}
    try:
        for e in _day_exports(cfg, day_str):
            jp = e["json"] if isinstance(e, dict) else e
            if not os.path.exists(jp):
                continue
            with open(jp, encoding="utf-8") as f:
                data = json.load(f)
            for m in (data.get("messages") or []):
                a = m.get("author") or {}
                aid, nm = str(a.get("id") or ""), (a.get("nickname") or a.get("name") or "")
                if aid and nm:
                    out[aid] = _display_name(nm, cfg)
    except Exception:
        pass
    return out


def verify_daily_links(cfg, items, log=None):
    """核实 DC 日报当日消息里的推文链接（v1.30.22）。

    用户硬规则：链接不能剥离，要抓正文解读并总结（转发人→发布人→内容观点→
    热度→评论观点）。复用 tweet_fetch.verify_links 的镜像正文+热度+CDP评论，
    返回 {消息序号(1-based): [tweet_info, ...]}。失败如实标注、绝不编造。
    单日核实条数与缓存由 tweet_fetch 统一管控，不会重复刷接口。
    """
    log = log or globals().get("log", print)
    pairs = [(i, c) for i, (_r, _t, _a, c) in enumerate(items)
             if _TWEET_LINK_RE.search(c or "")]
    if not pairs:
        return {}
    try:
        import tweet_fetch as TF
        events = [{"content": c} for _i, c in pairs]
        TF.verify_links(events, cfg=cfg, log=log)
        return {idx + 1: (ev.get("_tweets") or [])
                for (idx, _c), ev in zip(pairs, events)}
    except Exception as e:
        log("DC 日报推文核实失败（降级为只留原链接，禁止编造）：%s" % str(e)[:120])
        return {}


def _tweet_interpret_lines(tweets):
    """把核实过的推文渲染成「发布人→正文→热度→评论观点」解读行（与 TG 群日报同口径）。"""
    out = []
    for tw in (tweets or []):
        if not (tw.get("ok") and tw.get("text")):
            out.append("    ↳ 🔗链接解读：%s；只写该消息里已有的上下文，禁止编造推文正文。"
                       % (tw.get("note") or "内容未能核实"))
            continue
        who = ("发布人 %s" % tw["author"]) if tw.get("author") else "发布人未核实"
        text = re.sub(r"\s+", " ", tw["text"]).strip()[:700]
        out.append("    ↳ 🔗链接解读（%s）：%s" % (who, text))
        eng = tw.get("engagement") or {}
        eng_txt = " ".join("%s %s" % (k, v) for k, v in eng.items()
                           if isinstance(v, int) and v >= 0)
        if eng_txt:
            out.append("    ↳ 热度：%s（按真实抓取数字反馈，不得改动）" % eng_txt)
        replies = tw.get("replies") or []
        if tw.get("replies_ok") and replies:
            parts = ["%s：%s" % (r.get("who") or "某用户", r.get("text") or "")
                     for r in replies[:5]]
            out.append("    ↳ 评论观点（可见回复）：%s" % " ｜ ".join(parts))
        else:
            note = tw.get("reply_note") or "评论内容未能核实"
            out.append("    ↳ 评论观点：%s；只报评论数量，禁止编造评论内容。" % note)
    return out


# @提及（Discord <@数字ID>）：转成可读名字，便于模型判断「谁在回应谁」。
_MENTION_ID_RE = re.compile(r"<@!?(\d+)>")


def _mention_label(author, author_ids):
    """把消息正文里的 <@数字ID> 换成 @名字（当日发言者名单内的才换）。"""
    def repl(m):
        who = author_ids.get(m.group(1))
        return ("@%s" % who) if who else m.group(0)
    return _MENTION_ID_RE.sub(repl, author)


def _topic_heat_block(items, top=6):
    """统计当日「大篇幅讨论的话题」，生成给模型看的「今日讨论热度」区块（v1.30.94）。

    为什么需要（用户原话「群聊大篇幅聊的问题一定是重点问题，不要生硬的和子网挂钩」）：
    旧链路的「重点」信号只有两条——有没有 SN 编号、有没有 🔥 表情回应。两条都漏了
    「一群人围着同一件事聊了 130 条」这种最真实的热度。12-30 群里 131 条消息全在
    讨论同一场漏洞事件，但因为很多条既不含「SN」也不含白名单关键词，
    既没进日报、也没进「必读重点」，最后被压成一句「团队会全力审查升级」。

    做法：按话题词表统计命中消息数，取前 N 个话题，把「话题 → 多少条 → 多少人参与 →
    时间跨度」写进输入，并明确要求模型把高热话题写进「必读重点」。
    这样模型拿到的是「群今天在为什么吵」，而不是只剩「哪些子网被提到了」。

    注意：这里**只做统计、不做取舍**——不因为它没挂 SN 编号就降权，
    也不因为话题词表没覆盖到就丢掉（话题词表只用于聚合提示，不用于过滤）。
    """
    TOPICS = (
        ("安全事件/漏洞", re.compile(
            r"(?i)(hack\w*|exploit\w*|attack\w*|vulnerab\w*|drain\w*|stolen|theft|breach|"
            r"hacker|恶意|被盗|漏洞|攻击)")) ,
        ("量子/PQ 迁移", re.compile(r"(?i)(quantum|post[- ]?quantum|\bpq\b|量子)")),
        ("锁仓/质押/委托", re.compile(
            r"(?i)(conviction|lock\w*|unlock\w*|stake\w*|unstake\w*|delegat\w*|vesting|"
            r"锁仓|质押)")),
        ("emission/激励/收益", re.compile(
            r"(?i)(emission\w*|incentive\w*|reward\w*|yield|apr|apy|halving|通胀|激励|收益)")),
        ("回购/销毁/营收", re.compile(
            r"(?i)(buyback|buy back|burn\w*|revenue|income|earnings|回购|销毁|营收)")),
        ("价格/行情/估值", re.compile(
            r"(?i)(price|market\s?cap|valuation|pump|dump|ath|跌幅|涨幅|行情|估值|价格)")),
        ("治理/提案/投票", re.compile(
            r"(?i)(governance|proposal|propose|vote|voting|council|senate|提案|治理|投票)")),
        ("停链/重启/恢复", re.compile(
            r"(?i)(halt\w*|pause\w*|resume\w*|restart\w*|rollback|revert|outage|停链|重启|恢复)")),
        ("理赔/追回", re.compile(
            r"(?i)(recover\w*|compensat\w*|refund\w*|reimburse\w*|make whole|追回|赔偿|赔付)")),
        ("注册/注销/owner 变更", re.compile(
            r"(?i)(regist\w*|dereg\w*|owner\s?swap|immunity|alpha\s?out|注销|注册|易主)")),
        ("产品/UI/PMF", re.compile(
            r"(?i)(product|\bui\b|\bux\b|pmf|roadmap|whitepaper|launch\w*|release\w*|"
            r"产品|体验|路线图)")),
        ("跨链桥/wTAO", re.compile(r"(?i)(bridge|wtao|跨链)")),
    )
    try:
        stats = []
        for name, pat in TOPICS:
            hit_idx = [i for i, (_r, _t, _a, _c) in enumerate(items)
                       if pat.search(_c or "") or pat.search(_a or "")]
            if not hit_idx:
                continue
            people = {(items[i][2] or "") for i in hit_idx}
            times = [str(items[i][1]) for i in hit_idx if items[i][1]]
            stats.append({
                "name": name, "n": len(hit_idx), "people": len(people),
                "first": times[0] if times else "", "last": times[-1] if times else "",
            })
        if not stats:
            return ""
        stats.sort(key=lambda x: (-x["n"], -x["people"]))
        stats = stats[:top]
        # 覆盖率：前几个话题占了多少条消息（>35% 且 >=15 条才算「刷屏级」）
        total = max(1, len(items))
        lines = ["【今日讨论热度（按消息条数统计，**大篇幅讨论即重点**，不得因未挂 SN 编号而降权）】"]
        for s in stats:
            lines.append("- %s：%d 条消息、%d 人参与、时间 %s~%s"
                         % (s["name"], s["n"], s["people"], s["first"] or "?", s["last"] or "?"))
        top1 = stats[0]
        total_all = max(1, len(items))
        second_n = stats[1]["n"] if len(stats) > 1 else 0
        # 判定「主线」用两条口径取其一（v1.30.94）：
        #   ① 占比 >= 20%：话题少时最可靠；
        #   ② 领先第二名 >= 1.5 倍且自身 >= 20 条：过滤放宽后消息总数可能上千条，
        #      此时占比被稀释到个位数（12-30 实测 109/1660 = 6.6%），但 109 条 vs 60 条
        #      的领先度本身就说明「全群在聊这一件事」。只按占比会漏判真正的主线。
        is_main = (top1["n"] >= 15 and top1["n"] / total_all >= 0.20) or \
                  (top1["n"] >= 20 and second_n > 0 and top1["n"] >= second_n * 1.5)
        if is_main:
            lines.append("")
            lines.append("🚨 **【当天主线声明】最高热话题「%s」：%d 条消息、%d 人参与，"
                         "领先第二热话题（%s，%d 条）%.1f 倍。这就是当天的第一重点。**"
                         % (top1["name"], top1["n"], top1["people"],
                            stats[1]["name"] if len(stats) > 1 else "无",
                            second_n,
                            (top1["n"] / float(second_n)) if second_n else 0.0))
            lines.append("对它的硬性写法要求：")
            lines.append("① 必须作为「🔥 必读重点」的**第一条**，写清「发生了什么 → 关键数字 → "
                         "谁说的/有几种说法 → 还有什么分歧或未解答」；")
            lines.append("② **不同口径的数字要并列写出并标明来源**（例如群里有人说 159k、"
                         "另一份链上表格写 229,157，就写「X 称约 15.9 万 TAO、Y 的链上表列为 229,157」，"
                         "**绝对不许自己取中间值或折算成一个原文没有的数字**）；")
            lines.append("③ 不许压缩成「某某称团队会处理」这类没有信息量的话——那样读者读完"
                         "仍然不知道发生了什么、损失多大；")
            lines.append("④ 与它相关的子网讨论（owner 责任、相关子网受损、后续赔偿）可另起条目，"
                         "但**主线本身不能被子网条目替代**。")
        lines.append("说明：以上是话题热度统计，用于判断「什么值得进必读重点」；"
                     "它与子网覆盖是两条独立维度——话题没有 SN 编号也照样是重点，"
                     "不要为了凑子网覆盖而把热门话题拆成子网条目。")
        return "\n".join(lines)
    except Exception:
        return ""


def build_text_block(channel_name, day, items, extra_hint_items=None, cfg=None,
                     link_map=None, author_ids=None, watch_authors=None):
    cfg = cfg if cfg is not None else (_CFG or {})
    # 发言者名单：给模型一份白名单，防止人名被音译、缩写或凭空编造
    # （只含**总结日**当天的发言者；背景资料里的人不能作为当日发言者出现）
    authors, _seen = [], set()
    for _r, _t, _a, _c in items:
        if _a and _a not in _seen:
            _seen.add(_a)
            _disp = _display_name(_a, cfg)
            if _disp not in authors:
                authors.append(_disp)
    has_next_day = any(str(_t).startswith("次日") for _r, _t, _a, _c in items)
    lines = ["频道：%s    日期：%s    当日消息 %d 条（**按时间顺序**，含少量上下文消息；"
             "🔥n 表示该条被表情回应 n 次，热度参考）"
             % (channel_name, day + ("（含次日今晨补录段）" if has_next_day else ""), len(items)),
             "当日发言者名单（共 %d 人；引用人名时必须原样照抄，不得音译/缩写/改写大小写，"
             "名单外的名字不得作为发言者出现）：%s"
             % (len(authors), "、".join(authors))]
    # 核心人物单列：其发言在输入里打 ★核心 标记，提示词据此强制进「重要人物观点」节。
    key_present = []
    for _r, _t, _a, _c in items:
        if _a and _is_daily_key(_a, cfg):
            _disp = _display_name(_a, cfg)   # 核心人物名单也用显示名（别名+装饰清理）
            if _disp not in key_present:
                key_present.append(_disp)
    lines.append("★核心人物（今天有发言，其每条实质发言都必须在「重要人物观点」节逐条提炼，"
                 "严禁当普通群友过滤；原文已打 ★核心 标记）：%s"
                 % ("、".join(key_present) if key_present else "今日无核心人物发言"))
    lines.append("【对话与链接规则（必须遵守）】① 正文里 @某人 或「你/他/这个说法」等回应，"
                 "表示当条是对上文某人的回复/质疑，须结合紧邻上下文读懂「谁在回应谁、回应什么」，"
                 "与上文一起合并成一条完整对话链总结，写清「谁主张→谁质疑/回应→谁补充」，"
                 "多轮对话逐轮保留，禁止只取其中一条或把回应者的观点安到被回应者头上；"
                 "② 带「↳ 🔗链接解读」的消息，必须按四要素总结（转发人→发布人→内容观点→"
                 "热度→评论观点），不能只写「转发了链接」。")
    if watch_authors:
        lines.append("dtt 监控关注人物（当日事件流里被持续采集/有归属标注，"
                     "其在本频道的发言若出现，同等按重要人物逐条提炼，不得过滤）：%s"
                     % "、".join(watch_authors))
    _hint = subnet_hint_block(items + list(extra_hint_items or []))
    if _hint:
        lines.append(_hint)
    # v1.30.94：话题热度区块——告诉模型「群今天在为什么吵」，
    # 避免「重点」只剩「哪些子网被提到了」这一个维度。
    _heat = _topic_heat_block(items)
    if _heat:
        lines.append(_heat)
    prev_t = None
    for i, (react, t, author, c) in enumerate(items, 1):
        c1 = c.replace("\n", " ").strip()
        if len(c1) > 600:
            c1 = c1[:600] + "…"
        hot = " 🔥%d" % react if react >= 2 else ""
        # 日期跳转标记：昨日报含今晨补录段，防止把跨零点的两件事拼成因果
        if i > 1 and str(t).startswith("次日") and not str(prev_t).startswith("次日"):
            lines.append("    ~~~~ 日期跳转：以下消息发生在**总结日的下一天（今晨至今）**，"
                         "必须标「今晨」，不得当成总结日当天的事件，不得与上文拼接因果 ~~~~")
        # 时间断层标记：防止模型把相隔数小时的两条无关消息拼成因果关系
        if i > 1:
            _gap = _minutes_between(prev_t, t)
            if _gap is not None and _gap >= 60:
                lines.append("    ~~~~ 时间跳转：上一条与本条相隔约 %d 小时 %d 分，"
                             "两者无上下文关系，不得拼接 ~~~~"
                             % (_gap // 60, _gap % 60))
        key_tag = "★核心 " if _is_daily_key(author, cfg) else ""
        disp_author = _display_name(author, cfg)   # 正文作者名：别名映射 + 去装饰
        # v1.30.22：<@数字ID> 换成当日发言者的可读名字，模型才能判断「谁回应谁」
        c1 = _mention_label(c1, author_ids or {})
        # 回复对象标记：正文以 @某人 开头，视为对该人的直接回应
        reply_tag = ""
        _m = re.match(r"^\s*@([\w.|\- ]{2,24})\b", c1)
        if _m:
            reply_tag = " ↳回复%s" % _m.group(1).strip()
        lines.append("%d. [%s] <%s>%s%s%s %s" % (i, t, disp_author, hot, key_tag, reply_tag, c1))
        # v1.30.22：推文链接解读（转发人→发布人→正文→热度→评论），四要素随消息同行
        for ln in _tweet_interpret_lines((link_map or {}).get(i)):
            lines.append(ln)
        prev_t = t
    return "\n".join(lines)


_WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _weekday_cn(day_str):
    try:
        return _WEEKDAY_CN[datetime.datetime.strptime(day_str, "%Y-%m-%d").date().weekday()]
    except Exception:
        return ""


def build_weekly_text_block(channel_name, days):
    """周报输入：按日期分段，每条消息前缀带「月-日 时:分」。
    为什么必须带日期：七天记录混在一起、只留 HH:MM 时，模型分不清「周三说过」
    和「今天说过」，最典型的事故就是把不同日期的事拼成同一天、或拼出因果。
    days = [(day_str, items4), ...]，已按时间正序。"""
    authors, _seen, flat = [], set(), []
    for _ds, items in days:
        flat += items
        for _r, _t, _a, _c in items:
            if _a and _a not in _seen:
                _seen.add(_a)
                authors.append(_a)
    lines = [
        "频道：%s    日期范围：%s ~ %s（共 %d 天、%d 条实质消息；按日期分段，段内按时间顺序；"
        "🔥n 表示该条被表情回应 n 次，热度参考）"
        % (channel_name, days[0][0], days[-1][0], len(days), len(flat)),
        "每条消息前面的方括号是它的**发生日期与北京时间**。任何事实都必须以它所在分段的日期为准："
        "不得把不同日期的事写成同一天，不得因为某一层出现过就把某事件说成「本周持续发酵」。",
        "发言者名单（共 %d 人；引用人名必须原样照抄，不得音译/缩写/改写大小写，"
        "名单外的名字不得作为发言者出现）：%s" % (len(authors), "、".join(authors)),
    ]
    _hint = subnet_hint_block(flat)
    if _hint:
        lines.append(_hint)
    for ds, items in days:
        md = ds[5:]
        lines.append("")
        lines.append("===== %s（%s）%d 条 =====" % (ds, _weekday_cn(ds), len(items)))
        prev_t = None
        for i, (react, t, author, c) in enumerate(items, 1):
            c1 = (c or "").replace("\n", " ").strip()
            if len(c1) > 600:
                c1 = c1[:600] + "…"
            hot = " 🔥%d" % react if react >= 2 else ""
            if i > 1:
                _gap = _minutes_between(prev_t, t)
                if _gap is not None and _gap >= 60:
                    lines.append("    ~~~~ 时间跳转：上一条与本条相隔约 %d 小时 %d 分，"
                                 "两者无上下文关系，不得拼接 ~~~~" % (_gap // 60, _gap % 60))
            lines.append("%d. [%s %s] <%s>%s %s" % (i, md, t, author, hot, c1))
            prev_t = t
    return "\n".join(lines)


def _cap_day_items(items, cap):
    """单日条数超预算时按热度留前 cap 条，然后**按时间还原顺序**。
    不能按热度排序交给模型：时间线被打散后，指代和因果全部失锚。"""
    if cap <= 0 or len(items) <= cap:
        return items
    keep = sorted(items, key=lambda x: -x[0])[:cap]
    keep.sort(key=lambda x: x[1])
    return keep


_SUBNET_KB = None


def _subnet_kb():
    """加载本地子网知识库（subnets.json，由 update_subnets.py 每周更新）。"""
    global _SUBNET_KB
    if _SUBNET_KB is None:
        path = os.path.join(HERE, "subnets.json")
        try:
            with open(path, encoding="utf-8") as f:
                _SUBNET_KB = json.load(f)
        except Exception:
            _SUBNET_KB = {}
    return _SUBNET_KB


def subnet_hint_block(items, limit=45):
    """把当天消息里提到的子网编号，映射成「SNxx 名称：业务」的对照表。
    只喂被提到的编号（不整表塞进去），并明确禁止把业务描述当日新闻写。"""
    kb = _subnet_kb() or {}
    subs = kb.get("subnets") or {}
    dead = kb.get("deregistered") or {}
    if not subs and not dead:
        return ""
    text = " ".join(c for _r, _t, _a, c in items)
    weight = {}
    for m in re.finditer(r"(?i)\bSN\s?(\d{1,3})\b", text):
        n = int(m.group(1)); weight[n] = weight.get(n, 0) + 100
    # 裸数字：只收 1-256（排除价格 61.5、版本 2.0、带单位的 2t 等）
    for m in re.finditer(r"(?<![\d.$])(\d{1,3})(?![\d.%tTkKMm])", text):
        n = int(m.group(1))
        if 1 <= n <= 256:
            weight[n] = weight.get(n, 0) + 1
    # 聊天里只写名字、不写编号的（「Engy」「Lium」），按名字反查编号
    # 注意用**区分大小写**的整词匹配：否则 actual / claims 这类常见英文词会把无关子网带进来
    _NAME_STOP = {"unknown", "deprecated", "none", "null", "root", "actual", "claims", "bittensor"}
    for key, v in subs.items():
        nm = (v.get("name") or "").strip()
        base_nm = re.sub(r"\.(io|ai|studio|com|net|org)$", "", nm).strip()
        if len(base_nm) < 4 or base_nm.lower() in _NAME_STOP:
            continue
        for cand in {base_nm, base_nm.capitalize(), base_nm.upper()}:
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(cand) + r"(?![A-Za-z0-9])", text):
                weight[int(key)] = weight.get(int(key), 0) + 50
                break
    # 显式 SNxx / 名字命中的排前面，裸数字按出现次数补位，避免把无关数字塞进来
    nums = sorted(weight, key=lambda n: -weight[n])[:limit]
    nums.sort()

    lines = []
    for n in nums:
        key = str(n)
        if key in subs:
            v = subs[key]
            biz = v.get("zh") or v.get("desc") or "未知"
            alias = "（旧名 %s）" % "、".join(v["aliases"]) if v.get("aliases") else ""
            lines.append("- SN%d %s%s：%s" % (n, v.get("name") or "未知", alias, biz))
        elif key in dead:
            v = dead[key]
            lines.append("- SN%d 已注销（原 %s）" % (n, v.get("name") or "未知"))
    if not lines:
        return ""
    head = ["【子网对照表（本地知识库，链上身份，校对于 %s）】" % (kb.get("updated_at") or "未知"),
            "它的用途只有两个：把聊天里的「编号 ↔ 名字」对上、知道它大致做什么业务。"
            "**严禁把下面的业务描述当成当日新闻写进日报**；标「未知」的不许补全；"
            "若聊天原文与这里不一致（同一编号被重新注册过），以聊天原文为准，并注明「该编号可能已换项目」。"]
    return "\n".join(head + lines[:limit]) + "\n"


def _minutes_between(t1, t2):
    """把 'HH:MM' 两个时间点换算成分钟差（跨零点返回 None）。"""
    try:
        h1, m1 = [int(x) for x in str(t1).split(":")[:2]]
        h2, m2 = [int(x) for x in str(t2).split(":")[:2]]
        d = (h2 * 60 + m2) - (h1 * 60 + m1)
        return d if d >= 0 else None
    except Exception:
        return None

# ----------------------------------------------------------------------------
# 4) 推送：飞书（带签名）+ Telegram（分片）
# ----------------------------------------------------------------------------
def chunk_text(text, limit):
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for para in text.split("\n"):
        while len(para) > limit:
            if cur:
                chunks.append(cur); cur = ""
            chunks.append(para[:limit]); para = para[limit:]
        if len(cur) + len(para) + 1 > limit:
            if cur:
                chunks.append(cur)
            cur = para
        else:
            cur = (cur + "\n" + para) if cur else para
    if cur:
        chunks.append(cur)
    return chunks

import hmac as _hmac

def feishu_sign(secret):
    # 飞书官方签名算法（与开放平台文档完全一致）：
    #   string_to_sign = timestamp + "\n" + secret
    #   hmac_code = HMAC_SHA256(key=string_to_sign, msg=空串)，再 base64
    timestamp = str(int(time.time()))
    string_to_sign = "%s\n%s" % (timestamp, secret)
    hmac_code = _hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    sign = base64.b64encode(hmac_code).decode("utf-8")
    return timestamp, sign

# ---------------------------------------------------------------------------
# 排版增强：识别「EMOJI 标题行」并加粗（飞书 lark_md / TG Markdown 通用）
# ---------------------------------------------------------------------------
_SECTION_EMOJI = ("🔥", "🔢", "👥", "📊", "📎", "💡", "📌", "⚠️", "✅", "❌", "📝", "📈", "🧭",
                  "💰", "📰", "🗓", "😄", "🗣", "🎲", "🥴", "💬")


def prettify_headers(text):
    """把以板块 emoji 开头的『标题行』加粗，让重点更突出。
    仅当该行较短（像标题而非正文）、且非列表项、且尚未加粗时才加粗，避免误伤。"""
    out = []
    for ln in text.split("\n"):
        s = ln.strip()
        if s.startswith(_SECTION_EMOJI) and not s.startswith(("-", "•", "*")) \
                and not s.startswith("**"):
            rest = s
            for e in _SECTION_EMOJI:
                if rest.startswith(e):
                    rest = rest[len(e):].strip()
                    break
            if 0 < len(rest) <= 30:
                out.append("**" + s + "**")
            else:
                out.append(ln)
        else:
            out.append(ln)
    return "\n".join(out)


# 模型显示名：底部署名要跟着 config 里的 deepseek_model 走，不能写死
_MODEL_LABELS = {
    "kimi-k3": "Kimi K3",
    "kimi-k2": "Kimi K2",
    "kimi-k2-turbo-preview": "Kimi K2",
    "deepseek-chat": "DeepSeek V3",
    "deepseek-reasoner": "DeepSeek R1",
    "deepseek-v4.1-flash": "DeepSeek V4.1",
    "deepseek-v4.1-flash-1017": "DeepSeek V4.1",
    "deepseek-v4-flash-0731": "DeepSeek V4",
    "gpt-4o": "GPT-4o",
    "gpt-4o-mini": "GPT-4o mini",
    "claude-sonnet-4-5": "Claude Sonnet 4.5",
    "glm-4.6": "GLM-4.6",
    "qwen-max": "Qwen Max",
}


def model_label(cfg):
    """返回用于底部署名的模型名（读 config.deepseek_model，未知型号原样显示）。"""
    raw = str((cfg or {}).get("deepseek_model") or "deepseek-chat").strip()
    return _MODEL_LABELS.get(raw.lower(), raw)


def compare_profiles(cfg):
    """对比模式：config.json 里 `compare_profiles` 配了 ≥2 个模型档案时，
    同一天的日报会**分别用每个模型生成、分别推送**，方便一段时间内对比效果。

    每个档案支持的字段（都可选，缺省继承主配置）：
        label        展示名，如 "DeepSeek V4.1"（日报标题与底部署名用）
        base_url     渠道地址（OpenAI 兼容 /v1）
        model        模型名
        api_key      该渠道的 key（留空则复用 deepseek_api_key）
        extra_params 额外请求体（如 {"thinking":{"type":"disabled"}}）
        temperature / max_tokens / timeout

    返回 [(label, 覆盖后的 cfg 副本), ...]；未配置或不足 2 个时返回 []（走原来的单模型流程）。
    """
    profs = [p for p in (cfg.get("compare_profiles") or []) if isinstance(p, dict)]
    out = []
    for i, p in enumerate(profs):
        label = str(p.get("label") or p.get("model") or ("档案%d" % (i + 1))).strip()
        c = dict(cfg)
        if p.get("base_url"):
            c["deepseek_base_url"] = p["base_url"]
        if p.get("model"):
            c["deepseek_model"] = p["model"]
        if p.get("api_key"):
            c["deepseek_api_key"] = p["api_key"]
        if "extra_params" in p:
            c["deepseek_extra_params"] = p["extra_params"]
        for src, dst in (("temperature", "deepseek_temperature"),
                         ("max_tokens", "deepseek_max_tokens"),
                         ("timeout", "deepseek_timeout"),
                         ("reasoning_effort", "deepseek_reasoning_effort"),
                         ("total_budget", "deepseek_total_budget")):
            if src in p:
                c[dst] = p[src]
        out.append((label, c))
    return out if len(out) >= 2 else []


# 子网语境词：纯数字候选里带这些词的，基本可确定是子网编号（无需再花一次 LLM 判定）
_BARE_SN_CTX = re.compile(
    r"(?i)\b(subnet|sn|dereg\w*|buyback|buy backs?|alpha|emission|validator|miner|"
    r"pool|liquidit\w*|revenue|kabal|uninvestable|holdings|register\w*|注销|回购|"
    r"排放|子网|矿工|验证人|持有|创始人|团队|owner)\b")
# 数字后跟单位/月份 → 明确是数量不是编号，连候选都不算
_AFTER_UNIT = re.compile(
    r"(?i)^\s*(m|b|k|t|days?|hours?|tokens?|percent|%|usd|km|kmh|mph|"
    r"january|february|march|april|may|june|july|august|september|october|november|december)\b")


def _name_to_subnet_map():
    """从本地子网知识库构建「子网名/别名 → 编号」映射（用于 engy→SN53 这类名称反查）。"""
    kb = _subnet_kb() or {}
    # 通用词/项目总名不当子网名（root 是质押池非子网；bittensor 是整个项目；
    # actual/claims 等普通英文词也会误命中）——与 subnet_hint_block 的 _NAME_STOP 一致
    stop = {"unknown", "deprecated", "none", "null", "root", "actual", "claims",
            "bittensor", "subnet", "tao", "dtao", "alpha", "compute", "network"}
    mapping = {}
    for k, v in (kb.get("subnets") or {}).items():
        try:
            n = int(k)
        except (TypeError, ValueError):
            continue
        if n == 0:                      # SN0 = Root 池，不是可讨论子网
            continue
        names = {v.get("name") or ""}
        names.update(v.get("aliases") or [])
        for nm in names:
            nm = re.sub(r"\.(io|ai|studio|com|net|org)$", "", (nm or "").strip())
            if len(nm) >= 3 and nm.lower() not in stop:
                mapping.setdefault(nm.lower(), n)
    return mapping


def subnet_mentions(items, min_mentions=1):
    """提取「当日被明确提到的子网」作为日报必须覆盖的锚点（v1.30.21 三层识别）。

    用户硬规则（v1.30.20/21）：凡提到子网的都不能被过滤，哪怕一句也要写清
    「谁对哪个子网什么观点」。三层识别：
      1) **SN 数字**（SNxx / Subnet xx，正文+作者名）→ 无条件算子网编号；
      2) **子网名称**（对照表里 engy/Investing/Ditto/lium.io 及别名，整词匹配）→ 反查编号；
      3) **纯数字** → 只把「在 1-256 且非数量单位」的收作**候选**，
         其中带子网语境词的确定为编号；纯数字且有歧义的，由调用方（`_ensure_subnets_covered`）
         交给 LLM 按语义判定，避免硬规则把「车速 50」误当 SN50 或漏掉真子网。
    返回 {编号: [(作者, 正文片段), ...]}。
    """
    kb = _subnet_kb() or {}
    known = set()
    for k in (kb.get("subnets") or {}):
        try:
            known.add(int(k))
        except (TypeError, ValueError):
            continue
    name_map = _name_to_subnet_map()
    exp = re.compile(r"(?i)\b(?:SN|Subnet)\s*#?\s*(\d{1,3})\b")
    mentions = {}
    for _r, _t, author, c in items:
        ids = set()
        # 1) SN 数字：正文与作者名都算（「Nav | SN23」表明其子网归属）
        for src in (c, author or ""):
            for m in exp.finditer(src):
                n = int(m.group(1))
                if 1 <= n <= 256:
                    ids.add(n)
        # 2) 子网名称：整词匹配（区分大小写，避免 actual/claims 这类普通词误命中）
        body = re.sub(r"https?://\S+", " ", c, flags=re.I)
        body = re.sub(r"<@!?\d+>|<[\w.]+>", " ", body)
        for nm, n in name_map.items():
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(nm) + r"(?![A-Za-z0-9])", c, re.I):
                ids.add(n)
        # 3) 纯数字一律不在此硬收——用户规则：纯数字要靠语义判断是数字还是子网编号。
        #    全部交给 bare_number_candidates() 收集，由 _semantic_bare_subnets() 用 LLM 判定，
        #    避免「root staked tao…0.0015」「reach a $1000…36」这类语境噪音误收成 SN0/SN36。
        for n in ids:
            mentions.setdefault(n, []).append((author, re.sub(r"\s+", " ", c).strip()[:160]))
    return {n: v for n, v in mentions.items() if len(v) >= min_mentions}


def bare_number_candidates(items):
    """收集当日纯数字候选（编号 1-256、非数量单位、尚未被 subnet_mentions 确定收录），
    供 LLM 按语义判定是不是子网编号。每条带原文与发言人以供判断。"""
    known = set()
    kb = _subnet_kb() or {}
    for k in (kb.get("subnets") or {}):
        try:
            known.add(int(k))
        except (TypeError, ValueError):
            continue
    determined = set(subnet_mentions(items))
    cand = {}
    for _r, _t, author, c in items:
        body = re.sub(r"https?://\S+", " ", c, flags=re.I)
        body = re.sub(r"<@!?\d+>|<[\w.]+>", " ", body)
        for m in re.finditer(r"(?<![\w.:/$])(\d{1,3})(?![\w.:%])", body):
            n = int(m.group(1))
            if n in known and n not in determined and not _AFTER_UNIT.match(body[m.end():]):
                cand.setdefault(n, (author, re.sub(r"\s+", " ", c).strip()[:160]))
    return cand


def missing_subnets(digest, mentions):
    """返回日报正文里**完全没出现**（既无 SNxx 也无裸编号）的子网编号列表。"""
    if not digest:
        return sorted(mentions)
    miss = []
    for n in mentions:
        # 显式 SNxx 或裸编号都算覆盖（日报里写「SN88」或「88」均可）
        if re.search(r"\bSN\s*#?\s*%d\b|\b%d\b" % (n, n), digest, re.I):
            continue
        miss.append(n)
    return sorted(miss)


def _semantic_bare_subnets(cfg, items, tag=""):
    """用 LLM 按语义判定纯数字候选里哪些真是子网编号（v1.30.21）。

    用户规则：SN 数字肯定是子网编号；纯数字要靠语义判断是数字还是子网；
    子网名称（engy=SN53）也算。这里只处理前两类都判定不了、有歧义的纯数字：
    把每个候选编号连同原文交给模型，问它「这里的数字指的是子网编号，还是价格/数量/时间/车速等」。
    返回 {编号: [(作者, 原文), ...]}（仅模型判定为子网编号的）。
    """
    cand = bare_number_candidates(items)
    if not cand:
        return {}
    lines = []
    for n, (author, body) in sorted(cand.items()):
        lines.append("- 数字 %d ｜ <%s> %s" % (n, author, body))
    prompt = (
        "判断下面每条消息里的数字，是不是在说 Bittensor 的**子网编号**（SN号）。\n"
        "判定标准：① 主语是子网、在讨论子网的团队/回购/注销/矿工/价格/排放等 → 是子网编号；"
        "② 价格（0.1 美元）、数量（25M tokens）、时间（12月15日）、车速（50 km/h）、"
        "金额、百分比、人数等 → 不是子网编号。\n"
        "只输出你判定为**子网编号**的数字，每行一个，格式 `- 数字N`，例如 `- 数字88`。"
        "一条都不算就输出 `无`。不要解释。\n"
    )
    # v1.30.91 修：这里原来写成 call_llm(cfg, "", ...)——user 消息传空串，
    # kimi 直接 400「the message with role 'user' must not be empty」，
    # 于是 `_semantic_bare_subnets` 每次都失败、被 try 吞掉，只留一行日志：
    # 「纯数字语义判定失败（跳过这些候选）」。后果是所有「群里只说数字『88』」
    # 的子网永远进不了覆盖校验，等于这条功能从上线起就没生效过。
    # 现在候选清单放 user 消息，规则放 system 消息，两边都不为空。
    user_msg = "——候选——\n%s\n——结束——" % "\n".join(lines)
    try:
        out = call_llm(cfg, user_msg, system_prompt=prompt, tries=2).strip()
    except Exception as e:
        log("%s纯数字语义判定失败（跳过这些候选）：%s" % (tag, e))
        return {}
    picked = {int(m.group(1)) for m in re.finditer(r"-\s*数字\s*(\d{1,3})", out)}
    picked &= set(cand)
    if picked:
        log("%s纯数字语义判定：候选 %d 个，判定为子网 %s"
            % (tag, len(cand), "、".join("SN%d" % n for n in sorted(picked))))
    return {n: [cand[n]] for n in picked}


def _detect_shared_source(miss, mentions):
    """找出「多个缺失子网来自同一条原文」的情况，生成提示词（v1.30.94）。

    事故背景：12-30 群里 fivebytes 发了一张 15 行的 owner-side dumps 表，
    表里 7 个子网都没进日报。补写环节按「每个子网一条」硬性要求生成，
    于是得到 7 条一模一样的「fivebytes 将 SNxx 列入其…链上数据表」，
    占掉约 300 字，而表末真正的干货（38.4k TAO 退出、229,157 TAO 被抽干）
    一个字都没进来。

    做法：把每个缺失子网的候选原文按规范化文本分组，同组 ≥2 个子网即视为「同源」，
    生成一段明确提示交给模型合并。这只是**提示**（不改判定），合并不合并由模型决定，
    但代码里后面还有 `_merge_similar_patch_lines()` 做确定性兜底。
    """
    from collections import defaultdict
    groups = defaultdict(list)
    for n in miss:
        for author, body in (mentions.get(n) or [])[:3]:
            key = re.sub(r"\s+", " ", re.sub(r"(?i)\bSN\s?\d{1,3}\b|\b\d{1,3}\b", "#", body or ""))[:120]
            if key:
                groups[key].append(n)
    shared = [sorted(set(v)) for v in groups.values() if len(set(v)) >= 2]
    if not shared:
        return ""
    parts = ["\n【同源提示】以下子网来自**同一份原文/同一张表**，必须合并成一条，不要逐条重复："]
    for g in sorted(shared, key=lambda x: -len(x))[:5]:
        parts.append("- " + "、".join("SN%d" % n for n in g) + "（同一条原文覆盖）")
    return "\n".join(parts) + "\n"


def _merge_similar_patch_lines(patch_lines, log=None):
    """确定性兜底：把补写结果里「去掉编号后几乎一样」的条目合并成一条（v1.30.94）。

    为什么必须有代码兜底：提示词要求「同源就合并」，但模型经常照旧逐条输出
    （12-30 实测就是这么产生 7 条复读的）。这里用「去编号归一化后前 N 字相同」
    判定同构，把编号并到一条里，正文只保留一份。

    保守原则：**只合并编号行，不改写正文措辞**；合并后编号用 `/` 连接，
    正文取最长的那条（信息量最大），其余丢弃。这样即使误合并，读者仍能看到全部编号，
    不会丢覆盖。
    """
    log = log or (lambda s: None)
    try:
        groups, order = {}, []
        for ln in patch_lines:
            norm = re.sub(r"(?i)\bSN\s?#?\s*\d{1,3}\b", "", ln)
            norm = re.sub(r"[\d,，、/\s]+", "", norm)[:60]
            if not norm:
                order.append((ln, ln))
                continue
            if norm not in groups:
                groups[norm] = []
                order.append((norm, ln))
            groups[norm].append(ln)
        out = []
        for key, first in order:
            if key == first:                     # 无法归一的条目原样保留
                out.append(first)
                continue
            grp = groups.get(key) or [first]
            if len(grp) <= 1:
                out.append(grp[0])
                continue
            nums = []
            for g in grp:
                for m in re.finditer(r"(?i)\bSN\s?#?\s*(\d{1,3})\b", g):
                    v = int(m.group(1))
                    if v not in nums:
                        nums.append(v)
            body = max(grp, key=lambda x: _nchars(x))
            if nums:
                # 把所有编号并进同一条的**前缀**，并统一写成 `SN35/49/76` 这种形式；
                # 正文里残留的裸编号（原句「将 SN101 列入…」那种）统一去掉，
                # 否则会出现「**SN35/49/76/92/101**：…将 SN101 列入…」这种自相矛盾的句子。
                tag_new = "**SN%s**" % "/".join(str(n) for n in nums)
                body2 = re.sub(r"(?i)\*\*SN\s?#?\s*\d{1,3}(\s*/\s*\d{1,3})*\*\*", tag_new, body, count=1)
                if body2 == body:      # 没匹配到前缀样式，退到只替换第一个编号
                    body2 = re.sub(r"(?i)\bSN\s?#?\s*\d{1,3}\b", "该子网", body, count=1)
                # 正文里再出现的裸编号（不在前缀里的）统一改成「这几个子网」
                head, sep, tail = body2.partition("：")
                tail = re.sub(r"(?i)\bSN\s?#?\s*\d{1,3}\b", "该子网", tail)
                tail = re.sub(r"\s{2,}", " ", tail)
                body = head + sep + tail
            out.append(body)
        n_merged = len(patch_lines) - len(out)
        if n_merged > 0:
            log("子网补写同构合并：%d → %d 条（去掉编号后文本相同的邻条并成一条）"
                % (len(patch_lines), len(out)))
        return out
    except Exception:
        return patch_lines


def _ensure_subnets_covered(cfg, text_block, digest, mentions, tag="", items=None):
    """校验日报是否覆盖了当日被明确提到的子网；缺失的用严格指令补写「谁对哪个子网什么观点」。

    v1.30.20：压缩轮可能把只有一句话的子网线索砍掉（88/118/51 都遇到过）。
    v1.30.21：若传入 items，先用 LLM 语义判定纯数字候选（SN 数字/名称已由 subnet_mentions 确定），
    把判定为子网的纯数字并入锚点再校验。补写只增不删，且不移除已有内容。
    """
    if items:
        sem = _semantic_bare_subnets(cfg, items, tag=tag)
        if sem:
            merged = dict(mentions)
            for n, v in sem.items():
                merged.setdefault(n, []).extend(v)
            mentions = merged
    if not mentions:
        return digest, False
    miss = missing_subnets(digest, mentions)
    if not miss:
        return digest, False
    log("%s子网覆盖校验：日报缺失 %d 个子网（%s），补写「谁对哪个子网什么观点」"
        % (tag, len(miss), "、".join("SN%d" % n for n in miss)))
    lines = []
    for n in miss:
        for author, body in mentions[n][:3]:      # 每个子网最多给 3 条原文，控制成本
            lines.append("- [SN%d] <%s> %s" % (n, author, body))
    # v1.30.94：把「同源原文」显式标出来，从源头阻止逐行拆表。
    # 事故（12-30）：fivebytes 发了一张 15 行的 owner-side dumps 表，表里 7 个子网
    # 都没进日报，补写环节就把「表格每一行」当成「每个子网各有一条独立消息」，
    # 生成 7 条一模一样的「fivebytes 将 SNxx 列入其…链上数据表」。占掉约 300 字，
    # 而那张表末尾真正的干货（Covenant 退出 38.4k TAO、漏洞抽干 229,157 TAO）
    # 一个字都没进来。根因是补写指令把「子网覆盖」当成了必须逐条填满的清单。
    _same_src = _detect_shared_source(miss, mentions)
    patch_prompt = (
        "你在补写一份当天聊天日报。以下子网当天在群里被明确提到，但当前日报**完全没有体现**。\n"
        "请补写要点，格式：`- 📌 **SN编号**：<谁>对<该子网>表达了什么观点/提到什么事实>`。\n"
        "硬性要求：\n"
        "① **优先写观点与事实，不要为了覆盖而凑数**。如果两个以上子网来自**同一份清单/表格/排行**"
        "（下面会明确标出「同源」），**必须合并成一条**，写成"
        "`- 📌 **SN35/49/76/92**：fivebytes 的 owner-side dumps 表把这几家列为…（表里的实际口径与关键数字）`，"
        "**严禁一行一个子网地重复同一句话**——那是零信息复读。\n"
        "② 必须写清发言人和该子网，观点按原文、不得脑补。\n"
        "③ 原文只是随口一句也要如实写出那句话本身（如「某某提到 SN2」），**禁止写「未展开说明具体含义」"
        "「原文未说明」「不展开」这类空转元说明——那等于什么都没说，是废话**。\n"
        "④ 若某子网原文实在无法提炼出任何观点或事实（比如只是被顺带列在表格里、"
        "且同表其他子网已合并写过），**该子网就不单独输出条目**（宁缺勿凑，合并条里带上编号即可）。\n"
        "⑤ 只输出补写的条目（以 - 开头），不要标题、不要解释、不要重复日报里已有的子网。\n"
        "\n——缺失子网的当日原文——\n%s\n——原文结束——\n%s"
        % ("\n".join(lines), _same_src)
    )
    try:
        patch = call_llm(cfg, text_block, system_prompt=patch_prompt, tries=2).strip()
    except Exception as e:
        log("%s子网覆盖补写失败（保留原日报）：%s" % (tag, e))
        return digest, False
    if not patch:
        return digest, False
    # 只保留以 - 开头的条目行，剔除「未展开说明具体含义」这类空转元说明（词不达意/废话）
    _META_NOISE = re.compile(
        r"(?i)未展开说明|未做说明|原文未说明|不展开|没有展开|未详述|"
        r"随口提到|顺口提到|顺带提到|只是提到|仅仅提到|随口一提|随口一句|"
        r"玩笑话题|玩笑中|生活琐事|闲聊中|调侃中|话题中称")
    patch_lines = [ln.strip() for ln in patch.split("\n")
                   if ln.strip().startswith("-") and not _META_NOISE.search(ln)]
    # v1.30.94：确定性兜底——模型常不听话照旧逐条输出，这里把「去掉编号后文本相同」
    # 的条并成一条。12-30 的 7 条「fivebytes 将 SNxx 列入…表」就是这么做出来的。
    patch_lines = _merge_similar_patch_lines(patch_lines, log=lambda m: log(tag + m))
    patch_text = "\n".join(patch_lines)
    still = missing_subnets(patch_text, {n: mentions[n] for n in miss})
    if still:
        log("%s子网覆盖补写仍缺 %s，放弃机械补回（保留原日报）" % (tag, still))
        return digest, False
    # 插到「其他细节」小节末尾；没有该小节就新建在「一句话总结」之前
    dlines = digest.split("\n")
    idx = next((i for i, l in enumerate(dlines) if "其他细节" in l), None)
    if idx is None:
        idx = next((i for i, l in enumerate(dlines) if "一句话总结" in l), None)
        if idx is None:
            return digest, False
        dlines.insert(idx, "**📎 其他细节**")
        idx = idx
    # 找到该小节最后一条非空行插入到其后
    ins = idx + 1
    while ins < len(dlines) and dlines[ins].strip() and "一句话总结" not in dlines[ins]:
        ins += 1
    for j, ln in enumerate(patch_lines):
        dlines.insert(ins + j, ln)
    log("%s子网覆盖补写完成：补入 %d 条" % (tag, len(patch_lines)))
    return "\n".join(dlines), True


def _audit_fabricated_numbers(digest, items, tag=""):
    """查出成稿里「原文根本没有」的大额数字——编数比漏数严重得多（v1.30.94）。

    事故背景（12-30 重生成）：原文出现了三个不同口径的损失数字
    ——`~220,000 Tao stolen?`（带问号的猜测）、`151,000 TAO being stolen`
    （某人的说法）、表格 `229,157 TAO drained`（链上口径）。
    模型既没选其中一个，也没并列三个口径，而是**写出了一个原文不存在的
    「约 159,000 TAO」**——把 151,000 和 220,000 平均了一下。

    这种错误最危险：形态上像精确数据、读者会直接采信，但链上查不到。
    用户定的规则是「事实优先、不编造、区分事实与推测」，所以这里必须硬拦。

    做法：抽出成稿里所有 >=1万 的数字，逐个回原文查（允许千分位/空格差异），
    查不到就返回清单；调用方据此在日志里明确告警。
    只告警不自动删——因为也可能是「多个口径相加/相减」得出的正确汇总值，
    由人判断；但绝不允许它静默通过。
    """
    try:
        if not digest or not items:
            return []
        src = " ".join((c or "") for _r, _t, _a, c in items)
        src_flat = re.sub(r"[,\s，]", "", src)
        # 推文热度（浏览/评论/赞/转发）不是业务数字。这类数字来自 link_map 的推文解读，
        # 不在 items 原文里，直接比对会把「浏览 55992」误判成「编造数字」——
        # 12-31 实测 55992/27258 全被误报。做法：成稿里处在热度标签相邻位置的数字跳过。
        _heat_spans = []
        for m in re.finditer(r"(?:浏览|评论|赞|转发|引用|收藏)\s*[:：]?\s*(\d{1,3}(?:,\d{3})+|\d{3,})", digest):
            _heat_spans.append((m.start(1), m.end(1)))
        # 把原文里的 k/K 简写展开成完整数字（159k → 159000、7.4M → 7400000）。
        # 群里极常用 `159k tao lost`、`500k alfa` 这种写法，不展开就会把
        # 正确的引用误判成「编造数字」——12-31 实测 100,000/500,000/135,000
        # 全被误报，原因就是原文写的是 100k / 500k / 135K。
        def _expand_abbrev(t):
            def rep(m):
                try:
                    v = float(m.group(1))
                except (TypeError, ValueError):
                    return m.group(0)
                mult = 1000 if (m.group(2) or "").lower() == "k" else 1000000
                return " %d " % int(v * mult)
            return re.sub(r"(?<![\w.])(\d+(?:\.\d+)?)\s*([kKmM])(?![a-zA-Z])", rep, t)
        src_flat_abbr = re.sub(r"[,\s，]", "", _expand_abbrev(src))
        bad = []
        for m in re.finditer(r"(\d{1,3}(?:,\d{3})+|\d{4,})", digest):
            raw = m.group(1)
            # 热度数字（浏览/评论/赞/转发后面那个数）直接跳过
            if any(s <= m.start() < e for s, e in _heat_spans):
                continue
            num = int(raw.replace(",", ""))
            if num < 10000 or num >= 10 ** 13:
                continue
            if 7_000_000 <= num <= 12_000_000:      # 区块高度
                continue
            if str(num) in src_flat or str(num) in src_flat_abbr:
                continue
            # 「万/亿」折算只在**原文确实用了万/亿单位**时才允许放行。
            # 第一版无条件按 num/10000 去找子串，结果 159,000 → 15.9 凑巧命中
            # 原文别处的 "151" 之类片段，把真正的编造数字放过去了（12-31 实测）。
            ok = False
            for unit, div in (("万", 10000.0), ("亿", 100000000.0)):
                if unit not in src:
                    continue
                f = num / div
                if ("%.2f%s" % (f, unit)) in src or ("%.1f%s" % (f, unit)) in src \
                        or ("%.0f%s" % (f, unit)) in src:
                    ok = True
                    break
            if not ok:
                bad.append((num, raw))
        if not bad:
            return []
        log("%s🚨 疑似编造数字：成稿出现原文没有的大额数字 %s"
            % (tag, "、".join("{:,}".format(n) for n, _r in bad[:6])))
        return [n for n, _r in bad]
    except Exception:
        return []


def _fix_fabricated_numbers(cfg, digest, items, tag=""):
    """把成稿里「原文没有的大额数字」修掉（v1.30.94）。

    为什么必须自动修、不能只告警：用户规则第一条是「事实优先、不编造」。
    12-31 实测成稿出现「BSCN 报道 195,014 TAO」——而原文只有一条 BSCNews 的
    推文链接，根本没有任何 195,014 这个数。这种错误形态上像精确数据，
    读者会直接采信，比漏报严重得多，不能靠人工事后再发现。

    策略分两级，优先用不花钱的：
      ① 如果这个数字其实是**推文热度**（浏览/赞/转发）被误搬进正文 → 直接剥掉；
      ② 否则让模型做一次**只改数字、不改事实**的定向修正，把查无实据的数字
         替换成原文实际出现的口径，或删掉该数字。
    失败一律回退原稿（宁可留着告警日志，也不能把正文改坏）。
    """
    bad = _audit_fabricated_numbers(digest, items, tag=tag)
    if not bad:
        return digest, []
    try:
        src = "\n".join((c or "")[:400] for _r, _t, _a, c in items)
        fix_prompt = (
            "你在做一次**只改数字**的定点修正。下面这份日报里有几个数字在原始聊天记录中查无实据"
            "（它们可能是模型把浏览数/推文ID搬到正文，或者自己折算出来的）。\n"
            "需要修正的数字：%s\n"
            "硬性要求：\n"
            "① **只动这些数字所在的那一处表述**，其余文字一字不改，不要重写、不要增删条目；\n"
            "② 修正方式优先级：删掉这个数字（以及它连带的无据表述）> 换成原始记录里真实出现过的口径"
            "（并在前面写清是谁说的）；\n"
            "③ **绝对不许编一个新数字来替换**；宁可删掉也不许猜；\n"
            "④ 输出修正后的**完整日报**（不要只输出改动片段，不要输出解释）。\n"
            "——原始聊天记录（节选）——\n%s\n——记录结束——\n"
            % ("、".join("{:,}".format(n) for n in bad[:8]), src[:12000])
        )
        fixed = sanitize_digest(call_llm(cfg, digest, system_prompt=fix_prompt, tries=1) or "")
        if not fixed or not _looks_like_daily_body(fixed):
            log("%s数字修正稿未过正文闸门，保留原稿（仅日志告警）" % tag)
            return digest, bad
        # 修正稿不能再缩水太多，也不能冒出新的无据数字
        if _nchars(fixed) < _nchars(digest) * 0.85:
            log("%s数字修正稿缩水过多（%d → %d），保留原稿" % (tag, _nchars(digest), _nchars(fixed)))
            return digest, bad
        left = _audit_fabricated_numbers(fixed, items, tag="")
        if len(left) < len(bad):
            log("%s✅ 数字修正：无据数字 %d → %d 个（%s）"
                % (tag, len(bad), len(left),
                   "、".join("{:,}".format(n) for n in bad) if not left
                   else "仍剩 " + "、".join("{:,}".format(n) for n in left[:4])))
            return fixed, left
        log("%s数字修正无效（仍是 %d 个无据数字），保留原稿" % (tag, len(left)))
        return digest, bad
    except Exception as e:
        log("%s数字修正失败（保留原稿）：%s" % (tag, e))
        return digest, bad


def _audit_key_numbers(digest, items, tag=""):
    """核对「当天最硬的大额数字」有没有进日报，缺失就告警（v1.30.94）。

    事故背景（12-30）：fivebytes 那张表末尾明写
    `Exploit: Dec 30 PQ hack, 229,157 TAO drained, ~91k recovered`，
    当天 131 条消息都在讨论这件事，结果日报里 `229,157`、`91k` 一次都没出现。
    数字是整个事件最不可替代的部分——少一个子网名还能靠读者自己查，
    少掉损失量级，整篇报告的判断都会失真。

    做法：从原始消息里抽「大额数字」（TAO 数量 ≥1万、美元金额 ≥100万、带千分位的 4 位以上数字），
    逐个检查是否出现在成稿里（允许千分位/空格/万·亿折算的口径差异）。
    只告警、不改稿、不阻断推送——因为数字可能确实不是当天重点，
    由人决定要不要 /retry。这样至少「静默丢失」变成「日志可见」。
    """
    try:
        if not digest or not items:
            return []
        # 收集原始消息里的候选大额数字（不看成稿，先看原文说了什么）
        cand = {}
        for _r, _t, _a, c in items:
            body = c or ""
            # 先剥掉所有 URL 与 Discord ID / 推文 ID——那串 19 位数字会被误当成「大额数字」，
            # 第一版就是这么把 82 条推文 ID 全报成「未覆盖的关键数字」的（纯噪声告警）。
            body = re.sub(r"https?://\S+", " ", body)
            body = re.sub(r"<[@#!&]?\d{5,}>", " ", body)
            for m in re.finditer(r"(\d{1,3}(?:,\d{3})+|\d{4,})(?:\s*(?:TAO|tao|α|alpha))?", body):
                raw = m.group(1)
                num = int(raw.replace(",", ""))
                # 业务量级上限：Bittensor 单笔/单日相关数字不会到万亿级，
                # 超过 1e13 的几乎都是 ID/哈希片段（推文 ID 约 1e18），直接跳过。
                if num >= 10 ** 13:
                    continue
                # 区块高度（当前主网约 9.8e6，长期在 7e6~1.2e7 区间）不是「业务数字」，
                # 报它没有意义——第一版把十几个 9,833,xxx 块高全列为「未覆盖」，
                # 会把真正该看的 229,157 淹没在噪声里。
                if 7_000_000 <= num <= 12_000_000:
                    continue
                # 只要「大额」：>=1万；或带千分位且 >=1000（如 7,871 / 229,157）
                if num < 10000 and ("," not in raw or num < 1000):
                    continue
                if num in cand:
                    continue
                cand[num] = raw
        if not cand:
            return []
        # 成稿里出现过就算覆盖（兼容千分位与「万/亿」折算）
        flat = re.sub(r"[,\s，]", "", digest)
        missing = []
        for num, raw in cand.items():
            if str(num) in flat:
                continue
            # 折算口径：22.92 万 / 1.72 亿
            if num >= 10000:
                wan = num / 10000.0
                for pat in ("%.2f万" % wan, "%.1f万" % wan, "%.0f万" % wan):
                    if pat in digest:
                        break
                else:
                    missing.append((num, raw))
            else:
                missing.append((num, raw))
        if not missing:
            return []
        missing.sort(key=lambda x: -x[0])
        top = missing[:8]
        log("%s⚠️ 大额数字核对：原文有 %d 个关键数字未在成稿出现，例如 %s"
            % (tag, len(missing),
               "、".join("%s(%s)" % (fmt, raw) for fmt, raw in
                        [("{:,}".format(n), r) for n, r in top])))
        return [n for n, _r in missing]
    except Exception:
        return []


def generate_digest(cfg_i, text_block, system_prompt, items, tag=""):
    """一次完整成稿：生成 -> 结构清洗 -> 校对轮 -> 子网覆盖 -> 压缩 -> 归属兜底清洗。"""
    digest = sanitize_digest(call_deepseek(cfg_i, text_block, system_prompt=system_prompt))
    if not _looks_like_daily_body(digest):
        log("%s正文闸门：生成结果像元说明/残篇（%d 字），用严格指令重试一次…"
            % (tag, len(re.sub(r"\s", "", digest or ""))))
        digest = sanitize_digest(call_deepseek(
            cfg_i, text_block, system_prompt=_retry_generation_prompt(system_prompt)))
        if not _looks_like_daily_body(digest):
            raise RuntimeError("%s模型连续两次未输出完整日报正文，拒绝推送" % tag)
    digest = polish_digest(cfg_i, text_block, digest)
    digest, _ = stance_attribution_verify(cfg_i, text_block, digest, tag=tag)  # v1.30.57 立场归属专项核查
    polished = digest                       # 完整稿备份（已过立场核查）：裁剪若把板块剪没，回退到这里
    digest = compress_digest(cfg_i, digest, 0, digest_limit(cfg_i))
    digest = strip_report_meta(digest)
    if _is_meta_review(digest):
        log("%s压缩后输出的是核对说明/元说明（非日报正文），回退到未裁剪完整稿" % tag)
        digest = polished
    if not _looks_like_daily_body(digest):
        # v1.30.22：偶发——初稿异常长（链接四要素全展开）时机械裁剪会把板块标题剪掉，
        # 闸门误判为残篇。用户规则「关键信息不漏 > 字数上限」，宁可回退到未裁剪的完整稿
        # （可能略超字数），也绝不因裁剪残篇而拒绝推送、整期无日报。
        if _looks_like_daily_body(polished):
            log("%s压缩/裁剪后正文闸门未过，回退到未裁剪完整稿（%d 字，宁超字数不漏内容）"
                % (tag, len(re.sub(r"\s", "", polished))))
            digest = polished
        else:
            raise RuntimeError("%s压缩后正文闸门：结果像元说明/残篇，拒绝推送" % tag)
    # v1.30.20：压缩轮会把「只有一句话」的子网线索当弱信号砍掉，
    # 成稿最后一步做确定性覆盖兜底——每个被提到的子网都要有「谁对哪个子网什么观点」。
    mentions = subnet_mentions(items)
    digest, _ = _ensure_subnets_covered(cfg_i, text_block, digest, mentions, tag=tag, items=items)
    digest, _ = scrub_unsupported_links(digest, items)
    # v1.30.90：压缩发生在「子网覆盖补写」之前，所以补写进来的条目会绕过字数上限。
    # 12-29 实测：压缩+机械裁剪已收到 1597 字（上限 1696），补写 9 条子网后又涨回 2377 字，
    # 而压缩闸门早已过去，没有任何一步再兜住。这里补最后一道确定性裁剪——
    # 仍按重要性排序，且**带 SN 编号的独苗条目依旧不删**（用户硬规则优先于字数）：
    # 补写进来的都是编号条目，被删掉的一定是低价值的无编号条目。
    #
    # 位置说明：必须放在 finalize_daily_digest **之前**。finalize 负责补回缺失板块标题、
    # 去重、删空板块，是「结构收尾」；裁剪放在它后面会把刚补好的结构再动一遍，
    # 而且会让只测初稿闸门的测试（mock 掉 finalize）意外被裁剪改写。
    _lim_final = digest_limit(cfg_i)
    _n_final = len(re.sub(r"\s", "", digest or ""))
    if _n_final > _lim_final:
        _before = _n_final
        _trimmed = trim_to_limit(digest, _lim_final, log_fn=log)
        if _looks_like_daily_body(_trimmed):
            digest = _trimmed
            log("%s子网补写后收尾裁剪：%d → %d 字（按重要性排序，SN 编号条目不删）"
                % (tag, _before, len(re.sub(r"\s", "", digest))))
        else:
            log("%s子网补写后收尾裁剪会破坏正文结构（%d 字），保留完整稿"
                % (tag, len(re.sub(r"\s", "", _trimmed or ""))))
    digest = finalize_daily_digest(digest, log=globals().get("log", print))
    # v1.30.94：数字闸门——先**自动修**掉「原文没有的大额数字」（编造），再核对漏报。
    # 编造必须修掉而不只是告警：用户规则第一条是「事实优先、不编造」，
    # 「BSCN 报道 195,014 TAO」这种查无实据的数字形态上像精确数据、读者会直接采信。
    digest, _left = _fix_fabricated_numbers(cfg_i, digest, items, tag=tag)
    _audit_key_numbers(digest, items, tag=tag)
    n = len(re.sub(r"\s", "", digest or ""))
    _lim = digest_limit(cfg_i)
    if n > _lim:
        log("%s⚠️ 篇幅偏长：%d 字（软上限 %d，信息多为先、适当放宽）" % (tag, n, _lim))
    else:
        log("%s篇幅：%d 字（软上限 %d，不设下限）" % (tag, n, _lim))
    return digest


def push_feishu(cfg, title, digest, range_text=None):
    """推送飞书。range_text：显式指定头部覆盖范围（社区/TG群日报传自身取数边界）。

    v1.30.1：只有 DC 日报标题才允许从 _digest_state.json 读范围；其它带日期的
    「日报」标题（社区/TG群/Gamma）此前会误读 DC 日报的 10:44 边界。
    """
    url = cfg.get("feishu_webhook_url")
    if not url:
        log("未配置 feishu_webhook_url，跳过飞书推送")
        return
    secret = cfg.get("feishu_secret", "")
    # 手机端：wide_screen_mode 铺满屏宽；板块标题加粗，重点更突出
    mr = re.search(r"(\d{4}-\d{2}-\d{2})\s*[~～]\s*(\d{4}-\d{2}-\d{2})", title)
    if mr:  # 周报：日期行显示整段范围
        day = "%s~%s" % (mr.group(1), mr.group(2))
    else:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", title)
        day = m.group(1) if m else ""
    kind = ("周报" if "周报" in title else ("专题" if "专题" in title
            else ("水聊" if "水聊" in title else "日报")))
    body = prettify_headers(mark_changes_feishu(digest))
    # 正文顶部放「加粗标题 + 日期行」，与正文合并进同一个文本块（不加分隔线），
    # 这样在飞书手机端长按复制时，标题+日期+正文会被一并选中，日报才有完整意义
    title_line = "**%s**" % title
    label = model_label(cfg)
    if kind == "日报":
        # 日报顶部显示真实覆盖范围（到分钟，省空间），如「11-05 00:00 → 11-06 07:10」
        # 显式 range_text 优先；否则仅 DC 日报（标题含 DTAO price-talk 日报）才去查
        # _digest_state.json，避免社区/TG群/Gamma 等复用推送层时串到 DC 的边界。
        rng = range_text if range_text is not None else (
            _day_range_text(cfg, title) if _is_dc_daily_title(title) else None)
        date_line = "📅 %s · 🤖 %s 生成" % (rng or day, label)
    else:
        # 周报/专题：标题本身已是范围或多日汇总，维持日期显示
        date_line = ("📅 %s · 🤖 %s 生成" % (day, label)) if day else ("🤖 %s 生成" % label)
    # 标题、日期、正文合为一个 lark_md 块（以空行分隔，不用 hr），保证整段可复制
    combined = "%s\n%s\n\n%s" % (title_line, date_line, body)
    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content": combined}},
        {"tag": "hr"},
        {"tag": "note", "content": "DTAO price-talk %s · 由 %s 生成" % (kind, label)},
    ]
    card = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
            "elements": elements,
        },
    }
    if secret:
        ts, sign = feishu_sign(secret)
        card["timestamp"] = ts
        card["sign"] = sign
    _post_json(url, card)
    log("飞书推送完成")

# 红色标注：飞书 lark_md 支持 <font color='red'>，TG 旧版 Markdown 完全不支持给文字上色。
# 所以同一条稿子要分两条通道处理：飞书原样保留（真红字），
# TG 降级成「🔴涨 / 🟢跌 / ⚪中性 + 粗体」——用 emoji 自带的颜色绕过 TG 不能上色的限制，
# 比原来的 ▲/▼ 更醒目，且不受客户端深浅主题影响。两边都能一眼看出「哪里变了」，
# 而不是 TG 侧露出一坨 HTML 标签。
_RED_RE = re.compile(r"<font\s+color=[\"']?red[\"']?\s*>(.*?)</font>", re.I | re.S)


def mark_changes_feishu(text):
    """飞书通道：把变化值包成 <font color='red'>，已是红色的不重复包。"""
    if not text:
        return text
    # 模型有时用自己的写法，统一规范成 lark_md 认可的引号形式
    return re.sub(r"<font\s+color=[\"']?(?:red|#?f{0,1}f0000)[\"']?\s*>",
                  "<font color='red'>", text, flags=re.I)


def mark_changes_tg(text):
    """TG 通道：红色标签降级成「彩色圆点 + 新值」粗体，并去掉 HTML 残渣。

    TG 旧版 Markdown 里没有颜色，硬塞 <font> 会原样显示成文字；
    用 emoji 色块替代颜色语义（🔴 涨 / 🟢 跌 / ⚪ 中性，国内涨红跌绿习惯），
    配合粗体足够醒目。emoji 是普通 Unicode 字符，不受客户端深浅主题影响，
    也不会被 _tg_md 的转义规则破坏。
    """
    if not text:
        return text

    def _sub(m):
        inner = m.group(1).strip()
        # 无数字的标红（最新资讯 📰 条目、图例「红色加粗」）不是数值变化：
        # 降级成纯加粗即可。绝不能按 +/- 加色块——否则事件日期里的
        # "-"（如 11-18）会被误判成 🟢 下跌，语义全错。
        has_number = bool(re.search(r"\d", inner))
        if "📰" in inner or not has_number:
            return inner if "**" in inner else "**%s**" % inner
        dot = "🔴" if "+" in inner else ("🟢" if "-" in inner or "−" in inner else "⚪")
        return "**%s %s**" % (dot, inner)

    out = _RED_RE.sub(_sub, text)
    # 清掉任何漏网的 font 标签，避免 TG 侧露出 HTML
    out = re.sub(r"</?font[^>]*>", "", out, flags=re.I)
    return out


def _tg_md(s):
    # 把飞书 lark_md 的 **加粗** 转成 Telegram 旧版 Markdown 的 *加粗*，
    # 并转义会破坏解析的字符（保留 * 用于加粗）
    s = re.sub(r"\*\*(.+?)\*\*", r"*\1*", s)
    s = s.replace("\\", "\\\\").replace("`", "\\`").replace("_", "\\_")
    return s

def push_telegram(cfg, title, digest, range_text=None):
    """推送 TG。range_text 语义同 push_feishu（v1.30.1）。"""
    token = cfg.get("telegram_bot_token")
    chat_id = cfg.get("telegram_chat_id")
    if not token or not chat_id:
        log("未配置 telegram bot/chat_id，跳过 TG 推送")
        return
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    # TG 仅支持基础 Markdown：板块标题加粗 + 上下分隔线框，提升可读性
    body = _tg_md(prettify_headers(mark_changes_tg(digest)))
    sep = "────────────"
    t = _tg_md(title)
    kind = ("周报" if "周报" in title else ("专题" if "专题" in title
            else ("水聊" if "水聊" in title else "日报")))
    hdr = "*%s*" % t
    if kind == "日报":
        rng = range_text if range_text is not None else (
            _day_range_text(cfg, title) if _is_dc_daily_title(title) else None)
        if rng:
            hdr += "\n📅 " + rng
    full = "%s\n%s\n\n%s\n\n%s\n🤖 由 %s 生成 · DTAO price-talk %s" % (
        hdr, sep, body, sep, model_label(cfg), kind)
    for i, part in enumerate(chunk_text(full, 3900), 1):
        payload = {"chat_id": chat_id, "text": part,
                   "parse_mode": "Markdown", "disable_web_page_preview": True}
        try:
            _post_json(url, payload)
        except Exception as e:
            # Markdown 解析失败兜底：纯文本重发，保证不丢消息
            _post_json(url, {"chat_id": chat_id, "text": part, "disable_web_page_preview": True})
            log("Telegram 分片 %d Markdown 解析失败，已纯文本兜底：%s" % (i, e))
        log("Telegram 推送分片 %d 完成" % i)

_TG_LINK = {"mode": None, "ts": 0.0, "fail": 0}


def tg_open(req, timeout=30):
    """Telegram 请求（v1.13.0 起）：统一走 net_open 的「代理优先」策略。

    旧版用「记住上次成功的通道」动态排序，实测会在直连/代理之间反复翻转：
    run.log 里「网络通道：直连 → 代理 → 直连 …」刷屏，getUpdates 连挂十几次，
    即时回执时快时慢。现在通道顺序固定为「代理 → 直连」，_TG_LINK 只用于
    状态展示，不再参与排序；代理地址由 proxy_url() 自动解析并定期复检。
    """
    return net_open(req, timeout=timeout, link=_TG_LINK)


def tg_detect(token, timeout=8):
    """启动时用 getMe 探一次 Telegram 通道，结果记进 _TG_LINK。

    必须先探测再长轮询：getUpdates 带 30 秒长轮询，而陌生通道探测超时很短，
    不先定通道的话，第一次长轮询会被自己的探测超时打断。
    """
    req = urllib.request.Request("https://api.telegram.org/bot%s/getMe" % token)
    try:
        d = json.loads(tg_open(req, timeout=timeout).decode("utf-8", "replace"))
        log("Telegram 通道：%s（%.0f 秒内探测成功；境外请求统一代理优先）"
            % ("直连兜底" if _TG_LINK.get("mode") == "direct" else "代理", timeout))
        return d
    except Exception as e:
        log("⚠️ Telegram 代理与直连都没通（%s）；监听会继续重试，恢复后自动接上"
            % str(e)[:120])
        return None


def _post_json(url, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    # 飞书是境内服务（已在 _DIRECT_HOSTS 白名单），必须直连；
    # Telegram 走 net_open 的代理优先 + 直连兜底。两个渠道共用本函数，按域名分流。
    if _host_of(url).endswith("telegram.org"):
        raw = tg_open(req, timeout=30).decode("utf-8", "replace")
    else:
        with _opener_for(url).open(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace")
    try:
        res = json.loads(raw)
    except Exception:
        res = raw
    if isinstance(res, dict):
        # 飞书用 code(0=成功)；Telegram 用 ok(True=成功)
        if res.get("code", 0) != 0:
            raise RuntimeError("推送返回错误：%s" % res)
        if res.get("ok") is False:
            raise RuntimeError("推送返回错误：%s" % res)
    return res

def retry(times, fn, *a, **k):
    """简单重试：最多 times 次，指数退避，全部失败抛出最后一次异常。"""
    last = None
    for i in range(times):
        try:
            return fn(*a, **k)
        except Exception as e:
            last = e
            log("  ↳ 第 %d/%d 次尝试失败：%s" % (i + 1, times, e))
            if i < times - 1:
                time.sleep(20 * (i + 1))
    raise last

# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# 3.5) 潜力股提取与跨日跟踪（watchlist）
# ----------------------------------------------------------------------------
def extract_watchlist(digest):
    """从日报 digest 中切出「📊 潜力观察」板块；无则返回空串。"""
    if not digest:
        return ""
    start = digest.find("📊")
    if start < 0:
        start = digest.find("潜力观察")
    if start < 0:
        return ""
    rest = digest[start:]
    # 截到下一个板块标题（📎 其他细节 / 💡 一句话总结 等）或文末
    m = re.search(r"\n[📎💡🔥🔢👥]\s", rest[1:])
    block = rest[:m.start() + 1] if m else rest
    # 清理模型偶发的孤立加粗标记（行首/行尾不成对的 **），避免落盘/显示出现星号；
    # 行内成对的 ** 保留，交由 TG 端的 _tg_bold 转成 *加粗*
    block = re.sub(r"\*\*+\s*$", "", block, flags=re.M)
    block = re.sub(r"^\*\*+\s*", "", block, flags=re.M)
    return block.strip()


def _watch_paths(cfg, day_label):
    """潜力观察文件路径（v1.30.53：rao 与 dtao 分开，默认文件名不变）。"""
    safe = re.sub(r"[^0-9A-Za-z_~-]", "_", day_label)
    key = channel_key(cfg)
    mid = "" if key == "dtao" else "%s_" % key
    return ("watchlist_%s%s.txt" % (mid, safe), "watchlist_%sall.md" % mid)


def _watch_files(cfg=None):
    """某频道的潜力观察单日文件列表；dtao 必须排除其它频道前缀，避免串数据。"""
    key = channel_key(cfg)
    files = sorted(glob.glob(os.path.join(HERE, "exports", "watchlist_*.txt")))
    if key == "dtao":
        others = tuple("watchlist_%s_" % k for k in _CHANNEL_KEYS if k != "dtao")
        files = [p for p in files if not os.path.basename(p).startswith(others)]
    else:
        files = [p for p in files if os.path.basename(p).startswith("watchlist_%s_" % key)]
    return files


def save_potential(day_label, block, cfg=None):
    """把潜力观察板块落盘（单日文件 + 累积文件），不推送。"""
    out_dir = os.path.join(HERE, "exports")
    os.makedirs(out_dir, exist_ok=True)
    block = (block or "").strip()
    one_name, all_name = _watch_paths(cfg, day_label)
    with open(os.path.join(out_dir, one_name), "w", encoding="utf-8") as f:
        if block:
            f.write("【%s 潜力观察 · 近期可布局】\n%s\n" % (day_label, block))
        else:
            f.write("【%s】当日无明显催化\n" % day_label)
    with open(os.path.join(out_dir, all_name), "a", encoding="utf-8") as f:
        f.write("\n---\n### %s\n%s\n" % (day_label, block if block else "（无）"))


def generate_potential(cfg, day_str, items):
    """单独生成潜力观察并落盘（不推送）。失败不影响日报主流程。"""
    if not items:
        save_potential(day_str, "", cfg)
        return ""
    try:
        text_block = build_text_block(cfg.get("channel_name", "price-talk"), day_str, items, cfg=cfg)
        block = call_deepseek(cfg, text_block, system_prompt=POTENTIAL_PROMPT)
        save_potential(day_str, block, cfg)
        log("潜力观察已单独生成并落盘（%s，不随日报推送）" % day_str)
        return block
    except Exception as e:
        log("潜力观察生成失败（不影响日报）：%s" % e)
        return ""


def save_watchlist(day_label, digest, cfg=None):
    """把当日潜力观察落盘：单日文件 + 累积文件（跨日跟踪用）。"""
    out_dir = os.path.join(HERE, "exports")
    os.makedirs(out_dir, exist_ok=True)
    block = extract_watchlist(digest)
    one_name, all_name = _watch_paths(cfg, day_label)
    one = os.path.join(out_dir, one_name)
    with open(one, "w", encoding="utf-8") as f:
        if block:
            f.write("【%s 潜力观察 · 近期可布局】\n%s\n" % (day_label, block))
        else:
            f.write("【%s】未识别到潜力观察板块（可能当日无相关讨论）\n" % day_label)
    with open(os.path.join(out_dir, all_name), "a", encoding="utf-8") as f:
        f.write("\n---\n### %s\n%s\n" % (day_label, block if block else "（无）"))


def watch_summary(n_days=None, cfg=None):
    """跨日汇总潜力观察，返回 (热点统计头, 合并文本)。n_days=None 表示全部。"""
    files = _watch_files(cfg)
    if n_days:
        files = files[-n_days:]
    if not files:
        return "", "（还没有任何潜力观察记录，先发 /digest 跑几天日报）"
    counter = {}
    blocks = []
    for fp in files:
        m = re.search(r"watchlist_([0-9A-Za-z_~.-]+)\.txt$", fp)
        day = m.group(1) if m else os.path.basename(fp)
        txt = open(fp, encoding="utf-8").read()
        blocks.append(txt)
        toks = set(re.findall(r"SN\d+", txt))
        toks |= set(re.findall(r"@[A-Za-z0-9_]{2,}", txt))
        for t in toks:
            counter.setdefault(t, set()).add(day)
    merged = "\n\n".join(blocks)
    hot_lines = []
    for t, days in sorted(counter.items(), key=lambda kv: len(kv[1]), reverse=True)[:12]:
        hot_lines.append("• %s：%d 天被提及（%s）" % (t, len(days), ",".join(sorted(days)[-3:])))
    head = "📈 潜力标的跨日出现天数（近 %s 天，去重）：\n" % (n_days if n_days else "全部") + \
           ("\n".join(hot_lines) if hot_lines else "（未发现高频标的）")
    return head, merged


# ----------------------------------------------------------------------------
# 3.6) 每日导出节流（防止 Discord user token 被频繁滥用）
# ----------------------------------------------------------------------------
def _digest_state_path(cfg):
    # v1.30.53：rao 等新频道用独立状态文件，避免与 price-talk 的导出记录/节流/范围互相串。
    # dtao 继续用老文件名，历史记录无缝兼容。
    name = "_digest_state.json" if channel_key(cfg) == "dtao" \
        else "_digest_state_%s.json" % channel_key(cfg)
    return os.path.join(HERE, cfg.get("output_dir", "exports"), name)

def _load_digest_state(cfg):
    try:
        with open(_digest_state_path(cfg), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_digest_state(cfg, state):
    try:
        d = os.path.dirname(_digest_state_path(cfg))
        os.makedirs(d, exist_ok=True)
        with open(_digest_state_path(cfg), "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log("导出状态保存失败（忽略）：%s" % e)

def _record_export(cfg, day_str, json_path, count):
    state = _load_digest_state(cfg)
    day = state.setdefault(day_str, {"exports": []})
    day.setdefault("exports", [])
    day["exports"].append({
        "ts": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(),
        "json": json_path,
        "count": count,
    })
    # 记下本次真实导出用的令牌编号（1 起始），供下次随机时排除（防连续两天用同一个号）
    if _TOKEN_INFO.get("index"):
        state["_meta"] = {
            "last_token_idx": _TOKEN_INFO["index"],
            "last_export_ts": day["exports"][-1]["ts"],
        }
    _save_digest_state(cfg, state)

def _day_exports(cfg, day_str):
    return _load_digest_state(cfg).get(day_str, {}).get("exports", [])


def _is_dc_daily_title(title):
    """标题是否为 Discord 频道日报——只有它才允许读对应频道的 state range。

    v1.30.1：社区/TG群/Gamma 日报标题同样含日期，若不做白名单会被推送层当成
    DC 日报，显示成 DC 当天的导出边界（如 10:44），与实际取数时刻不符。
    v1.30.53：新增 rao 频道日报同样允许（它有自己的 state 文件，不会串到 price-talk）。
    """
    t = title or ""
    return "DTAO price-talk 日报" in t or "RAO 日报" in t


def bounds_range_text(bounds, unit=None):
    """把任意取数 payload 的 bounds 转成推送头部的范围文本。

    bounds: {"start": ts, "end": ts}；unit 为 "ms" 时按毫秒解析（TG群日报缓存），
    否则按秒（社区日报缓存）。返回 None 表示边界缺失，调用方回退到日期。
    """
    b = bounds or {}
    s, e = b.get("start"), b.get("end")
    if not s or not e:
        return None
    div = 1000.0 if (unit or b.get("unit")) == "ms" else 1.0
    tz = datetime.timezone(datetime.timedelta(hours=8))
    try:
        a = datetime.datetime.fromtimestamp(float(s) / div, tz)
        z = datetime.datetime.fromtimestamp(float(e) / div, tz)
        return _fmt_range(a, z)
    except Exception:
        return None


def _fmt_range(after_dt, before_dt):
    """把导出边界压成省空间的范围文本：同日「11-05 00:00 → 23:59」，跨日「11-05 00:00 → 11-06 07:10」。"""
    if before_dt.time() == datetime.time() and before_dt.date() != after_dt.date():
        before_dt = before_dt - datetime.timedelta(minutes=1)  # 完整自然日显示到 23:59
    return "%s → %s" % (after_dt.strftime("%m-%d %H:%M"), before_dt.strftime("%m-%d %H:%M"))


def _record_range(cfg, day_str, after_dt, before_dt):
    """记录某日日报的实际覆盖时间范围（v1.5.3），供推送头部与 /repush 显示。"""
    try:
        state = _load_digest_state(cfg)
        state.setdefault(day_str, {})["range"] = _fmt_range(after_dt, before_dt)
        _save_digest_state(cfg, state)
    except Exception as e:
        log("时间范围记录失败（忽略）：%s" % e)


def _day_range_text(cfg, title):
    """按标题里的日期查该日日报的实际时间范围；旧记录用该日最后一次导出完成时间兜底；查不到返回 None。"""
    m = re.search(r"(\d{4}-\d{2}-\d{2})", title)
    if not m:
        return None
    day_str = m.group(1)
    state = _load_digest_state(cfg).get(day_str) or {}
    if state.get("range"):
        return state["range"]
    exps = state.get("exports") or []
    if exps:
        try:
            ts = datetime.datetime.fromisoformat(exps[-1]["ts"]).strftime("%m-%d %H:%M")
            start = datetime.datetime.strptime(day_str, "%Y-%m-%d").strftime("%m-%d")
            return "%s 00:00 → %s" % (start, ts)
        except Exception:
            pass
    return None

def _export_json_path(cfg, day_str, seq):
    return os.path.join(HERE, cfg.get("output_dir", "exports"),
                        "%s_%s.%d.json" % (channel_key(cfg), day_str, seq))

def _throttle_cfg(cfg):
    """节流参数：每日最多导出次数 + 两次导出最小间隔（小时），均可在 config.json 覆盖。

    v1.30.55：节流计数/间隔**完全按频道隔离**——调用方传入的 cfg 已 apply_channel，
    _day_exports(cfg) 读本频道 state（dtao→_digest_state.json，rao→_digest_state_rao.json）。
    price-talk 的导出不会占用 rao 的间隔额度，反之亦然。
    """
    max_per_day = int(cfg.get("max_exports_per_day", 2))
    interval_h = float(cfg.get("min_export_interval_hours", 12))
    if max_per_day < 1:
        max_per_day = 1
    if interval_h < 0:
        interval_h = 0
    return max_per_day, interval_h


# v1.30.55：位置参数里出现这些词即视为「强制重新导出」，绕过本频道 12h 节流。
_FORCE_WORDS = ("force", "强刷", "强制", "重导", "重新导出")
# v1.30.91：只生成不推送。以前各模式各写一份判断，daily 漏了，导致加了 nopush 照样推。
_NOPUSH_WORDS = ("nopush", "--no-push", "不推送", "勿推")


def _strip_force(extra):
    """从位置参数里剥离 force / nopush 开关，返回 (剩余参数, 是否强制重导, 是否不推送)。

    v1.30.91：`nopush` 以前只在 community / tg_group / gamma / emission 等分支里各自
    剥离，**daily 分支漏了**——于是 `python pipeline.py daily --dtt --channel dtao 昨日 nopush`
    会把 `nopush` 当日期解析，日志报 `❌ 无法解析日期：nopush` 并跳过它，而 `昨日` 照常
    执行、照常推送。用户以为加了 nopush 就不会发出去，实际推了。现在统一在这里剥离，
    所有模式（含 daily）都认这个开关。
    """
    out, force, no_push = [], False, False
    for x in (extra or []):
        w = str(x).strip().lower()
        if w in _FORCE_WORDS:
            force = True
        elif w in _NOPUSH_WORDS:
            no_push = True
        else:
            out.append(x)
    return out, force, no_push


def _push_allowed(cfg):
    """这次要不要真的推送。push_enabled=false 或命令行给了 nopush 都算不推。

    v1.30.91：`nopush` 以前只在 community / tg_group / gamma 等分支各自判断，
    daily 根本没有这道判断，于是「加了 nopush 照样推出去」。现在所有
    `if _push_allowed(cfg):` 统一走这里，一处生效、全局生效。
    """
    return bool(cfg.get("push_enabled", True)) and not cfg.get("_no_push")


def _plan_digest(cfg, day_str, tz, now=None):
    """节流决策（按自然日 day_str 计，**且按频道隔离**）：
       exportN      -> 当天第 N 次，且距上次导出 ≥interval_h，正常导出
       resummarize  -> 当天不足上限但间隔 <interval_h：复用最近一次导出记录重总结，不重新导出
       merge        -> 当天已导出达上限：合并所有导出记录重总结，不再导出
       参数（每日上限 / 最小间隔）可在 config.json 用 max_exports_per_day / min_export_interval_hours 调整。
       返回 (action, source_jsons)

       v1.30.55：cfg["_force_export"]=True 时跳过 12h/上限节流，强制真实导出一次
       （供 /rao日报 force、/digest force 用；仍是本频道，序号顺延不覆盖旧导出）。
    """
    max_per_day, interval_h = _throttle_cfg(cfg)
    exps = _day_exports(cfg, day_str)
    now = now or datetime.datetime.now(tz)   # 可注入时间，便于测试；默认真实时间
    if cfg.get("_force_export"):
        last_txt = exps[-1]["ts"] if exps else "无"
        log("强制重导：忽略频道「%s」的 %.0fh 节流（上次导出 %s），本次真实导出"
            % (channel_key(cfg), interval_h, last_txt))
        return "export%d" % (len(exps) + 1), []
    if len(exps) >= max_per_day:
        return "merge", [e["json"] for e in exps]
    if len(exps) >= 1:
        last = _parse_ts(exps[-1]["ts"], tz)
        if (now - last) >= datetime.timedelta(hours=interval_h):
            return "export%d" % (len(exps) + 1), []
        return "resummarize", [exps[-1]["json"]]
    return "export1", []

def _parse_ts(s, tz):
    try:
        return datetime.datetime.fromisoformat(s)
    except Exception:
        try:
            return datetime.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=tz)
        except Exception:
            return datetime.datetime.now(tz)

def _day_str_of(path):
    """从导出文件名里解析总结日（<频道key>_<日期>.N.json / 旧命名 dtao_<日期>.json）。"""
    m = re.search(r"(?:dtao|rao)_(\d{4}-\d{2}-\d{2})", os.path.basename(path or ""))
    return m.group(1) if m else None


def _dedupe_items(items):
    """按（作者, 内容）去重，保持原顺序。"""
    seen, out = set(), []
    for it in items:
        k = (it[2], it[3])
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def _split_next_day(days):
    """把各天分段里带「次日」前缀的消息挪回真实日期的分段（同段去重、段内按时间排序）。
    days: [(ds, items), ...] -> 返回按日期排序后的 [(ds, items), ...]。"""
    buckets = {}
    for ds, items in days:
        for it in items:
            if str(it[1]).startswith("次日"):
                nd = (datetime.datetime.strptime(ds, "%Y-%m-%d").date()
                      + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
                buckets.setdefault(nd, []).append((it[0], it[1][3:].strip(), it[2], it[3]))
            else:
                buckets.setdefault(ds, []).append(it)
    out = []
    for ds in sorted(buckets):
        items = _dedupe_items(buckets[ds])
        items.sort(key=lambda x: x[1])
        out.append((ds, items))
    return out


def merge_substantive(json_paths, exclude_ids=None):
    """合并多个导出 json 的实质消息，按 (作者, 内容) 去重，**按时间升序**。
    （不再按热度排序：打乱时间线会让模型失去指代上下文）
    exclude_ids：前一日已报告过的跨日消息 ID，传给 extract_substantive 一并剔除。"""
    all_items, seen = [], set()
    for jp in json_paths:
        if not os.path.exists(jp):
            continue
        for it in extract_substantive(jp, day_str=_day_str_of(jp), exclude_ids=exclude_ids):
            key = (it[2], it[3])
            if key in seen:
                continue
            seen.add(key)
            all_items.append(it)
    all_items.sort(key=lambda x: x[1])
    return all_items


def _day_json_files(cfg, day_str):
    """列出某天、某频道已有的全部导出 json（<key>_<日>.1.json …，兼容旧命名 dtao_<日>.json）。"""
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    prefix = channel_key(cfg)
    files = []
    for seq in (1, 2, 3, 4, 5):
        p = os.path.join(out_dir, "%s_%s.%d.json" % (prefix, day_str, seq))
        if os.path.exists(p):
            files.append(p)
    legacy = os.path.join(out_dir, "%s_%s.json" % (prefix, day_str))
    if os.path.exists(legacy):
        files.append(legacy)
    return files


def _overlap_ids_from_prev_day(cfg, day_str, log_fn=None):
    """取「前一日导出里已经跨进今天」的消息 ID。

    起因：12-01 的日报在 12-02 12:44 才跑，范围写到 12-01 12:44；
    12-02 08:01 再出 12-01 日报时，范围从 12-01 00:00 开始，两边有 171 条
    完全相同的原始消息。若不去重，模型会把昨日报过的凌晨段再写一遍，
    用户看到的就是「今天的日报和昨天基本一样」。

    只有前一日确实已有 digest 落盘时才去重：有导出但没出报告，内容仍应保留。
    """
    try:
        d0 = datetime.datetime.strptime(day_str, "%Y-%m-%d").date()
    except Exception:
        return set()
    prev_ds = (d0 - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    if not os.path.exists(os.path.join(out_dir, "%s_%s.digest.txt" % (channel_key(cfg), prev_ds))):
        return set()
    ids = set()
    for jp in _day_json_files(cfg, prev_ds):
        try:
            with open(jp, encoding="utf-8") as f:
                msgs = (json.load(f) or {}).get("messages", [])
        except Exception:
            continue
        for m in msgs:
            ts = m.get("timestamp") or ""
            mid = m.get("id")
            if not mid or len(ts) < 19:
                continue
            try:
                bj = (datetime.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")
                      + datetime.timedelta(hours=8))
            except Exception:
                continue
            if bj.date() >= d0:
                ids.add(mid)
    if ids and log_fn:
        log_fn("跨日去重：前一日报告已覆盖今日 %d 条消息，本次从日报输入中剔除" % len(ids))
    return ids


def build_context_block(cfg, focus_day_str, max_per_day=160):
    """构建「背景资料」文本块：总结日之前的 N 天（默认 2 天，config.context_days）的导出记录。
    作用：跨天话题（今天聊的「那个子网」其实前天就开始讨论）需要上下文才能接上。
    背景日的内容**不是总结对象**，块内已写明；焦点日当天消息由 build_text_block 单独给出。
    返回 (背景文本块, 背景日 items 列表)。"""
    n_days = int(cfg.get("context_days", 2) or 0)
    if n_days <= 0:
        return "", []
    try:
        d0 = datetime.datetime.strptime(focus_day_str, "%Y-%m-%d").date()
    except Exception:
        return "", []
    labels = {1: "前天", 2: "大前天", 3: "3天前", 4: "4天前"}
    blocks, ctx_items, counts = [], [], []
    # 前一日导出里跨进今天的消息已被昨日报过，不能换个名字从「背景资料」再喂一次
    exclude_ids = _overlap_ids_from_prev_day(cfg, focus_day_str)
    for k in range(n_days, 0, -1):          # 从更早的日子开始，按时间顺序排列
        d = d0 - datetime.timedelta(days=k)
        ds = d.strftime("%Y-%m-%d")
        files = _day_json_files(cfg, ds)
        items = merge_substantive(files, exclude_ids=exclude_ids) if files else []
        label = labels.get(k, "%d天前" % k)
        if not items:
            blocks.append("【背景资料：%s（%s）】该日无导出记录，忽略。" % (label, ds))
            continue
        if len(items) > max_per_day:
            items = items[-max_per_day:]     # 保时间线末端（离总结日最近的部分）
        counts.append("%s %d条" % (ds, len(items)))
        ctx_items.extend(items)
        lines = []
        for _r, t, a, c in items:
            c1 = c.replace("\n", " ").strip()
            if len(c1) > 300:
                c1 = c1[:300] + "…"
            lines.append("- [%s] <%s> %s" % (t, a, c1))
        blocks.append("【背景资料：%s（%s）】共 %d 条——**仅供理解话题来龙去脉，不是总结对象**：\n%s"
                      % (label, ds, len(items), "\n".join(lines)))
    log("背景资料：附加总结日前 %d 天记录（%s），共 %d 条"
        % (n_days, "、".join(counts) if counts else "全部无记录", len(ctx_items)))
    return "\n\n".join(b for b in blocks if b), ctx_items


def _clip_flat(s, n):
    """压成单行并截断（档案里的原文带换行，直接拼进 bullet 会把版式搞乱）。"""
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s if len(s) <= n else s[:n] + "…"


def _research_watch_items(body, max_items=3):
    """从投研报告里抽「📌 预期跟踪」的条目 —— 这些天生就是「等待被验证的判断」。

    日报需要的正是这一类：某个判断当初写下来，今天出现的事实把它证实或推翻了。
    收入/回购数据反而是「当时的行情」，拿来补日报容易变成旧数据当新闻，不抽。

    输出只留「盯什么」：原始条目形如
    `盯 owner 锁仓状态 → 目前 owner locked in、unwinding=0；若出现…即为解仓信号`，
    整条可达 90+ 字。箭头左半是「当时在盯什么」（判断主体），右半是**当时的状态值**——
    那是旧数据，既占篇幅又容易被误当成今天的情况，按用户的原则直接丢掉。
    模型判断「有没有被验证」，靠的是「当时在盯什么」+ 今天的事实，不需要旧状态。
    """
    out = []
    m = re.search(r"\*\*📌[^\*]*\*\*[^\n]*\n((?:[-•].+\n?)+)", body or "")
    if not m:
        return out
    for ln in m.group(1).strip().splitlines():
        ln = re.sub(r"^[-•]\s*", "", ln)
        ln = re.sub(r"</?font[^>]*>", "", ln, flags=re.I)
        ln = ln.replace("**", "").strip()
        if not ln:
            continue
        # 「本期无历史跟踪事项」这类占位行没信息量
        if re.search(r"无.{0,6}跟踪事项|首次投研|暂无", ln):
            continue
        left = ln.split("→", 1)[0] if "→" in ln else ln
        left = _clip_flat(left, 46)
        if left:
            out.append(left)
        if len(out) >= max_items:
            break
    return out


def build_subnet_context_block(cfg, items, day_str=None, max_sn=10, max_chars=1200):
    """给日报补一层「档案底子」，只补有意义的那点，绝不倒档案。

    定位（用户明确要求）：档案是**判断辅助**，不是内容来源。日报主体永远是当天谈的话题；
    档案只在两种情况下才有意义 ——
      · **项目有进展**：今天的事是之前某件事的推进（上次说在谈，今天官宣了）；
      · **早期判断被验证**：此前某人做过判断，今天的事实证实或推翻了它。
    所以这里只注入两样东西：
      1. **身份行（恒给）**：`SN64 Chutes（业务）｜今日提到 N 次`。帮模型认人，
         避免写出「某子网」。一行一个，成本极低。
      2. **待验证判断（有投研才给）**：投研报告的「📌 预期跟踪」条目。
         这些天然就是「写下来的、等事实检验的判断」，正是「早期观点被验证」的候选。

    **不给历史原话**——这是实测后的取舍：早先试过用中文 2-gram 做关键词重叠来挑
    「相关旧记录」，结果全是噪声。根因是子网名本身构成重叠：「28-gm 41-almanac
    51-lium 53-engy」这种罗列名单的泛论，因为同时含有多个子网名而拿到最高分，
    可它既不是进展也不是验证。剔掉名称词后重叠又几乎归零（1200+ 当日实词里，
    真正相关的最多命中 2-4 个）。这种匹配不可靠，宁可不给。
    另外 context_days（默认 2 天）已经把最近的聊天记录都给模型了，
    更早的原话价值远低于它带来的噪声。
    """
    if not items:
        return ""
    try:
        import subnet_archive as SA
    except Exception:
        return ""
    try:
        arc_dir = SA.get_arc_dir(cfg)
        kb = SA.load_kb()
        nidx = SA.name_index(kb)
    except Exception as e:
        log("子网档案：初始化失败（%s），本次不注入" % e)
        return ""

    # 1) 逐条消息认子网，累计「今天被提到几次」——只收强命中，
    #    弱命中（裸数字/通用词）误报太多，宁可不注入也不要张冠李戴。
    cnt = {}
    for _r, _t, _a, c in items:
        try:
            hits = SA.classify(c or "", nidx) or {}
        except Exception:
            continue
        for sn, (kind, _via) in hits.items():
            # 已注销子网的旧档不再参与日报/事件报告的任何背景注入
            if kind == "strong" and not SA.is_retired_sn(sn):
                cnt[sn] = cnt.get(sn, 0) + 1
    if not cnt:
        return ""

    # 2) 聊得多的排前面；同次数则编号小的在前，保证输出稳定（可复现）
    ranked = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:max_sn]

    lines, used, n_hit, n_watch = [], 0, 0, 0
    for sn, times in ranked:
        try:
            arc = SA.load_archive(arc_dir, sn)
        except Exception:
            arc = None
        if not arc:
            continue                     # 没建档的子网不编背景，留给正文自己说
        name = (arc.get("name") or "").strip() or "（知识库未收录）"
        biz = _clip_flat(arc.get("biz") or "", 30)
        head = "- **SN%d %s**" % (sn, name)
        if biz:
            head += "（%s）" % biz
        head += "｜今日提到 %d 次" % times

        # 待验证判断：只看最近一份投研，最多 3 条。
        # 全局再加个闸：最多 3 个子网挂判断——否则聊到的子网一多，
        # 这里会变成「投研报告汇总」，直接违背「主体是当日话题」的定位。
        watch = []
        reps = arc.get("reports") or []
        if reps and n_watch < 3:
            last = reps[-1]
            if not (day_str and (last.get("date") or "") >= day_str):
                for it in _research_watch_items(last.get("body") or "", max_items=3):
                    watch.append("  · 此前判断（%s）：「%s」" % (last.get("date") or "?", it))

        block = head + ("\n" + "\n".join(watch) if watch else "")
        if used + len(block) > max_chars:
            break
        lines.append(block)
        used += len(block)
        n_hit += 1
        if watch:
            n_watch += 1

    if not lines:
        return ""
    log("子网档案：当日提到 %d 个子网，注入 %d 个身份（其中 %d 个带此前判断），共 %d 字"
        % (len(cnt), n_hit, n_watch, used))
    return ("【本次聊到的子网 —— 名称对照（+ 此前判断）】\n"
            "这是**判断用的底子，不是写作素材**。只做两件事：\n"
            "① **认人**：当天消息只写了编号的，用这里的名称/业务写清楚，别写「某子网」；\n"
            "② **判关联**：只有当今天的话题与之构成「**项目有进展**」（旧事被推进/落地）"
            "或「**早期判断被验证**」（下面的「此前判断」被今天的事实证实或推翻）时，"
            "才用**一句话**带过，如「（10-30 曾说会跌破 438，今日已跌破）」。\n"
            "**没有构成这两种关系就一个字都别写**——不要复述旧记录、不要把旧事写成本日新闻、"
            "不要把旧数据当今日行情。日报主体永远是当天谈到的话题。\n"
            + "\n".join(lines))


# ---- 日报参考：子网投研报告（历史快照，不可全信）--------------------
_REPORT_DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")


def _extract_report_gist(path, max_chars=320):
    """从一份投研报告 md 里抽「结论要点」，容忍两种格式：
      · 本项目 research_*.md：取「📌 预期跟踪」/「💰 收入与回购」判断句；
      · 仓库 SNxx_日期.md（8 板块）：取「一句话本质」+「最需要担心的两三件事」。
    抽不到就退回标题 + 前几行正文。纯参考，截断控制成本。
    """
    try:
        with open(path, encoding="utf-8") as f:
            txt = f.read()
    except Exception:
        return ""
    title = ""
    m = re.search(r"^#\s+(.+)$", txt, re.M)
    if m:
        title = _clip_flat(re.sub(r"[*#`]", "", m.group(1)), 60)
    picks = []
    # 仓库深度报告：大白话速读里的「最需要担心」
    m = re.search(r"最需要担心的?[^\n]*?(?:\*\*)?\n((?:[-0-9].+\n?){1,6})", txt)
    if m:
        for ln in m.group(1).splitlines():
            ln = _clip_flat(re.sub(r"^\s*[-0-9.、]+\s*", "", ln), 110)
            if ln:
                picks.append("风险：" + ln)
    # 本项目报告：预期跟踪的状态判断（已兑现/进行中/条件未触发）
    if not picks:
        m = re.search(r"\*\*📌[^\*]*\*\*[^\n]*\n((?:[-•].+\n?)+)", txt)
        if m:
            for ln in m.group(1).splitlines():
                ln = re.sub(r"^[-•]\s*", "", ln)
                ln = _clip_flat(re.sub(r"</?font[^>]*>", "", ln), 110)
                if ln:
                    picks.append(ln)
    if not picks:
        # 兜底：正文前几行非元信息行
        for ln in txt.splitlines():
            ln = ln.strip()
            if ln and not ln.startswith(("#", ">", "|", "---")) and len(ln) > 12:
                picks.append(_clip_flat(re.sub(r"[*`]", "", ln), 110))
            if sum(len(p) for p in picks) >= max_chars:
                break
    gist = "；".join(picks)
    return (title + "：" if title else "") + _clip_flat(gist, max_chars)


def build_research_ref_block(cfg, items, day_str=None, max_sn=8, max_chars=1800):
    """给日报补一层「投研报告参考」：当日聊到的子网，若有历史投研报告，
    把每份的结论要点列出来，**明确标注为历史快照、未经本次验证、不可全信**。

    日报主体永远是当天话题；这层只用于让模型发现「今天的事实是否推翻/印证了当初的判断」。
    v1.30.86 改口径：矛盾时**以今日为准直接替换**，并在正文末尾「🔄 结论更新」留痕，
    不再标「⚠️ 待人工确认」把问题交给人工挂起。

    两个来源（去重、容错，任一不可用不影响其它）：
      1. 本项目档案目录 archive_dir/SNxx/ 下的 research_*.md（经 archive.json 的 reports 拿元信息）；
      2. config.research_ref_dirs 里每个目录下的 SNxx/SNxx_*.md（另一套独立投研库）。
    """
    if not items:
        return ""
    try:
        import subnet_archive as SA
    except Exception:
        return ""
    try:
        arc_dir = SA.get_arc_dir(cfg)
        kb = SA.load_kb()
        nidx = SA.name_index(kb)
    except Exception as e:
        log("投研参考：初始化失败（%s），本次不注入" % e)
        return ""

    # 当日聊到的子网（强命中）+ 提及次数，排序稳定
    cnt = {}
    for _r, _t, _a, c in items:
        try:
            hits = SA.classify(c or "", nidx) or {}
        except Exception:
            continue
        for sn, (kind, _via) in hits.items():
            # 已注销子网：连外部投研库的历史报告也不再引用
            if kind == "strong" and not SA.is_retired_sn(sn):
                cnt[sn] = cnt.get(sn, 0) + 1
    if not cnt:
        return ""
    ranked = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:max_sn]

    lines, used, n_report = [], 0, 0
    ref_dirs = [d for d in (cfg.get("research_ref_dirs") or []) if d]
    for sn, _times in ranked:
        found = []          # [(source_label, date, gist)]
        # 来源1：本项目档案 reports（结构化，最省）
        try:
            arc = SA.load_archive(arc_dir, sn)
            for r in reversed(arc.get("reports") or []):
                d = r.get("date") or ""
                if day_str and d >= day_str:
                    continue
                gist = _clip_flat(r.get("conclusion") or r.get("title") or "", 200)
                if gist:
                    found.append(("本项目档案", d, gist))
                if len(found) >= 2:
                    break
        except Exception:
            pass
        # 来源2：配置的参考目录（另一套投研库），取最近 1 份
        for rd in ref_dirs:
            sn_dir = os.path.join(rd, "SN%d" % int(sn))
            if not os.path.isdir(sn_dir):
                continue
            files = sorted(glob.glob(os.path.join(sn_dir, "*.md")))
            if not files:
                continue
            p = files[-1]
            dm = _REPORT_DATE_RE.search(os.path.basename(p)) or _REPORT_DATE_RE.search(
                " ".join(files[-3:]))
            date = dm.group(1) if dm else "日期未标注"
            if day_str and date >= day_str:
                continue
            gist = _extract_report_gist(p)
            if gist:
                found.append(("外部投研库", date, gist))
        if not found:
            continue
        head = "- **SN%d** 历史投研（%d 份）" % (sn, len(found))
        block_lines = [head]
        for src, d, gist in found[:3]:
            block_lines.append("  · [%s %s] %s" % (src, d, gist))
        block = "\n".join(block_lines)
        if used + len(block) > max_chars:
            break
        lines.append(block)
        used += len(block)
        n_report += len(found)

    if not lines:
        return ""
    log("投研参考：当日 %d 个子网，注入 %d 份历史投研要点，共 %d 字"
        % (len(cnt), n_report, used))
    return ("【投研报告参考 —— 历史快照，仅供交叉核对，不可当成今天的事实】\n"
            "下面是当日聊到子网的历史投研结论要点（来自本项目档案与配置的外部投研库）。"
            "**这些是过去某一天的快照，可能已过时、被后续事实推翻，或本身就是未核实的推测**——"
            "只用来帮你发现「今天群里说的是不是印证/推翻了当初的判断」。硬性要求：\n"
            "① **绝不**把这里的内容当成今天发生的事写进日报，也不引用其中的数字当今日数据；\n"
            "② 若今日群聊/数据与某条历史结论**明显矛盾**（如当初说「未回购」今天说「已回购」、"
            "当初说「团队匿名」今天有实名信息），**直接按今日说法写**，旧结论不再并列；"
            "并在日报末尾 `**🔄 结论更新**` 小节留一行「原「<旧结论>（日期来源）」→ "
            "现「<今日说法>（日期来源）」」。**禁止**写「⚠️ 待人工确认」「需核实」这类挂起表述"
            "——日报不做核验，只反映最新情况并留痕，纠错由人工事后反馈；\n"
            "③ 没有矛盾就一个字都别提这些旧报告。日报主体永远是当天话题。\n"
            + "\n".join(lines))


def _build_full_text_block(cfg, channel_name, day_str, items):
    """组装完整的输入文本块：当日记录 + 前几天聊天记录 + 聊到的子网档案。

    集中成一处，是因为 resummarize 与日常总结两条路径都要用同一套背景，
    分开写容易只改一处、另一处悄悄少一层上下文。
    """
    ctx_block, ctx_items = build_context_block(cfg, day_str)
    # v1.30.22：链接解读 + @提及名字映射（对话「谁回应谁」可读）
    link_map = verify_daily_links(cfg, items, log=globals().get("log", print))
    author_ids = _daily_author_ids(cfg, day_str)
    watch_authors = _dtt_watch_authors(cfg, day_str)
    text_block = build_text_block(channel_name, day_str, items, extra_hint_items=ctx_items,
                                  cfg=cfg, link_map=link_map, author_ids=author_ids,
                                  watch_authors=watch_authors)
    if ctx_block:
        text_block += "\n\n" + ctx_block
    sn_block = build_subnet_context_block(cfg, items, day_str=day_str)
    if sn_block:
        text_block += "\n\n" + sn_block
    # 投研报告参考（历史快照，供交叉核对；矛盾时提示词要求标「待人工确认」）
    rr_block = build_research_ref_block(cfg, items, day_str=day_str)
    if rr_block:
        text_block += "\n\n" + rr_block
    return text_block


def _audit_names(digest, items, tag=""):
    """人名保真核对：把日报「人物观点」里出现的名字与当日真实发言者名单比对。
    不在名单里的只写日志提示（不阻断推送、不改内容），便于人工复核是否被模型改写或编造。"""
    # 用映射后的显示名核对（config.author_display_alias），否则 iuac/rrik 会被误报不在名单
    authors = {_display_name(a) for _r, _t, a, _c in items if a}
    if not authors:
        return
    # 1) 只在「重要人物观点」板块里按「- **名字**：」抓取，其他板块的加粗多为小标题
    seg = digest or ""
    m = re.search(r"\*\*[^*\n]*重要人物观点[^*\n]*\*\*(.*?)(?=\n\*\*[^*\n]+\*\*|\Z)", seg, re.S)
    if m:
        seg = m.group(1)
    cands = re.findall(r"^\s*-\s*\*\*@?([^*\n]{2,30}?)\*\*\s*[：:]", seg, re.M)
    # 2) 全文补充：句中「**名字** 称/表示/说…」这类明确指向发言人的写法
    cands += re.findall(r"\*\*@?([^*\n]{2,24}?)\*\*\s*"
                        r"(?:称|表示|说|认为|指出|提到|回应|质疑|追问|强调|补充|解释|承认|反驳|感叹|建议|披露)",
                        digest or "")
    unknown = []
    for name in cands:
        n = name.strip()
        # 去掉「（SN23）」这类括注后再比对
        n = re.sub(r"[（(].*?[）)]", "", n).strip()
        if not n:
            continue
        # 有的模型爱写「- **小标题**：正文」，含中文且较长的多半是标题不是人名，跳过
        if len(re.findall(r"[\u4e00-\u9fff]", n)) > 0 and len(n) > 6:
            continue
        if any(n == a or n.startswith(a) or a.startswith(n) for a in authors):
            continue
        unknown.append(n)
    if unknown:
        log("%s⚠️ 人名核对：以下名字不在当日发言者名单中，请人工确认是否被改写/编造：%s"
            % (tag, "、".join(sorted(set(unknown)))))
    else:
        log("%s✅ 人名核对通过：日报中的人物均可对应到当日真实发言者" % tag)


def run_one_day(cfg, after_dt, before_dt):
    """导出「某一天」-> 过滤 -> 总结 -> 双推。
    内置每日导出节流（参数可在 config.json 配置）：
      max_exports_per_day        : 当天最多导出次数（默认 2）
      min_export_interval_hours : 两次导出最小间隔小时（默认 12）
    未达间隔或已达上限时，复用 / 合并已有导出记录重总结后推送，避免频繁调用 Discord user token。
    供 main() 在『前一天 / 指定单日 / 指定多日』三种情形复用。"""
    day_str = after_dt.strftime("%Y-%m-%d")
    _record_range(cfg, day_str, after_dt, before_dt)  # 记下真实范围，推送头部显示用
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    os.makedirs(out_dir, exist_ok=True)
    channel_name = cfg.get("channel_name", "price-talk")
    tz = datetime.timezone(datetime.timedelta(hours=8))

    # 1) 节流决策（v1.30.55：明确标注频道，隔离两频道的 12h 计时）
    max_per_day, interval_h = _throttle_cfg(cfg)
    action, sources = _plan_digest(cfg, day_str, tz)
    ch_exps = _day_exports(cfg, day_str)  # 本频道当日导出（非全局）
    if action.startswith("export"):
        seq = len(ch_exps) + 1
        mode_label = "导出第%d次" % seq
    elif action == "resummarize":
        last_ts = ch_exps[-1]["ts"] if ch_exps else "?"
        mode_label = ("复用本频道最近导出重总结（本频道上次 %s，<%.0fh；"
                      "想重导请加 force/强刷，不影响另一频道）" % (last_ts, interval_h))
    else:  # merge
        mode_label = "合并%d次导出重总结（本频道当日已达%d次上限，未重新导出）" % (len(sources), max_per_day)
    log("节流模式[%s]：%s（%s）" % (channel_key(cfg), action, mode_label))

    # 跨日去重：前一日「昨日 00:00 → 当日中午」的导出会覆盖今日凌晨，
    # 前一日 digest 已写过的内容不能换个日期再进今天的输入。
    exclude_ids = _overlap_ids_from_prev_day(cfg, day_str, log_fn=log)

    if action.startswith("export"):
        seq = len(_day_exports(cfg, day_str)) + 1
        out_json = _export_json_path(cfg, day_str, seq)
        retry(3, run_export, cfg, after_dt, before_dt, out_json)
        items = extract_substantive(out_json, day_str=day_str, exclude_ids=exclude_ids)
        _record_export(cfg, day_str, out_json, len(items))
        log("过滤后保留实质消息 %d 条（%s，导出#%d）" % (len(items), day_str, seq))
    else:
        items = merge_substantive(sources, exclude_ids=exclude_ids)
        log("过滤后保留实质消息 %d 条（%s，%s）" % (len(items), day_str, mode_label))

    # v1.30.94：把当日信息量告诉 digest_limit()，让字数上限随信息量动态放宽。
    # 不这么做的话，放宽过滤后初稿 4700 字仍会被压回 1582 字，
    # 砍掉的正是主线细节（损失口径、责任归属、分歧），等于放宽过滤白改。
    try:
        cfg["_day_item_count"] = len(items)
        _lim_preview = digest_limit(cfg)
        if _lim_preview > int(cfg.get("digest_max_chars", 1600) or 1600):
            log("当日信息量 %d 条，字数上限临时放宽到 %d 字（基线 %s，封顶 %s）"
                % (len(items), _lim_preview,
                   cfg.get("digest_max_chars", 1600), cfg.get("digest_hard_max_chars", 2600)))
    except Exception:
        pass

    # 2) 总结（对比模式下：每个模型各出一版，后面分别推送）
    text_block = ""
    ctx_block, ctx_items = "", []
    if items:
        # 背景：总结日之前 N 天（config.context_days，默认 2）的导出记录，帮模型接上跨天话题；
        # 加上当日提到的子网的本地档案摘要（名称/业务/此前投研结论）。两者都只作理解用。
        text_block = _build_full_text_block(cfg, channel_name, day_str, items)
    sys_p = _daily_system_prompt(cfg)
    if action in ("resummarize", "merge"):
        sys_p = _daily_system_prompt(cfg, DEEPEN_HINT)

    profiles = compare_profiles(cfg) if items else []
    results = []      # [{"label": 展示名, "digest": 文本, "cfg": 该模型的配置副本}]
    if not items:
        results.append({
            "label": "",
            "digest": EMPTY_DAY_NOTICE_FMT % (channel_name, day_str),
            "cfg": cfg,
        })
    elif profiles:
        log("对比模式：%d 个模型分别生成（%s），生成完分别推送"
            % (len(profiles), "、".join(l for l, _ in profiles)))
        for label, pc in profiles:
            try:
                d = generate_digest(pc, text_block, sys_p, items, tag="【%s】" % label)
                results.append({"label": label, "digest": d, "cfg": pc})
            except Exception as e:
                log("【%s】生成失败，跳过这一版：%s" % (label, e))
        if not results:
            raise RuntimeError("对比模式下所有模型都生成失败，请检查 compare_profiles 配置")
    else:
        results.append({"label": "", "digest": generate_digest(cfg, text_block, sys_p, items), "cfg": cfg})

    # 末尾标注：本次使用的 token 编号（第几个/共几个）+ 当日导出次数（已用/每日上限）
    # 令牌 n/m：本次随机抽中的是第 n 个，池中共 m 个；复用未导出时显示为「-」
    # 次数 x/y：该自然日已累计导出 x 次，每日上限 y 次
    used = len(_day_exports(cfg, day_str))
    t_idx = _TOKEN_INFO.get("index")
    t_total = len([t for t in (cfg.get("discord_tokens") or []) if t]) \
        or (1 if cfg.get("discord_token") else 0)
    idx_str = str(t_idx) if t_idx else "-"
    footer = "\n\n---\n令牌：%s/%d · 次数：%d/%d" % (idx_str, t_total, used, max_per_day)
    if not action.startswith("export"):
        footer += "（本次复用已有记录，未重新导出）"
    log("日报标注：令牌 %s/%d，当日导出次数 %d/%d%s"
        % (idx_str, t_total, used, max_per_day,
           "" if action.startswith("export") else "（复用，未重新导出）"))

    for r in results:
        r["digest"] = (r["digest"] or "") + footer

    # 人名保真核对（仅写日志提示，不阻断推送）
    for r in results:
        try:
            _audit_names(r["digest"], items, tag=("【%s】" % r["label"]) if r["label"] else "")
        except Exception as e:
            log("人名核对异常（忽略）：%s" % e)

    # 归属核验（仅写日志，噪声较大，供人工复核）
    for r in results:
        tag = ("【%s】" % r["label"]) if r["label"] else ""
        try:
            _bad = audit_attribution(r["digest"], items)
            if _bad:
                log("%s⚠️ 归属核验：%d 处「人物-子网」关联在原文未直接共现，建议 /retry 复核：%s"
                    % (tag, len(_bad), "、".join("%s→SN%d" % (n, s) for n, s, _ in _bad[:6])))
            else:
                log("%s✅ 归属核验通过（人物与子网编号均有原文依据）" % tag)
        except Exception as e:
            log("%s归属核验异常（忽略）：%s" % (tag, e))

    # 新旧结论处理（v1.30.86 改口径）：不再「挂起待人工确认」，改为
    # **新消息直接替换旧结论** + 正文末尾「🔄 结论更新」留痕，由人工事后回看纠错。
    # 代码层兜底：删掉模型仍按旧提示词吐出的「⚠️待人工确认」挂起行，不让它进日报。
    _updates_by_label = {}
    for r in results:
        tag = ("【%s】" % r["label"]) if r["label"] else ""
        _raw = r["digest"] or ""
        _legacy = [ln.strip() for ln in _raw.splitlines() if "待人工确认" in ln]
        if _legacy:
            _raw = "\n".join(ln for ln in _raw.splitlines()
                             if not ("待人工确认" in ln and ln.strip().startswith(("-", "*", "⚠️"))))
            log("%s冲突口径清洗：删除 %d 处旧格式「待人工确认」挂起行（改为直接替换新结论）"
                % (tag, len(_legacy)))
            r["digest"] = _raw
        _ups = [ln.strip() for ln in _raw.splitlines()
                if "🔄" in ln and "更新" in ln]
        if _ups:
            _updates_by_label[r["label"]] = _ups
            log("%s🔄 结论更新：%d 处旧结论被今日消息替换（已留痕，可事后人工回看）：%s"
                % (tag, len(_ups), " | ".join(_ups[:4])))
        else:
            log("%s✅ 今日无新旧结论替换" % tag)

    base_title = "%s · %s" % (channel_title(cfg), day_str)

    # 3) 推送（对比模式：每个模型各推一条，标题带版本标签，方便对照）
    keys = "ABCDEFGH"
    if _push_allowed(cfg):
        for i, r in enumerate(results):
            rcfg = r["cfg"]
            title = base_title + ((" ｜ %s" % r["label"]) if r["label"] else "")
            if r["label"] in _updates_by_label:
                title += " 🔄%d处结论更新" % len(_updates_by_label[r["label"]])
            try:
                push_feishu(rcfg, title, r["digest"])
            except Exception as e:
                log("%s飞书推送异常：%s" % (("【%s】" % r["label"]) if r["label"] else "", e))
            try:
                push_telegram(rcfg, title, r["digest"])
            except Exception as e:
                log("%sTelegram 推送异常：%s" % (("【%s】" % r["label"]) if r["label"] else "", e))
        # 潜力观察单独生成并落盘，只在 /watch 时推送，不随日报一起发（对比模式只跑一次，用第一版配置）
        try:
            generate_potential(results[0]["cfg"], day_str, items)
        except Exception as e:
            log("潜力观察流程异常（忽略）：%s" % e)
    else:
        for r in results:
            title = base_title + ((" ｜ %s" % r["label"]) if r["label"] else "")
            if r["label"] in _updates_by_label:
                title += " 🔄%d处结论更新" % len(_updates_by_label[r["label"]])
            log("不推送（nopush 或 push_enabled=false），仅打印：\n" + title + "\n" + r["digest"])

    # 2.5) 落盘（v1.30.91 从推送分支里挪出来）
    # 原来这段写在 `if _push_allowed(cfg):` 里面，于是 `nopush` 连"保存"都跳过了：
    # 19:37 那次实跑日志显示收尾裁剪做到 1598 字、成品却没更新，exports 里还是
    # 19:15 的旧文件。nopush 的语义是「生成但不发送」，文件必须照常写——
    # 否则加了 nopush 就等于白跑一趟，想事后 /repush 也没有东西可推。
    for i, r in enumerate(results):
        try:
            pfx = channel_key(cfg)
            if r["label"]:
                with open(os.path.join(out_dir, "%s_%s.digest.%s.txt" % (pfx, day_str, keys[i])), "w",
                          encoding="utf-8") as f:
                    f.write(r["digest"])
                with open(os.path.join(out_dir, "_last_digest_%s.txt" % keys[i]), "w", encoding="utf-8") as f:
                    f.write(r["digest"])
            if i == 0:
                with open(os.path.join(out_dir, "%s_%s.digest.txt" % (pfx, day_str)), "w", encoding="utf-8") as f:
                    f.write(r["digest"])
                with open(os.path.join(out_dir, "last_digest.txt"), "w", encoding="utf-8") as f:
                    f.write(r["digest"])
        except Exception as e:
            log("日报落盘失败：%s" % e)
    if not _push_allowed(cfg):
        log("已落盘（未推送）：%s_%s.digest.txt" % (channel_key(cfg), day_str))

    # 3) 子网建档（自动，增量）：把本日导出里提到的子网写进各自档案。
    #    已建档的子网只做增量补充，新提到的子网自动建档 —— 无需任何 TG 指令。
    #    这里只对「今天这份导出涉及的文件」扫描，成本很低；失败绝不影响日报已推送的结果。
    # v1.30.54：档案已加频道来源字段（条目 ch=price/rao，来源行按频道动态生成），
    # rao 日报与 price-talk 一样自动写子网档案，投研引用时能看清原话来自哪个频道。
    if items and cfg.get("archive_auto", True):
        try:
            import subnet_archive as SA
            todo = _day_json_files(cfg, day_str) if action.startswith("export") else list(sources)
            if todo:
                # 顺手补译文（v1.6.2）：只翻本次新增、且缓存里没有的条目。
                # 早期这里写死 translate=False，导致「自动建档进来的条目没有中文译文」，
                # 而手动 `pipeline.py archive` 建的却有 —— 同一份档案一半有译文一半没有。
                # 自动增量每天只新增十几条，且走 _trans_cache，重复导出零成本。
                _tr = bool(cfg.get("archive_translate", True))
                _llm = None
                if _tr:
                    def _tr_llm(body, sp=None):
                        return call_deepseek(cfg, body, system_prompt=sp)
                    _llm = _tr_llm
                r = SA.archive_files(cfg, todo, log=log, llm=_llm, translate=_tr)
                if r.get("subnets"):
                    log("子网建档（自动）：涉及 %d 个子网，新增 %d 条，累计 %d 条"
                        % (r["subnets"], r["new"], sum(v["strong"] for v in r["index"]["subnets"].values())))
                else:
                    log("子网建档（自动）：本批导出未提到任何子网")
        except Exception as e:
            log("子网建档（自动）异常（忽略，不影响日报）：%s" % e)
    return results[0]["digest"]


CHAT_SYSTEM_PROMPT = (
    "你是 Discord 频道「DTAO - price-talk」的社区氛围记录员。这次不看行情、不写投研，"
    "只把当天**被日报过滤掉的水聊（闲聊）**整理成一份轻松的「群聊侧记」。\n"
    "\n【内容边界】\n"
    "- 只写输入里真实出现的闲聊：段子、梗、互怼、情绪、日常生活、跑题话题、表情式的反应；\n"
    "- 不写任何投资结论、买卖建议、子网分析；水聊里提到的涨跌只当闲聊提一句，不做解读；\n"
    "- 群里开玩笑说的「内幕 / 跑路 / 诈骗 / 官方要拉盘」等，一律按玩笑转述，不得写成事实或指控。\n"
    "\n【输出结构（严格按顺序；没内容的小节直接省略；标题用 **加粗**）】\n"
    "**😄 今日氛围**（2-3 句：整体情绪基调、最热的话题、跟行情有没有关系）\n"
    "**🗣 谁在聊什么**（4-6 条，每条一个 **人名** 加一句他今天最有趣的发言；"
    "引语必须用 `原话 → 中文意思` 的格式，见下【双语引语格式】）\n"
    "- **重要人物的水聊在这里体现（用户硬规则）**：输入里打 ★核心 标记的人"
    "（如 baobab/kakashi/orange 等），他们的寒暄、玩笑、调侃、跑题**属于水聊，归这份侧记呈现**"
    "（日报只写他们与子网严格相关的表态，不写这些）。他们当天有有趣的闲聊就优先列入本节，"
    "但只当群聊氛围转述、不做任何投资解读。\n"
    "**🔥 全场最佳梗**（2-3 条：被多人接话或表情回应最多的笑点，写清谁先说的、谁接的，"
    "并**用一句大白话说明这个梗到底在讲什么**）\n"    "**🎲 跑题现场**（与 Bittensor 完全无关的话题，1-3 条；没有就省略）\n"
    "**💡 一句话总结**（用群友口气收尾，别写成研究结论）\n"
    "\n【双语引语格式（硬性要求）】\n"
    "凡引用群友原话，一律写成：「**原话**」→ 中文意思。两个部分都不能省。\n"
    "- 原话照抄英文原文（含缩写、错别字、脏话之外的语气词），不要改写、不要「意译成一句漂亮的英文」；\n"
    "- 箭头后面必须给出**准确的中文意思**，口语化、能看懂就行，不要逐字硬译；\n"
    "- 原话本身就短且浅（如 ok、lol、gm）可以合并成一句并略去译文；\n"
    "- 示例：「it's zils now」→ 现在是 zils 在管了；「Brutal sells on 39」→ 39 被狠狠砸盘。\n"
    "\n【梗的解读（重点）】\n"
    "群里大量笑点来自圈内黑话、串梗和反讽，只看字面会看不懂。遇到梗必须拆开讲清：\n"
    "1. **来源**：这个说法最早是谁、在哪条消息里带出来的（能查到就写，查不到写「起源不详」）；\n"
    "2. **字面 vs 实际**：字面什么意思，群里实际拿它指什么（比如反讽、嘲讽某项目、自嘲亏损）；\n"
    "3. **为什么好笑 / 怎么被接住**：谁接的梗、往哪个方向升级（越吹越大、反着说、点名某人）；\n"
    "4. **不要过度解读**：只解释「这句在群里是什么意思」，不要升华成市场判断或人物评价；\n"
    "5. 纯表情、单词式应答（lol、based、real）不必单独解释，除非它本身就是全场最热的梗。\n"
    "\n【梗条目写法（照这个结构写，缺一环就说明这条还不够）】\n"
    "- **梗名**：**首倡者**「原话」→ 中文意思。**拆解**：字面是 X，群里用来指 Y，"
    "因为 Z（背景/上下文）。**接梗链**：A 怎么接的、B 怎么升级的。\n"
    "- 坏的写法（只有叙述没有解释，禁止）：「某某说了句 X，大家都笑了」；\n"
    "- 好的写法：「**Baldtensor**」：**Seby** 在 kτwτ 抱怨脱发后造词，把 Bittensor 的 tensor 换成 bald，"
    "吐槽「秃头子网」；**orange** 接「kinda sexy」把自嘲推向调情，全场笑翻。\n"
    "\n【溯源纪律（最重要）】\n"
    "1. 只写输入里有的内容；没出现过的梗、没说过的话、没出现的人，一个字都不许编；\n"
    "2. 人名照抄发言者名单，不得音译/缩写/改大小写；不确定是谁说的就不点名，写「有人」；\n"
    "3. 译文只能解释原话的意思，**不得借译文添加原话里没有的判断**"
    "（原话是玩笑，译文也不能写成事实陈述）；\n"
    "4. 语气可以轻松，事实必须准确：调侃归调侃，玩笑不能说成事件，不能替谁加戏；\n"
    "5. 水聊里的传言、猜测、反讽，转述时要带「有人说」「开玩笑称」这类限定词；\n"
    "6. **涉敏内容只概括、不复述**：脏话、人身攻击、种族/性别歧视、政治站队与选举评论，"
    "一律不引用原话、任何小节都不点名到人（不要写「某某聊政治」）；"
    "最多在「今日氛围」写一句「有人聊到政治话题，气氛一度跑偏」；\n"
    "7. **引语纪律**：引用原话必须与原文一致；不得给原话添加上原文没有的解读"
    "（例如把一句玩笑说成「总结了市场情绪」）；\n"
    "8. **时间纪律**：输入里每条都带 `[月-日 时:分]`，跨零点的消息会标「次日」。"
    "写「次日」「后来」「几小时后」之前，先看清两条消息的时间戳；"
    "同一天凌晨说的不算「次日」，也不要把隔了十几小时的两条说成「紧接着」。\n"
    "\n【排版】同日报：**加粗**人名与梗名；- 列表；不用 # 标题、不用 > 引用；手机端友好。"
    "全文 600-1000 字（双语引语会占篇幅，比纯中文版本略长是正常的），"
    "每条 40-80 字，一条只说一件事，不写重复内容。\n"
)

CHAT_VERIFY_PROMPT = (
    "你是社区侧记的校对编辑。输入是【原始水聊记录】+【侧记初稿】。"
    "你只按原文核对，**不做润色、不许扩写、不许新增句子**。\n"
    "\n【逐项检查】\n"
    "1. **人名**：初稿里每个人名都必须以同一写法出现在原文里，否则改成「有人」或删掉；\n"
    "2. **原话**：引号或「」里的内容必须能在原文找到对应片段，找不到就改成转述或删除；\n"
    "3. **双语格式**：每条引语必须是 `「原话」→ 中文意思`。缺译文的补上；"
    "原话被改写成「更通顺的英文」的，改回原文原样；译文曲解原话的，重译；\n"
    "4. **译文不得加戏**：译文只能表达原话本身的意思。原话是玩笑/反讽/假设的，"
    "译文也必须保持玩笑语气，不得写成事实断言或投资判断；\n"
    "5. **梗解读**：梗条目要说明「字面什么意思、群里实际指什么、谁接的梗」。"
    "原文里查不到依据的解释（比如硬说某个说法影射某项目）一律删掉，只保留能对上原文的部分；\n"
    "6. **玩笑**：反讽、假设句（如果…/imagine/假如/要是）、玩梗式发言，不得写成真实发生的事；\n"
    "7. **无中生有**：初稿里原文完全没有的梗、事件、数字、外号，一律删掉；\n"
    "8. **越界**：删掉一切投资结论、买卖建议、子网分析与风险提示；\n"
    "9. **涉敏**：脏话、人身攻击、歧视性/政治性言论必须删除，不得复述；"
    "「谁在聊什么」里若有这类内容，整条删掉，最多在「今日氛围」保留一句中性概括；\n"
    "10. **引语**：原话不得添加原文没有的解读或定性；宁可删掉解读，只留原句；\n"
    "11. **时间**：核对「次日 / 后来 / 紧接着」这类措辞。初稿说「次日」但两条消息同一天的，"
    "改成「同一天」或直接删掉时间词；把相隔十几小时说成「紧接着」的，改掉；\n"
    "12. **结构**：保留全部小节标题与顺序；输出总字数不得超过初稿的 1.1 倍。\n"
    "\n只输出校对后的完整侧记正文，不要任何说明。\n"
)

CHAT_COMPRESS_PROMPT = (
    "你是社区侧记的定稿编辑，本轮只做一件事：**删字数**，绝对不许新增内容。\n"
    "\n【删什么（从高到低）】\n"
    "1. 重复的梗：同一个笑点被多人复述的，只留最先说、最完整的一处；\n"
    "2. 无信息量的附和（「哈哈哈」「+1」「确实」「笑死」）；\n"
    "3. 只有一个人说、没人接的碎碎念；\n"
    "4. 与群聊无关的链接、广告、机器人推送；\n"
    "5. 过长的中文译文——压到最短能看懂的程度（不许删成看不懂的硬译）。\n"
    "\n【必须保留】\n"
    "- 全部小节标题与顺序；\n"
    "- 人名、被点名的梗、**英文原话**（原文一个字都不能删）；\n"
    "- 每条引语的「原话 → 译文」结构：可以压缩译文长度，但不能把译文整段砍掉；\n"
    "- 全场最佳梗与跑题现场的核心笑点、梗的由来说明。\n"
    "\n【输出要求】只输出压缩后的完整侧记，不写说明、不加新句子、不改事实。\n"
)


TOPIC_SYSTEM_PROMPT = (
    "你是一名 Bittensor 生态的资深研究员。用户会给你一个「专题」指令，"
    "你要从按日期分段的聊天记录里，把与该专题相关的讨论整理成一份专题总结，"
    "核心要求是**还原原文人物观点**。\n"
    "\n【还原纪律】\n"
    "1. 人名照抄发言者名单，不得音译/缩写/改写大小写；每个观点必须落到具体的人；\n"
    "2. 尽量引用原话（英文原话保留原文并附中文转述），转述不得加戏、不得替他提高调门；\n"
    "3. 每个观点标注发生日期与时间（用消息前缀里的日期时间），不同日期的事不得拼成因果；\n"
    "4. 共现≠关联：某公司/事件与某子网同日出现不代表有关系；「承认/自认/证实」必须有本人原话，"
    "反讽、玩笑、俏皮回应不算承认；别人的指控必须写明是谁指控的；\n"
    "5. 原文没有的数字、编号、定性一律不写；不确定标「（原文未指明）」或舍弃。\n"
    "\n【输出结构（小节标题加粗，严格按顺序）】\n"
    "**🧭 专题脉络**（该专题的时间线：何时出现、何时升级，4-8 条，每条带日期）\n"
    "**👥 各方观点还原**（按人物逐条：**人物**（日期时间）：观点/原话；同一人多条可合并但保留日期）\n"
    "**⚠️ 争议与未证实说法**（指控、传闻单独列出，注明是单人指控还是多人附和）\n"
    "**📎 其他相关信息**（与专题相关的边角信息，不遗漏）\n"
    "**💡 一句话总结**\n"
    "\n【篇幅】1200-2000 字；宁多引用、少概括；与专题无关的水聊忽略。"
)

TOPIC_VERIFY_PROMPT = (
    "你是专题总结的校对员，不是作者。用户消息包含【原始聊天记录】和【专题总结初稿】。"
    "逐条对照原文核对：人名是否原样照抄、每个观点是否真的属于所标人物、日期时间是否与消息前缀一致、"
    "「承认/因果/关联」是否有原文直接支持（共现≠关联、玩笑不算承认）、有无编造数字与定性。"
    "只纠错与压缩，不改章节结构、不新增内容、**不得比初稿更长**；"
    "只输出修正后的完整专题总结，不要输出核对说明。"
)


def run_topic_summary(cfg, day_str, feedback, targets=None):
    """专题总结（/retry 里反馈带「专题」时自动进入）：
    复用已有导出记录（目标日 + 前 context_days 天 + 今天，有几份算几份），不重新导出、不消耗配额；
    按日期分段喂给模型，按反馈还原某专题的原文人物观点，生成后双推。"""
    global _CFG
    _CFG = cfg
    log("===== 专题总结启动（%s）=====" % day_str)
    log("专题指令：%s" % feedback[:120])
    tz = datetime.timezone(datetime.timedelta(hours=8))
    d0 = datetime.datetime.strptime(day_str, "%Y-%m-%d").date()
    n_ctx = max(0, int(cfg.get("context_days", 2) or 0))
    want = [(d0 - datetime.timedelta(days=k)).strftime("%Y-%m-%d") for k in range(n_ctx, 0, -1)]
    want.append(day_str)
    today = datetime.datetime.now(tz).date().strftime("%Y-%m-%d")
    if today not in want:
        want.append(today)
    days = []
    for ds in want:
        files = _day_json_files(cfg, ds)
        if not files:
            log("专题素材：%s 无导出记录，跳过" % ds)
            continue
        items = merge_substantive(files)
        if items:
            days.append((ds, items))
    if not days:
        raise RuntimeError("没有可用的导出记录，无法做专题总结（请先跑 /digest）")
    days = _split_next_day(days)  # 「次日」消息挪回真实日期分段
    cap = int(cfg.get("topic_max_items_per_day", 250) or 250)
    days = [(ds, _cap_day_items(its, cap)) for ds, its in days]
    all_items = [it for _ds, its in days for it in its]
    log("专题素材：%d 天（%s ~ %s），实质消息 %d 条，单日上限 %d 条"
        % (len(days), days[0][0], days[-1][0], len(all_items), cap))
    text_block = build_weekly_text_block(cfg.get("channel_name", "price-talk"), days)
    text_block += ("\n\n【专题指令】%s\n"
                   "按上面【输出结构】立即输出该专题的完整总结正文，不要向用户追问、"
                   "不要输出确认或计划；专题对象以上面这条指令为准（可能是某个 SN 编号/子网/事件/人物）。"
                   % feedback)
    digest = call_deepseek(cfg, text_block, system_prompt=TOPIC_SYSTEM_PROMPT)
    digest = sanitize_digest(digest)
    digest = polish_digest(cfg, text_block, digest, verify_prompt=TOPIC_VERIFY_PROMPT)
    digest = compress_digest(cfg, digest, 0, 1400)
    digest, _n = scrub_unsupported_links(digest, all_items)
    log("专题篇幅：%d 字" % len(re.sub(r"\s", "", digest or "")))
    title = "🔍 DTAO price-talk 专题总结 · %s" % day_str
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    try:
        with open(os.path.join(out_dir, "dtao_topic_%s.digest.txt" % day_str), "w", encoding="utf-8") as f:
            f.write("%s\n\n%s\n" % (title, digest))
    except Exception as e:
        log("专题落盘失败（忽略）：%s" % e)
    want_t = [x.lower() for x in (targets or ["feishu", "tg"])]
    if _push_allowed(cfg):
        if "feishu" in want_t:
            try:
                push_feishu(cfg, title, digest)
            except Exception as e:
                log("飞书推送异常：%s" % e)
        if "tg" in want_t:
            try:
                push_telegram(cfg, title, digest)
            except Exception as e:
                log("Telegram 推送异常：%s" % e)
    else:
        log("push_enabled=false，仅打印：\n" + title + "\n" + digest)
    log("===== 专题总结结束 =====")
    return digest


def _latest_export_day(cfg):
    """最近一份导出记录对应的日期（水聊默认取这一天，全程不重新导出）。"""
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    days = []
    for p in glob.glob(os.path.join(out_dir, "dtao_*.json")):
        m = re.search(r"dtao_(\d{4}-\d{2}-\d{2})(?:\.\d+)?\.json$", os.path.basename(p))
        if m:
            days.append(m.group(1))
    return max(days) if days else None


def run_chat_summary(cfg, day_str, days_back=1, targets=None):
    """水聊总结（/水聊 或 pipeline.py chat 触发）：
    只读本地已有导出记录，**不重新导出、不消耗 Discord 配额**，
    把当天被日报过滤掉的闲聊单独整理成一份轻量侧记并推送。
    days_back>1 时向前多取几天（一天一条分段），不足的天数自动跳过。"""
    global _CFG
    _CFG = cfg
    days_back = max(1, min(14, int(days_back or 1)))
    log("===== 水聊总结启动（截至 %s，共 %d 天）=====" % (day_str, days_back))
    log("水聊只读本地已有导出记录，不重新导出聊天记录（不消耗 Discord 导出配额）")
    d0 = datetime.datetime.strptime(day_str, "%Y-%m-%d").date()
    want = [(d0 - datetime.timedelta(days=k)).strftime("%Y-%m-%d")
            for k in range(days_back - 1, -1, -1)]
    days, empty = [], []
    for ds in want:
        files = _day_json_files(cfg, ds)
        if not files:
            empty.append(ds)
            continue
        items = merge_chitchat(files, day_str=ds)
        if items:
            days.append((ds, items))
        else:
            empty.append(ds)
    if not days:
        raise RuntimeError("最近 %d 天没有可用的导出记录（或全是实质讨论、没有水聊）：%s"
                           % (days_back, "、".join(empty)))
    days = _split_next_day(days)          # 昨日导出延伸出的「次日」消息挪回真实日期
    days = [(ds, its) for ds, its in days if its]
    cap = int(cfg.get("chat_max_items", 500) or 500)
    per_day = max(60, cap // max(1, len(days)))
    days = [(ds, _cap_day_items(its, per_day)) for ds, its in days]
    all_items = [it for _ds, its in days for it in its]
    total = len(all_items)
    log("水聊素材：%d 天分段（%s），%d 条，单日上限 %d 条"
        % (len(days), "、".join(ds for ds, _ in days), total, per_day))
    if empty:
        log("以下日期没有可用导出记录，已跳过：%s" % "、".join(empty))
    text_block = build_chat_text_block(cfg.get("channel_name", "price-talk"), days, cfg=cfg)
    digest = call_deepseek(cfg, text_block, system_prompt=CHAT_SYSTEM_PROMPT)
    digest = sanitize_chat(digest)
    digest = polish_digest(cfg, text_block, digest, verify_prompt=CHAT_VERIFY_PROMPT,
                           sanitize_fn=sanitize_chat)
    # 引语归属硬核对（放在压缩之前：修正可能加字，最后再统一压到配额内）
    mm, nf = quote_author_audit(digest, all_items)
    if mm:
        digest = fix_quote_authors(cfg, text_block, digest, mm)
        mm2, _ = quote_author_audit(digest, all_items)
        if mm2:
            log("⚠️ 仍有 %d 处引语归属对不上原文：%s"
                % (len(mm2), "；".join("「%s」应为 %s" % (q, "/".join(a)) for _l, q, a, _m in mm2[:3])))
    if nf:
        log("提示：%d 处引语未在原文逐字找到（多为翻译转述，已记录）：%s"
            % (len(nf), "；".join(q for _l, q in nf[:3])))
    digest = compress_digest(cfg, digest, 0, 1000, system_prompt=CHAT_COMPRESS_PROMPT,
                             sanitize_fn=sanitize_chat,
                             cut_hint="每条要点压到 50 字以内，一条只说一件事；"
                                      "🗣 谁在聊什么最多留 5 条、🔥 最佳梗最多 2 条、🎲 跑题现场最多 2 条；"
                                      "删掉解释性从句与形容词，保留「人名 + 英文原话 → 中文意思」；"
                                      "全部小节标题与英文原话必须保留。")
    log("水聊篇幅：%d 字" % len(re.sub(r"\s", "", digest or "")))
    # 标题按「用户要的那几天」写；跨零点补录的次日消息单独注明，不把标题撑成两天
    span = want[0] if days_back == 1 else "%s~%s" % (want[0], want[-1])
    spill = [ds for ds, _ in days if ds not in want]
    if spill:
        span += "（含 %s 凌晨）" % "、".join(ds[5:] for ds in spill)
    title = "💬 DTAO price-talk 水聊 · %s" % span
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    fname = (("dtao_chat_%s.digest.txt" % want[0]) if days_back == 1
             else ("dtao_chat_%s_%s.digest.txt" % (want[0], want[-1])))
    try:  # 单独落盘，绝不覆盖当日日报
        with open(os.path.join(out_dir, fname), "w", encoding="utf-8") as f:
            f.write("%s\n\n%s\n" % (title, digest))
    except Exception as e:
        log("水聊落盘失败（忽略）：%s" % e)
    want_t = [x.lower() for x in (targets or ["feishu", "tg"])]
    if _push_allowed(cfg):
        if "feishu" in want_t:
            try:
                push_feishu(cfg, title, digest)
            except Exception as e:
                log("飞书推送异常：%s" % e)
        if "tg" in want_t:
            try:
                push_telegram(cfg, title, digest)
            except Exception as e:
                log("Telegram 推送异常：%s" % e)
    else:
        log("push_enabled=false，仅打印：\n" + title + "\n" + digest)
    log("===== 水聊总结结束 =====")
    return digest


# ---- 反馈点名信息点的保真校验 ----------------------------------------
# 事故 2026-11-27：用户 /retry 要求「保留并改写」5GuRL 关于内幕的本人自述，
# 但模型在生成/压缩时两次把这条信息整条挤掉。提示词约束不够稳，这里加代码兜底：
# 反馈明确带「保留/别删/漏掉/写回」信号时，抽取其中的关键锚点词，重总结后核对，
# 缺失则单独生成一条如实改写的要点补回「必读重点」，确保用户点名的信息不丢。
_KEEP_SIGNALS = ("保留", "别删", "不要删", "别漏", "不要漏", "漏掉", "写回", "补回", "加回", "补上")


def _feedback_keep_anchors(feedback):
    """从「要求保留」的反馈里抽取必须出现的锚点词（英文专名/SN 编号/引号内事件词）。"""
    if not any(s in feedback for s in _KEEP_SIGNALS):
        return []
    anchors = []
    # 只取反馈明确点名的专名与中文事件词，避免把引用的英文原文里
    # didn/buy/can 这类通用词当成锚点造成误判（2026-11-27 实测）。
    # 专名：大小写混合或含数字的代号（5GuRL、iuaC、orange 等），纯小写通用词忽略。
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_.]{2,}", feedback):
        if re.search(r"[A-Z]", w) or w.lower() in ("iuac", "orange"):
            anchors.append(w)
    # 钱包地址片段 5GuRLE…iuaC 这类含数字前缀的代号
    for w in re.findall(r"\b\d+[A-Za-z]{3,}\b", feedback):
        anchors.append(w)
    for n in re.findall(r"(?i)\bSN\s*#?\s*(\d{1,3})\b", feedback):
        anchors.append("SN" + n)
    # 中文事件关键词（内幕/传言/自述等 2-4 字实词），只取反馈里明确的几个
    for w in ("内幕", "传言", "自述", "提前获知"):
        if w in feedback:
            anchors.append(w)
    # 去重保序；短词若是某长词的子串（GuRL ⊂ 5GuRL）则丢弃，避免重复锚点
    anchors.sort(key=len, reverse=True)
    out = []
    for a in anchors:
        if a.lower() in [b.lower() for b in out]:      # 完全相同
            continue
        if not any(a.lower() != b.lower() and a.lower() in b.lower() for b in out):
            out.append(a)
    return out


def _ensure_feedback_kept(cfg, text_block, digest, feedback):
    """校验反馈点名的信息点是否还在日报里；丢了就生成一条补回。返回 (digest, 是否补过)。"""
    anchors = _feedback_keep_anchors(feedback)
    if not anchors:
        return digest, False
    # 命中判定：锚点在日报里出现（SN 编号兼容 SN50 / SN 50 / 50）
    def present(a):
        if a.upper().startswith("SN") and a[2:].isdigit():
            return bool(re.search(r"SN\s*#?\s*%s\b" % a[2:], digest, re.I))
        return a.lower() in digest.lower()
    missing = [a for a in anchors if not present(a)]
    if not missing:
        return digest, False
    # 语义覆盖检测：反馈里的核心专名 + 任一事件词已在日报共现 → 模型已按提示词改对，
    # 不再机械补写，避免同一信息重复出现两条（2026-11-27 实测重复问题）。
    cn_event = [a for a in anchors if a in ("内幕", "传言", "自述", "提前获知")]
    proper = [a for a in anchors
              if a not in cn_event and not (a.upper().startswith("SN") and a[2:].isdigit())]
    if cn_event and proper and any(present(p) for p in proper) and any(present(e) for e in cn_event):
        log("反馈保真校验：核心专名+事件词已共现，视为已覆盖，跳过补写")
        return digest, False
    log("反馈保真校验：日报缺失锚点 %s，单独生成一条补回必读重点" % missing)
    patch_prompt = (
        "你在修订一份当天聊天日报。用户明确指出上一版漏掉了一条重要信息，要求保留并改写正确。\n"
        "这条信息的原文与用户的纠正说明如下：\n——用户反馈——\n%s\n——反馈结束——\n"
        "请只输出**一条**简洁的「必读重点」条目（一行，以 - ⚠️ 或 - 📌 开头），"
        "严格按用户纠正后的正确归属与措辞陈述这条信息：同一人就写本人自述，不得写成第三人称推断；"
        "不要输出标题、不要输出其他条目、不要解释。"
    ) % feedback
    try:
        patch = call_llm(cfg, text_block, system_prompt=patch_prompt, tries=2).strip()
        patch = patch.strip("\n").split("\n")[0].strip()
        if patch and not present_marker(patch, missing):
            # 模型补写仍漏关键锚点则放弃机械补，避免写入错误内容
            log("反馈保真补写未覆盖缺失锚点，放弃机械补回（保留原日报）")
            return digest, False
        # 插到「必读重点」小节标题下第一行
        lines = digest.split("\n")
        idx = next((i for i, l in enumerate(lines) if "必读重点" in l), None)
        if idx is None:
            log("反馈保真补写：未找到必读重点小节，放弃")
            return digest, False
        lines.insert(idx + 1, patch)
        log("反馈保真补写完成：%s" % patch[:60])
        return "\n".join(lines), True
    except Exception as e:
        log("反馈保真补写异常（保留原日报）：%s" % e)
        return digest, False


def present_marker(text, anchors):
    """补写条目是否至少覆盖一个此前缺失的锚点（避免写入无关内容）。"""
    t = text.lower()
    for a in anchors:
        if a.lower().startswith("sn") and a[2:].isdigit():
            if re.search(r"SN\s*#?\s*%s\b" % a[2:], t, re.I):
                return True
        elif a.lower() in t:
            return True
    return False


def resummarize_with_feedback(cfg, day_str, feedback, targets=None):
    """按用户反馈重新总结某天日报（复用已有导出，不重新导出、不消耗 Discord 配额）。
    反馈里带「专题」二字时，改走专题总结流程（按专题还原原文人物观点并推送）。
    targets: None=双推；列表可含 "tg"/"feishu" 只推指定渠道。
    返回新 digest 文本。"""
    feedback = (feedback or "").strip()
    if not feedback:
        raise RuntimeError("反馈内容为空")
    if "专题" in feedback:
        return run_topic_summary(cfg, day_str, feedback, targets=targets)
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    sources = [e["json"] for e in _day_exports(cfg, day_str)]
    if not sources:
        raise RuntimeError("%s 还没有导出记录，无法重总结（请先跑 /digest）" % day_str)
    exclude_ids = _overlap_ids_from_prev_day(cfg, day_str, log_fn=log)
    items = merge_substantive(sources, exclude_ids=exclude_ids)
    if not items:
        raise RuntimeError("%s 的导出记录里没有实质消息" % day_str)

    channel_name = cfg.get("channel_name", "price-talk")
    # 与日常总结走同一套背景（前几天聊天 + 聊到的子网档案），避免两条路径上下文不一致
    text_block = _build_full_text_block(cfg, channel_name, day_str, items)
    sys_p = _daily_system_prompt(cfg, FEEDBACK_HINT % feedback)
    log("按用户反馈重总结（%s，%d 条消息）：%s" % (day_str, len(items), feedback[:80]))
    digest = sanitize_digest(call_deepseek(cfg, text_block, system_prompt=sys_p))
    if not _looks_like_daily_body(digest):
        log("反馈重总结正文闸门：生成结果像元说明/残篇（%d 字），用严格指令重试一次…"
            % len(re.sub(r"\s", "", digest or "")))
        digest = sanitize_digest(call_deepseek(
            cfg, text_block, system_prompt=_retry_generation_prompt(sys_p)))
        if not _looks_like_daily_body(digest):
            raise RuntimeError("反馈重总结连续两次未输出完整日报正文，拒绝推送（原报告未被覆盖）")
    digest = polish_digest(cfg, text_block, digest)
    digest, _ = stance_attribution_verify(cfg, text_block, digest, tag="反馈重总结")  # v1.30.57 立场归属专项核查
    polished = digest
    digest = compress_digest(cfg, digest, 0, digest_limit(cfg),
                             sanitize_fn=lambda s: strip_length_tags(s))
    digest = strip_report_meta(digest)
    if _is_meta_review(digest):
        log("反馈重总结压缩后输出元说明，回退到未裁剪完整稿")
        digest = polished
    if not _looks_like_daily_body(digest):
        if _looks_like_daily_body(polished):
            log("反馈重总结压缩后闸门未过，回退到未裁剪完整稿（宁超字数不漏内容）")
            digest = polished
        else:
            raise RuntimeError("反馈重总结压缩后正文闸门：结果像元说明/残篇，拒绝推送（原报告未被覆盖）")
    digest, _ = scrub_unsupported_links(digest, items)
    # v1.30.20：同样保证每个被提到的子网都有「谁对哪个子网什么观点」
    digest, _ = _ensure_subnets_covered(cfg, text_block, digest, subnet_mentions(items), items=items)
    # 反馈点名「保留/别删」的信息点若被模型挤掉，机械补回，避免用户点名的事实丢失
    digest, _patched = _ensure_feedback_kept(cfg, text_block, digest, feedback)
    digest = finalize_daily_digest(digest, log=globals().get("log", print))

    max_per_day, _ = _throttle_cfg(cfg)
    used = len(_day_exports(cfg, day_str))
    t_total = len([t for t in (cfg.get("discord_tokens") or []) if t]) \
        or (1 if cfg.get("discord_token") else 0)
    digest = (digest or "").rstrip() + \
        "\n\n---\n令牌：-/%d · 次数：%d/%d（人工反馈重总结，未重新导出）" % (t_total, used, max_per_day)
    title = "%s · %s（按反馈修订）" % (channel_title(cfg), day_str)
    want = [x.lower() for x in (targets or ["feishu", "tg"])]
    if _push_allowed(cfg):
        if "feishu" in want:
            try:
                push_feishu(cfg, title, digest)
            except Exception as e:
                log("飞书推送异常：%s" % e)
        if "tg" in want:
            try:
                push_telegram(cfg, title, digest)
            except Exception as e:
                log("Telegram 推送异常：%s" % e)
    else:
        log("push_enabled=false，仅打印：\n" + digest)

    try:
        with open(os.path.join(out_dir, "%s_%s.digest.txt" % (channel_key(cfg), day_str)), "w", encoding="utf-8") as f:
            f.write(digest)
        with open(os.path.join(out_dir, "last_digest.txt"), "w", encoding="utf-8") as f:
            f.write(digest)
    except Exception as e:
        log("日报落盘异常（忽略）：%s" % e)
    return digest


# ===== 针对已生成投研报告的问答（v1.30.42）=====
# 用户 /retry 问「SN23日报里提到的phase 4是什么？」时，只读那份报告原文回答，
# 不重跑日报、也不重做整份投研。只基于报告，报告没写就如实说，绝不编造。
_QA_SYSTEM_PROMPT = """你是子网投研助手。用户针对一份**已生成的子网重要事件跟踪报告**提问，请只基于下面提供的报告原文回答。

硬性要求：
1. 中文、简短、通俗，直接回答用户问的名词/事件，不要复述整份报告；
2. **只用报告里写到的事实**：谁、何时、做了什么、金额/进度都照报告说，不编造、不脑补、不从外部知识补充；
3. 报告里确实没有就明说「这份报告里没有提到」，并指出报告里最接近的相关内容，不要硬编；
4. 解释名词时把报告里与该名词相关的原句事实一并说清；
5. 不要输出「根据报告/综上所述」这类元说明，不加免责套话。"""


def research_qa(cfg, sn_arg, question, targets=None):
    """针对某子网最近一份投研报告回答问题（不重跑日报/投研、不重新导出）。

    只读已有报告 body + 一次 LLM 调用，约几秒完成。返回 (title, answer, report_date)。
    """
    import subnet_archive as SA
    sn = SA.resolve_sn(sn_arg, cfg)
    if sn is None:
        raise RuntimeError("认不出子网：%s" % sn_arg)
    arc_dir = SA.get_arc_dir(cfg)
    arc = SA.load_archive(arc_dir, sn) or {}
    reps = [r for r in (arc.get("reports") or []) if r.get("date")]
    if not reps:
        raise RuntimeError("SN%d 还没有投研报告，无法针对报告回答" % sn)
    reps.sort(key=lambda r: r.get("date") or "", reverse=True)
    rep = reps[0]
    body = (rep.get("body") or "").strip()
    if not body:
        # 老档案正文只在 research_*.md，archive.json 只留摘要
        f = rep.get("file") or ""
        if f:
            p = f if os.path.isabs(f) else os.path.join(arc_dir, "SN%d" % sn, os.path.basename(f))
            if os.path.exists(p):
                with open(p, encoding="utf-8") as fh:
                    body = fh.read().strip()
    if not body:
        raise RuntimeError("SN%d 最近报告（%s）正文为空，无法回答" % (sn, rep.get("date")))
    log("报告问答：SN%d 报告（%s，%d 字）回答：%s" %
        (sn, rep.get("date"), len(body), (question or "")[:80]))
    text_block = "【用户问题】%s\n\n【SN%d 重要事件跟踪报告（%s）原文】\n%s" % (
        question, sn, rep.get("date"), body)
    answer = (call_deepseek(cfg, text_block, system_prompt=_QA_SYSTEM_PROMPT) or "").strip()
    if not answer:
        raise RuntimeError("模型未给出回答")
    title = "🔍 SN%d 报告问答（%s）" % (sn, rep.get("date"))
    # None=双推；[] = 只生成不推（测试/预览用）；列表=指定渠道
    want = [x.lower() for x in (["feishu", "tg"] if targets is None else targets)]
    if _push_allowed(cfg):
        if "feishu" in want:
            try:
                push_feishu(cfg, title, answer)
            except Exception as e:
                log("飞书推送异常：%s" % e)
        if "tg" in want:
            try:
                push_telegram(cfg, title, answer)
            except Exception as e:
                log("Telegram 推送异常：%s" % e)
    else:
        log("push_enabled=false，仅打印：\n%s" % answer)
    return title, answer, rep.get("date")


# ===== 针对已生成日报的问答（v1.30.56）=====
# 用户 /retry 问「刚才的日报必读重点第一条，cats称const认可，表述是否正确？
# const表态的原话是什么？」——这类提问针对的是**日报本身的表述**和**当天群聊原话**，
# 答案在日报 + 群聊原文里，不在任何投研报告里。旧逻辑见数字 116 就走 SN116 报告问答，
# 答非所问（问牛答马）。本函数只读当天日报原文 + 当天群聊实质消息作答，不重跑日报/投研。
_DIGEST_QA_SYSTEM_PROMPT = """你是 Discord 群聊日报的问答助手。用户针对**某天已生成的日报**提问，请只基于下面提供的【日报原文】和【当天群聊原文】回答。

硬性要求：
1. 中文、简短、直接回答用户问的问题，不复述整份日报；
2. **核对表述是否正确时，必须回到群聊原文逐字确认**：到底是谁说的、原话怎么讲。若日报把甲的话安到乙头上（张冠李戴）、或把转述写成当事人表态，明确指出「日报这条写错了：实际是 X 说的，原话是……」，并给出正确说法；
3. **用户问某人的原话时**，照抄该人原话（英文原文保留，可附中文意思）并标出说话人；若当天群聊里**没有此人本人的表态原话**，必须明说「当天群聊里没有 X 本人的表态原话」，再列出实际是谁在转述（如 apparently / reportedly / 据称）、原话怎么讲——绝不把别人的转述当成当事人的原话；
4. 严格区分「当事人本人表态」与「他人转述/推测」，区分肯定、否定、反问、玩笑；apparently / I think / seems 这类限定词要原样保留其不确定性；
5. 只用给出的材料，不编造、不用外部知识补充；材料里没有就明说「日报和当天群聊里都没有提到」；
6. 不要输出「根据材料 / 综上所述 / 以下回答」这类元说明，不加免责套话；
7. **核查结论标记（必须输出，放最后一行）**：逐字对照后，若日报这条表述确实写错（张冠李戴/把转述写成当事人表态/原话不符），最后一行输出 `<<<CHECK:wrong>>>`；若日报表述正确、用户质疑不成立，最后一行输出 `<<<CHECK:right>>>`。此标记只供程序判断，回答正文里不要提到它。"""


def digest_qa(cfg, question, day_str=None, targets=None):
    """针对某天已生成日报的提问（表述核查、原话追问等）作答。

    只读：当天日报 digest.txt + 当天群聊实质消息（与日报同一口径，含跨日去重），
    一次 LLM 调用，不重跑日报/投研、不重新导出。返回 (title, answer, day)。

    v1.30.56 规则（用户明确要求）：
      - 核查结论为 right（日报正确、质疑不成立）→ 只输出解释，不重出日报；
      - 核查结论为 wrong（日报确实写错）→ 回答后**自动重出一份日报**（按核查发现改写）。
    模型在回答末行输出 <<<CHECK:right|wrong>>> 标记，这里剥离后据以决策，
    标记不会出现在推送正文里。
    """
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    if not day_str:
        day_str = _latest_digest_date(cfg)
    if not day_str:
        raise RuntimeError("还没有已生成的日报，请先发 /digest 生成一次")
    digest_path = os.path.join(out_dir, "%s_%s.digest.txt" % (channel_key(cfg), day_str))
    if not os.path.exists(digest_path):
        raise RuntimeError("%s 的日报文件不存在，无法问答：%s" % (day_str, digest_path))
    with open(digest_path, encoding="utf-8") as fh:
        digest_body = fh.read().strip()
    if not digest_body:
        raise RuntimeError("%s 的日报正文为空，无法问答" % day_str)

    # 当天群聊原文：与日报同一口径（跨日去重 + 实质消息），保证原话可溯源
    sources = [e["json"] for e in _day_exports(cfg, day_str)]
    raw_lines = []
    try:
        exclude_ids = _overlap_ids_from_prev_day(cfg, day_str, log_fn=log)
        items = merge_substantive(sources, exclude_ids=exclude_ids)
        for _react, _t, _author, _content in items:
            who = _display_name(_author, cfg) if _author else "?"
            c1 = (_content or "").replace("\n", " ").strip()
            if len(c1) > 600:
                c1 = c1[:600] + "…"
            raw_lines.append("[%s] %s：%s" % (_t, who, c1))
    except Exception as e:
        log("日报问答加载群聊原文异常（忽略，仅用日报作答）：%s" % e)
    raw_block = "\n".join(raw_lines) if raw_lines else "（当天群聊原文不可用）"

    log("日报问答：%s（%d 条群聊原文）回答：%s" % (day_str, len(raw_lines), (question or "")[:80]))
    text_block = ("【用户问题】%s\n\n【%s 日报原文】\n%s\n\n"
                  "【%s 当天群聊原文（按时间顺序，作者：原话）】\n%s" % (
                      question, day_str, digest_body, day_str, raw_block))
    raw_answer = (call_deepseek(cfg, text_block, system_prompt=_DIGEST_QA_SYSTEM_PROMPT) or "").strip()
    if not raw_answer:
        raise RuntimeError("模型未给出回答")
    # 剥离核查结论标记：<<<CHECK:right>>>=日报正确只解释；<<<CHECK:wrong>>>=日报确实错要重出
    m = re.search(r"<<<\s*CHECK\s*:\s*(right|wrong)\s*>>>", raw_answer, re.I)
    verdict = (m.group(1).lower() if m else "right")
    answer = re.sub(r"<<<\s*CHECK\s*:\s*(?:right|wrong)\s*>>>", "", raw_answer, flags=re.I).strip()
    if not answer:
        answer = raw_answer  # 极端情况下模型只输出标记，保底不空推
    title = "🔍 日报问答（%s）" % day_str
    want = [x.lower() for x in (["feishu", "tg"] if targets is None else targets)]
    if _push_allowed(cfg):
        if "feishu" in want:
            try:
                push_feishu(cfg, title, answer)
            except Exception as e:
                log("飞书推送异常：%s" % e)
        if "tg" in want:
            try:
                push_telegram(cfg, title, answer)
            except Exception as e:
                log("Telegram 推送异常：%s" % e)
    else:
        log("push_enabled=false，仅打印：\n%s" % answer)

    # 规则：质疑成立（日报确实写错）→ 自动重出一份日报，按核查发现改写。
    if verdict == "wrong":
        log("日报核查结论：原日报确实写错，按规则自动重出一份日报（%s）" % day_str)
        rewrite_fb = ("【日报核查确认原表述有误，必须改正重出】用户质疑：%s\n"
                      "核查发现（按此改写，保留信息点、修正主体/措辞）：%s") % (question, answer)
        try:
            resummarize_with_feedback(cfg, day_str, rewrite_fb, targets=targets)
            log("日报自动重出完成（%s）" % day_str)
        except Exception as e:
            log("日报核查后自动重出失败（不影响已推送的核查解释）：%s" % e)
    else:
        log("日报核查结论：日报表述正确，按规则只回答解释、不重出日报（%s）" % day_str)
    return title, answer, day_str


# 中文 / 英文「昨天 / 最新 / 今天」等别名，统一解析成具体日期，方便 TG 按钮与手输
YESTERDAY_ALIASES = {"昨日", "昨天", "yesterday", "latest", "最新", "y"}
TODAY_ALIASES = {"今日", "今天", "today", "t"}


def _resolve_day_alias(ds, tz):
    """把「昨日 / 今日 / 最新」等别名解析成 YYYY-MM-DD；不是别名则原样返回。"""
    if ds in YESTERDAY_ALIASES:
        yesterday = (datetime.datetime.now(tz) - datetime.timedelta(days=1)).date()
        return yesterday.strftime("%Y-%m-%d")
    if ds in TODAY_ALIASES:
        return datetime.datetime.now(tz).date().strftime("%Y-%m-%d")
    return ds


def _latest_digest_date(cfg):
    """扫描 exports/<频道key>_YYYY-MM-DD.digest.txt，返回最新日期；无则返回 None。

    v1.30.55：正则原来写死 dtao_，导致 rao 频道 glob 到了 rao_*.digest.txt 却
    被正则过滤掉、/repush 最新 永远找不到 rao 日报。改为按 channel_key 动态匹配。
    """
    key = channel_key(cfg)
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    files = glob.glob(os.path.join(out_dir, "%s_*.digest.txt" % key))
    pat = re.compile(r"%s_(\d{4}-\d{2}-\d{2})\.digest\.txt$" % re.escape(key))
    dates = []
    for f in files:
        m = pat.search(f.replace("\\", "/"))
        if m:
            dates.append(m.group(1))
    return max(dates) if dates else None


def _daily_before_dt(day, now, tz):
    """日报导出的结束边界（v1.5.2 起按用户规则调整）：
    - 总结「昨天」（含默认无参跑法）：昨天 00:00 -> **现在**（跨零点补录今晨消息）；
    - 更早的历史日期：仍为该自然日 00:00–24:00（往更早的日期里塞进后续几天的消息没有意义）。"""
    if day == now.date() - datetime.timedelta(days=1):
        return now
    return datetime.datetime(day.year, day.month, day.day, tzinfo=tz) + datetime.timedelta(days=1)


def main(args):
    cfg = load_config()
    apply_channel(cfg, getattr(args, "channel", None))
    # v1.30.55：剥离 force/强刷/重导 开关，设为 cfg 标志供 _plan_digest 绕过本频道节流
    # v1.30.91：同时剥离 nopush，daily 也认（以前只有 community/tg_group/gamma 认）
    extra, force_export, no_push = _strip_force(getattr(args, "extra", None))
    args.extra = extra
    cfg["_force_export"] = force_export
    cfg["_no_push"] = no_push
    if no_push:
        log("本次只生成、不推送（nopush）")
    # v1.30.58：--dtt 标志——本次用 dtt 群消息库导出（群总结命令选 Discord 频道时用），
    # 避免 Discord token 封号风险；不影响 /rao、/digest 的 token 应急路径。
    cfg["_backend_dtt"] = bool(getattr(args, "dtt", False))
    log("===== %s 流水线启动 v%s（半自动 / 手动触发）====="
        % (channel_title(cfg), __version__))
    if force_export:
        log("本次为强制重新导出（force），忽略频道「%s」的 12h 节流" % channel_key(cfg))
    if cfg["_backend_dtt"]:
        log("本次导出后端：dtt 群消息库（不用 Discord token，规避封号风险）")
    global _CFG
    _CFG = cfg
    tz = datetime.timezone(datetime.timedelta(hours=8))  # 默认东八区
    now = datetime.datetime.now(tz)
    if args.extra:
        # 指定日期（可多个，逐日导出并推送）
        for ds in args.extra:
            ds = _resolve_day_alias(ds, tz)
            try:
                d = datetime.datetime.strptime(ds, "%Y-%m-%d").date()
            except Exception:
                log("❌ 无法解析日期：%s（应为 YYYY-MM-DD 或 昨日/最新）" % ds)
                continue
            after_dt = datetime.datetime(d.year, d.month, d.day, tzinfo=tz)
            before_dt = _daily_before_dt(d, now, tz)
            run_one_day(cfg, after_dt, before_dt)
    else:
        # 默认：前一天
        yesterday = (now - datetime.timedelta(days=1))
        after_dt = yesterday.replace(hour=0, minute=0, second=0, microsecond=0)
        before_dt = _daily_before_dt(after_dt.date(), now, tz)
        run_one_day(cfg, after_dt, before_dt)
    log("===== %s 流水线结束 =====" % channel_title(cfg))


def run_repush(cfg, day_str, targets):
    """仅重新推送已生成的某日日报（不重新导出 / 不重新总结），用于补推失败的那一端。"""
    global _CFG
    _CFG = cfg
    out_dir = os.path.join(HERE, cfg.get("output_dir", "exports"))
    digest_path = os.path.join(out_dir, "%s_%s.digest.txt" % (channel_key(cfg), day_str))
    if not os.path.exists(digest_path):
        raise RuntimeError("找不到 %s，无法补推。请先跑过该日的 daily 以生成 digest。" % digest_path)
    with open(digest_path, encoding="utf-8") as f:
        digest = f.read().strip()
    title = "%s · %s" % (channel_title(cfg), day_str)
    if "feishu" in targets:
        try:
            push_feishu(cfg, title, digest)
            log("飞书补推完成：%s" % day_str)
        except Exception as e:
            log("飞书补推异常：%s" % e)
    if "tg" in targets:
        try:
            push_telegram(cfg, title, digest)
            log("Telegram 补推完成：%s" % day_str)
        except Exception as e:
            log("Telegram 补推异常：%s" % e)

# ----------------------------------------------------------------------------
# 周报模式：只汇总 exports/ 下已有的导出记录（不重新导出），最近 N 天，不足 N 天有多少算多少
# ----------------------------------------------------------------------------
def run_weekly(cfg):
    global _CFG
    _CFG = cfg
    log("===== DTAO 周报流水线启动 =====")
    log("周报只读取本地已有导出记录，不重新导出聊天记录（不消耗 Discord 导出配额）")
    tz = datetime.timezone(datetime.timedelta(hours=8))
    today = datetime.datetime.now(tz).date()
    window = int(cfg.get("weekly_days", 7) or 7)          # 最近 N 天（含今天）
    budget = int(cfg.get("weekly_max_items", 500) or 500)  # 送给模型的实质消息总预算
    day_files = []
    for d in range(window - 1, -1, -1):                   # 从最早一天开始，保证时间正序
        ds = (today - datetime.timedelta(days=d)).strftime("%Y-%m-%d")
        files = _day_json_files(cfg, ds)                  # 兼容 dtao_<日>.1.json / .2.json / 旧命名
        if files:
            day_files.append((ds, files))
    if not day_files:
        raise RuntimeError("exports/ 里最近 %d 天没有任何导出记录（dtao_<日期>.N.json），"
                           "先跑几天 daily 再生成周报" % window)
    per_day = max(30, budget // len(day_files))
    days, empty_days = [], []
    for ds, files in day_files:
        items = merge_substantive(files)   # 同一天导出过多次时按「作者+内容」去重
        if not items:
            empty_days.append(ds)
            continue
        days.append((ds, items))
    if not days:
        raise RuntimeError("最近 %d 天的导出记录里没有可汇总的实质消息（%s）"
                           % (window, "、".join(empty_days)))
    # 「次日」消息（昨日导出延伸到今天的部分）挪回真实日期的分段，避免与今天自己的导出重复
    days = _split_next_day(days)
    empty_days = [ds for ds in empty_days if ds not in {d for d, _ in days}]
    days = [(ds, _cap_day_items(its, per_day)) for ds, its in days]
    all_items = [it for _ds, its in days for it in its]
    log("周报覆盖 %d 天（%s ~ %s），实质消息 %d 条，单日上限 %d 条"
        % (len(days), days[0][0], days[-1][0], len(all_items), per_day))
    if empty_days:
        log("以下日期有导出文件但无实质消息，已跳过：%s" % "、".join(empty_days))
    if len(days) < window:
        log("提示：可用天数不足 %d 天，本次按已有 %d 天汇总" % (window, len(days)))
    text_block = build_weekly_text_block(cfg.get("channel_name", "price-talk"), days)
    if all_items:
        digest = call_deepseek(cfg, text_block, system_prompt=WEEKLY_SYSTEM_PROMPT)
        digest = sanitize_digest(digest)
        digest = polish_digest(cfg, text_block, digest, verify_prompt=WEEKLY_VERIFY_PROMPT)
        digest = compress_digest(cfg, digest, 0, 1400)
        digest, _n = scrub_unsupported_links(digest, all_items)
    else:
        digest = "本期无与 Bittensor 子网/重要成员相关的实质讨论。"
    log("周报篇幅：%d 字" % len(re.sub(r"\s", "", digest or "")))
    title = "🤖 DTAO price-talk 周报 · %s~%s" % (days[0][0], days[-1][0])
    try:  # 落盘留档，方便事后核对与 /repush
        with open(os.path.join(HERE, cfg.get("output_dir", "exports"),
                              "dtao_week_%s_%s.digest.txt" % (days[0][0], days[-1][0])),
                  "w", encoding="utf-8") as f:
            f.write("%s\n\n%s\n" % (title, digest))
    except Exception as e:
        log("周报落盘失败（忽略）：%s" % e)
    if _push_allowed(cfg):
        try:
            push_feishu(cfg, title, digest)
        except Exception as e:
            log("飞书推送异常：%s" % e)
        try:
            push_telegram(cfg, title, digest)
        except Exception as e:
            log("Telegram 推送异常：%s" % e)
        # 潜力观察单独生成（不随周报推送，只落盘供 /watch 读取）
        try:
            generate_potential(cfg, "week_%s~%s" % (days[0][0], days[-1][0]), all_items)
        except Exception as e:
            log("潜力观察流程异常（忽略）：%s" % e)
    else:
        log("push_enabled=false，仅打印不推送：\n" + title + "\n" + digest)
    log("===== DTAO 周报流水线结束 =====")

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="DTAO price-talk 半自动流水线")
    ap.add_argument("-V", "--version", action="version",
                    version="DTAO price-talk pipeline v%s" % __version__)
    ap.add_argument("--channel", default="dtao", choices=_CHANNEL_KEYS,
                    help="选频道：dtao（默认，price-talk）/ rao；两频道的导出与状态完全隔离")
    ap.add_argument("--dtt", action="store_true",
                    help="用 dtt 群消息库代替 Discord token 导出（避免封号风险，仅群总结命令选 Discord 频道时用；"
                         "失败时手动 /rao、/digest 走 token 应急）")
    ap.add_argument("mode", nargs="?", default="daily",
                    choices=["daily", "weekly", "repush", "resummarize", "chat", "archive", "research", "research_qa", "digest_qa", "wallet", "community", "community_confirm", "community_reconfirm", "tg_group", "gamma", "challenge", "emission", "emission_rank", "lock_report"],
                    help="daily=导出并推送（可跟日期，省略则前一天）；weekly=周报；"
                         "repush=仅补推已生成的日报（不重导/不重算）；"
                         "resummarize=按反馈重总结（日期 反馈内容 [tg|feishu]）；"
                         "chat=水聊总结（[日期] [天数]，只读已有导出、不重新导出）；"
                         "archive=子网建档（[天数|日期…]，只读已有导出，按子网单独存档）；"
                         "research=子网投研（子网编号/名称 [天数] [tg|feishu]，读档案+全网交叉验证）；"
                         "research_qa=针对已生成投研报告问答（子网 问题 [tg|feishu]，只读报告原文，不重跑）；"
                         "digest_qa=针对已生成日报问答（问题 [日期] [tg|feishu]，只读日报+当天群聊原文，核查表述/追原话）；"
                         "wallet=人工补录回购地址（子网 地址 [备注]，自动归档不会覆盖）；"
                         "community=Bittensor社区消息日报（dtt版）（[昨日|今日|日期] [nopush]，默认昨日；"
                         "取所选日00:00到当前，命令触发不定时；会话失效可用本地凭据自动续期）；"
                         "community_confirm=确认社区日报冲突（日期 SN编号 结论 [confirmed|refuted]）；"
                         "community_reconfirm=按人工确认重推确认版（[日期] [nopush]）；"
                         "gamma=Gamma 情报汇总（[list|snapshot|week|month|detail|cross|crossweek|crossmonth] [SN] [nopush]，默认 list；cross*=机制2跨子网支付）；"
                         "challenge=链上治理权挑战快照（Conviction 所有权争夺：[nopush]）；"
                         "emission=子网排放比例分配（<SN> [nopush]，所有者/矿工/验证者三方比例）；"
                         "emission_rank=全网排放榜（省略=前10榜，跟 SN=单子网 [nopush]，排放没开写排放：关）；"
                         "lock_report=指定子网锁仓明细（<SN> [nopush] [noratio] [norank]，列出全部锁仓行含 owner 自锁、"
                         "发起时间、owner 锁仓比例与全网项目方自锁率排名）")
    ap.add_argument("extra", nargs="*",
                    help="daily: 一个或多个日期 YYYY-MM-DD；repush: 日期 [tg|feishu]（省略则双推）；"
                         "resummarize: 日期 反馈内容 [tg|feishu]；chat: [日期] [天数] [tg|feishu]；"
                         "archive: [天数 N 或 日期…]；research: 子网 [天数] [tg|feishu]；"
                         "research_qa: 子网 问题 [tg|feishu]；"
                         "digest_qa: 问题 [日期 YYYY-MM-DD] [tg|feishu]")
    args = ap.parse_args()
    # v1.30.62（v1.30.63 仅升号触发监听热重载，逻辑不变）：所有非 daily 模式同样需要 cfg。历史上 repush/resummarize 分支
    # 直接引用 cfg 却从未加载，导致 /retry 与 /repush 最新 直接 NameError。
    # 统一在这里加载并应用频道，避免各分支重复 load_config() 覆盖 --channel。
    try:
        cfg = apply_channel(load_config(), args.channel)
        if args.mode == "weekly":
            run_weekly(cfg)
        elif args.mode == "repush":
            if not args.extra:
                raise RuntimeError("repush 需要指定日期，例如：python pipeline.py repush 2026-10-23 tg")
            day = args.extra[0]
            if day in ("最新", "latest"):
                day = _latest_digest_date(cfg)
                if not day:
                    raise RuntimeError("没有可用的日报文件，请先跑 /digest 生成一次。")
            targets = [t for t in args.extra[1:] if t in ("feishu", "tg")] or ["feishu", "tg"]
            run_repush(cfg, day, targets)
        elif args.mode == "resummarize":
            if len(args.extra) < 2:
                raise RuntimeError(
                    "resummarize 需要：日期 反馈内容 [tg|feishu]\n"
                    "例如：python pipeline.py resummarize 2026-10-31 \"Namikaze 运营哪个子网需核实\"")
            day = args.extra[0]
            rest = list(args.extra[1:])
            targets = []
            while rest and rest[-1].lower() in ("feishu", "tg"):
                targets.insert(0, rest.pop().lower())
            feedback = " ".join(rest).strip()
            if not feedback:
                raise RuntimeError("反馈内容为空")
            resummarize_with_feedback(cfg, day, feedback, targets or None)
        elif args.mode == "chat":
            tz = datetime.timezone(datetime.timedelta(hours=8))
            rest = list(args.extra)
            targets = []
            while rest and rest[-1].lower() in ("feishu", "tg"):
                targets.insert(0, rest.pop().lower())
            days_back = 1
            if rest and rest[-1].isdigit():
                days_back = max(1, min(14, int(rest.pop())))
            if rest:
                day = _resolve_day_alias(rest[0], tz)
                try:
                    datetime.datetime.strptime(day, "%Y-%m-%d")
                except Exception:
                    raise RuntimeError("水聊日期无法解析：%s（应为 YYYY-MM-DD / 昨日 / 今日）" % rest[0])
            else:
                day = _latest_export_day(cfg) or _resolve_day_alias("昨日", tz)
            run_chat_summary(cfg, day, days_back, targets or None)
        elif args.mode == "archive":
            # 子网建档：只读本地导出、不耗 Discord 配额；增量幂等（按消息 id 去重）
            import subnet_archive as SA
            rest = list(args.extra)
            tz = datetime.timezone(datetime.timedelta(hours=8))
            days = None
            if rest:
                if rest[0].isdigit():
                    n = max(1, int(rest[0]))
                    all_days = SA.list_export_days(os.path.join(HERE, cfg.get("output_dir", "exports")))
                    days = all_days[-n:]
                    rest = rest[1:]
                else:
                    days = []
                    for a in list(rest):
                        ds = _resolve_day_alias(a, tz)
                        if re.match(r"^\d{4}-\d{2}-\d{2}$", ds or ""):
                            days.append(ds)
                            rest.remove(a)
                    days = days or None
            # 建档顺手补译文（只翻新条目，走缓存），便于后续投研与人工查阅
            def _llm(body, sp=None):
                return call_deepseek(cfg, body, system_prompt=sp)
            _tr = bool(cfg.get("archive_translate", True))
            if not _tr:
                log("archive_translate=false：只建档不翻译")
            r = SA.archive_days(cfg, days, log=log, llm=_llm if _tr else None,
                                translate=_tr)
            log("档案目录：%s" % r["arc_dir"])
            for sn, info in sorted(r["index"]["subnets"].items(),
                                   key=lambda kv: -kv[1]["strong"])[:12]:
                log("  SN%-4s %-22s %4d 条 / %d 人 / %s~%s"
                    % (sn, (info["name"] or "未知")[:22], info["strong"],
                       info["people"], info["first"] or "-", info["last"] or "-"))
        elif args.mode == "wallet":
            # 人工补录回购地址：写进子网档案的 buyback_wallets（source=manual，自动归档不覆盖）
            import subnet_archive as SA
            rest = list(args.extra)
            if len(rest) < 2:
                raise RuntimeError("wallet 需要：子网 地址 [备注]\n"
                                   "例：python pipeline.py wallet 53 5Ccg2rH1x... 'engy 回购钱包（已链上核对）'")
            sn = SA.resolve_sn(rest[0], cfg)
            if sn is None:
                raise RuntimeError("无法识别子网：%s" % rest[0])
            addr = rest[1]
            note = " ".join(rest[2:]).strip("'\"")
            SA.add_manual_wallet(SA.get_arc_dir(cfg), sn, addr, note=note, log=log)
        elif args.mode == "community":
            # 社区消息日报：取 dtt 多平台关键词监控 -> 按 SN 分组总结 -> 落档 -> 双推
            import community_digest as CD
            rest = list(args.extra)
            push = not cfg.get("_no_push")   # v1.30.91：nopush 已在 main 入口剥离，统一读 cfg 标志
            if rest:
                day = _resolve_day_alias(rest[0], datetime.timezone(datetime.timedelta(hours=8)))
            else:
                day = (datetime.datetime.now(
                    datetime.timezone(datetime.timedelta(hours=8)))
                    - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            res = CD.run_community_day(cfg, day, log=log, push=push)
            log("社区日报完成：%s（%d 条消息，%d 个子网落档）"
                % (day, res.get("total", 0), res.get("archived_sn", 0)))
        elif args.mode == "tg_group":
            # TG 群消息日报：取 dtt 管理员群消息库 -> 严格相关筛选 -> 按群总结 -> 落档 -> 双推
            # 与关键词社区日报（community）完全隔离：独立数据源/提示词/文件/命令。
            import tg_group_digest as TGD
            rest = list(args.extra)
            push = not cfg.get("_no_push")   # v1.30.91：nopush 已在 main 入口剥离，统一读 cfg 标志
            # 参数：day 与 group_id 顺序不敏感。group_id 为纯数字长串（TG 群 ID）。
            day, group_id = None, None
            for x in rest:
                if re.fullmatch(r"\d{6,15}", str(x)):
                    group_id = str(x)
                elif day is None:
                    day = _resolve_day_alias(x, datetime.timezone(datetime.timedelta(hours=8)))
            if day is None:
                day = (datetime.datetime.now(
                    datetime.timezone(datetime.timedelta(hours=8)))
                    - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            res = TGD.run_tg_group_day(cfg, day, log=log, push=push, group_id=group_id)
            st = res.get("stats") or {}
            scope = ("【%s】" % res.get("group_name")) if res.get("group_name") else ""
            log("TG群日报完成：%s%s（群消息 %d 条，严格相关 %d 条，%d 个子网落档）"
                % (day, scope, res.get("total", 0), st.get("related", 0),
                   res.get("archived_sn", 0)))
            if res.get("stale"):
                log("TG群数据源停更：%s" % (res.get("digest") or "")[:220])
        elif args.mode == "gamma":
            # Gamma 情报汇总（taostats 链上数据）。
            # 机制1：list/snapshot/week/month/detail；机制2：cross/crossweek/crossmonth。
            # 用法：gamma [list|snapshot|week|month|detail|cross|crossweek|crossmonth] [SN] [nopush]
            import gamma_intel as GI
            rest = list(args.extra)
            push = not cfg.get("_no_push")   # v1.30.91：nopush 已在 main 入口剥离，统一读 cfg 标志
            action = rest[0].lower() if rest else "list"
            known = ("list", "snapshot", "week", "month", "detail",
                     "cross", "crossweek", "crossmonth", "crossdetail")
            if action not in known:
                # 第一个参数不是已知动作时，当作 SN 编号 → 单子网明细
                action, sn = "detail", action
            else:
                sn = None
            if sn is None:
                for x in rest[1:]:
                    m = re.fullmatch(r"(?:sn)?(\d{1,4})", x, re.IGNORECASE)
                    if m:
                        sn = int(m.group(1))
                        break
            if action == "detail" and sn is None:
                raise RuntimeError("gamma detail 需要指定 SN 编号，例如：python pipeline.py gamma detail 51")
            if action == "crossdetail" and sn is None:
                raise RuntimeError("gamma crossdetail 需要指定源子网 SN 编号，例如：python pipeline.py gamma crossdetail 120")
            res = GI.run_gamma(cfg, action, sn=sn, log=log, push=push)
            log("Gamma 情报完成：%s（%s）" % (action, "成功" if res.get("ok") else res.get("error")))
            if not res.get("ok"):
                log("Gamma 查询失败明细：%s" % res.get("error"))
        elif args.mode == "challenge":
            # 链上治理权挑战（Conviction 所有权争夺）。
            # 用法：challenge [SN] [nopush]；带 SN 只查该子网（未达门槛也展示进度）；nopush 只生成不推送。
            import challenge_intel as CI
            push = not cfg.get("_no_push")   # v1.30.91：nopush 已在 main 入口剥离，统一读 cfg 标志
            rest = list(args.extra)
            netuid = None
            for x in rest:
                m = re.fullmatch(r"(?:sn)?(\d{1,4})", x.strip().lower())
                if m:
                    netuid = int(m.group(1))
                    break
            res = CI.run_challenge(cfg, push=push, log=log, netuid=netuid)
            if not res.get("ok"):
                log("治理权挑战查询失败明细：%s" % res.get("error"))
        elif args.mode == "emission":
            # 子网排放比例分配查询（/排放 SN）：所有者/矿工/验证者三方比例。
            # 用法：emission <SN> [nopush]；SN 必填，nopush 只生成不推送。
            import emission_intel as EI
            push = not cfg.get("_no_push")   # v1.30.91：nopush 已在 main 入口剥离，统一读 cfg 标志
            rest = list(args.extra)
            sn = None
            for x in rest:
                m = re.fullmatch(r"(?:sn)?(\d{1,4})", x, re.IGNORECASE)
                if m:
                    sn = int(m.group(1))
                    break
            if sn is None:
                raise RuntimeError("emission 需要指定子网编号，例如：python pipeline.py emission 50")
            res = EI.run_emission(cfg, sn, push=push, log=log)
            if not res.get("ok"):
                log("排放比例查询失败明细：%s" % res.get("error"))
        elif args.mode == "emission_rank":
            # 全网排放榜查询（v1.30.75 / 规则 v1.81）：
            #   emission_rank            → 前 10 排放子网（编号+名称+排放比例）
            #   emission_rank <SN>       → 单子网（含排放开关，没开写「排放：关」）
            #   末尾 nopush              → 只生成不推送
            import emission_rank as ER
            push = not cfg.get("_no_push")   # v1.30.91：nopush 已在 main 入口剥离，统一读 cfg 标志
            rest = list(args.extra)
            sn = None
            for x in rest:
                m = re.fullmatch(r"(?:sn)?(\d{1,4})", x, re.IGNORECASE)
                if m:
                    sn = int(m.group(1))
                    break
            res = ER.run_emission_rank(cfg, sn=sn, push=push, log=log)
            if not res.get("ok"):
                log("排放榜查询失败明细：%s" % res.get("error"))
        elif args.mode == "lock_report":
            # 指定子网锁仓明细（v1.30.77 / /锁仓 <SN>）：
            # 列出该子网 conviction 表的**每一行**锁仓（含 owner 自锁、含未达门槛的），
            # 并反推每笔锁仓的发起时间。与 challenge 的区别：challenge 只报「挑战进度」
            # （过滤 owner 自锁 + 过滤未达门槛），lock_report 不做任何过滤。
            import lock_report as LR
            push = not cfg.get("_no_push")   # v1.30.91：nopush 已在 main 入口剥离，统一读 cfg 标志
            # noratio（v1.30.80）：跳过 owner 锁仓比例那段约 20 次额外请求
            with_ratio = not any(x.lower() in ("noratio", "--no-ratio") for x in args.extra)
            # norank（v1.30.82 起）：跳过全网项目方自锁率排名那段
            # （v1.30.84 改为逐个子网精确查询 owner 持仓，约等于子网数 120 次请求，
            #  耗时 1~2 分钟；赶时间或在限流时段建议带 norank）
            with_rank = not any(x.lower() in ("norank", "--no-rank") for x in args.extra)
            rest = [x for x in args.extra
                    if x.lower() not in ("nopush", "--no-push", "noratio", "--no-ratio",
                                         "norank", "--no-rank")]
            sn = None
            for x in rest:
                m = re.fullmatch(r"(?:sn)?(\d{1,4})", x, re.IGNORECASE)
                if m:
                    sn = int(m.group(1))
                    break
            if sn is None:
                raise RuntimeError("lock_report 需要指定子网编号，例如：python pipeline.py lock_report 43")
            res = LR.run_lock_report(cfg, sn, push=push, log=log, with_ratio=with_ratio,
                                     with_rank=with_rank)
            if not res.get("ok"):
                log("锁仓明细查询失败明细：%s" % res.get("error"))
        elif args.mode == "community_confirm":
            # 人工确认社区日报的某条冲突：写入对应子网档案 community_digests[].confirm
            # 用法：community_confirm 日期 SN编号 结论 [confirmed|refuted]
            #   例：community_confirm 2026-11-21 55 收入数字属实，已查链上确认
            import subnet_archive as SA
            rest = list(args.extra)
            if len(rest) < 3:
                raise RuntimeError("community_confirm 需要：日期 SN编号 结论 [confirmed|refuted]，"
                                   "例如：python pipeline.py community_confirm 2026-11-21 55 收入属实")
            day = _resolve_day_alias(rest[0], datetime.timezone(datetime.timedelta(hours=8)))
            sn = rest[1]
            if not re.match(r"^\d{1,4}$", sn):
                raise RuntimeError("SN 编号必须是数字，收到：%s" % sn)
            status = "confirmed"
            note_tokens = rest[2:]
            if note_tokens and note_tokens[-1].lower() in ("confirmed", "refuted", "confirm", "refute", "推翻", "不实"):
                status = "refuted" if note_tokens[-1].lower() in ("refuted", "refute", "推翻", "不实") else "confirmed"
                note_tokens = note_tokens[:-1]
            note = " ".join(note_tokens).strip("'\"")
            if not note:
                raise RuntimeError("确认结论（批注）不能为空")
            SA.confirm_community_digest(cfg, day, int(sn), note, status=status, log=log)
            tag = "已核实" if status == "confirmed" else "已推翻"
            log("社区冲突人工确认完成：%s SN%s %s（%s）" % (day, sn, tag, note[:80]))
        elif args.mode == "community_reconfirm":
            # 按档案人工确认重推社区日报确认版（不重新取数/不调 AI）
            import community_digest as CD
            rest = list(args.extra)
            push = not cfg.get("_no_push")   # v1.30.91：nopush 已在 main 入口剥离，统一读 cfg 标志
            day = _resolve_day_alias(rest[0], datetime.timezone(datetime.timedelta(hours=8))) if rest else \
                  (datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
                   - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            res = CD.push_confirmed_version(cfg, day, log=log, push=push)
            if res.get("ok"):
                log("社区确认版重推完成：%s（%d 处已人工确认）" % (day, res.get("confirmed_count", 0)))
            else:
                log("社区确认版重推跳过：%s" % res.get("reason"))
        elif args.mode == "research":
            # 子网投研：读本地档案 + 全网抓取交叉验证，生成重要事件跟踪报告
            import subnet_research as SR
            rest = list(args.extra)
            targets = []
            while rest and rest[-1].lower() in ("feishu", "tg"):
                targets.insert(0, rest.pop().lower())
            # 关键顺序：**第一个 token 永远是子网**（"29" 本身是数字，不能当回看天数吃掉），
            # 只有第二个及之后的纯数字才是天数。历史坑：/投研 29 被解析成"没给子网"。
            if not rest:
                raise RuntimeError("research 需要指定子网，例如：python pipeline.py research 29")
            # 剩下的全部当作用户反馈（来自 TG `/retry 127 已改名为 Zils`）。
            # 分隔符用 `~fb`：argparse 会把以 `-` 开头的 token 当成选项，
            # `--fb` 会被直接拒掉（实测 unrecognized arguments），`~fb` 安全。
            feedback = ""
            # 兼容两种写法：`research 71 ~fb 反馈内容`（分开传）与
            # `research 71 "~fb 反馈内容"`（整段被引号包成一个 argv）。
            # 后者以前识别不到，feedback 静默变空 —— 用户明明给了官推和链接，
            # 报告却当成没给（2027-01-02 SN71 实测：`含用户提供 0 条`）。
            for _i, _tok in enumerate(rest):
                if _tok == "~fb":
                    feedback = " ".join(rest[_i + 1:]).strip()
                    rest = rest[:_i]
                    break
                if _tok.startswith("~fb"):
                    feedback = (" ".join([_tok[3:].strip()] + rest[_i + 1:])).strip()
                    rest = rest[:_i]
                    break
            sn_arg = rest.pop(0) if rest else ""
            if not sn_arg:
                raise RuntimeError("research 需要指定子网，例如：python pipeline.py research 29")
            days_n = int(cfg.get("research_days", 14) or 14)
            if rest and rest[0].isdigit():
                days_n = max(3, min(60, int(rest.pop(0))))
            if feedback:
                log("投研将按用户反馈修正：%s" % feedback[:120])
            title, digest, path = SR.run_research(cfg, sn_arg, targets or None,
                                                 days=days_n, log=log, feedback=feedback)
            log("投研报告：%s" % path)
        elif args.mode == "research_qa":
            # 针对已生成投研报告的提问：只读报告原文回答，不重跑日报/投研
            rest = list(args.extra)
            targets = []
            while rest and rest[-1].lower() in ("feishu", "tg"):
                targets.insert(0, rest.pop().lower())
            if len(rest) < 2:
                raise RuntimeError("research_qa 需要：子网 问题，例如："
                                   "python pipeline.py research_qa 23 \"phase 4 是什么\"")
            sn_arg = rest.pop(0)
            question = " ".join(rest).strip()
            if not question:
                raise RuntimeError("research_qa 问题为空")
            title, answer, rpt_day = research_qa(cfg, sn_arg, question, targets or None)
            log("报告问答完成：%s（报告 %s）" % (title, rpt_day))
        elif args.mode == "digest_qa":
            # 针对已生成日报的提问：只读日报原文+当天群聊原文作答，不重跑日报/投研
            rest = list(args.extra)
            targets = []
            while rest and rest[-1].lower() in ("feishu", "tg"):
                targets.insert(0, rest.pop().lower())
            day_str = None
            if rest and re.match(r"^\d{4}-\d{2}-\d{2}$", rest[0]):
                day_str = rest.pop(0)
            question = " ".join(rest).strip()
            if not question:
                raise RuntimeError("digest_qa 需要问题，例如："
                                   "python pipeline.py digest_qa \"cats称const认可，表述是否正确\"")
            title, answer, qa_day = digest_qa(cfg, question, day_str, targets or None)
            log("日报问答完成：%s（日报 %s）" % (title, qa_day))
        else:
            main(args)
    except BaseException as e:
        # 连 KeyboardInterrupt / 编码错误等非 Exception 也一并记录，绝不再静默退出
        import traceback as _tb
        _stack = _tb.format_exc()
        log("❌ 流水线失败：%s\n%s" % (e, _stack))
        # 失败时也尝试推送告警
        try:
            cfg = load_config()  # 告警兜底：入口配置加载失败时也要尝试推送
            alert = "❌ DTAO 流水线 %s 执行失败：\n%s" % (
                datetime.datetime.now().strftime("%Y-%m-%d"), e)
            if _push_allowed(cfg):
                try:
                    push_feishu(cfg, "❌ DTAO 流水线失败", alert)
                except Exception:
                    pass
                try:
                    push_telegram(cfg, "❌ DTAO 流水线失败", alert)
                except Exception:
                    pass
        except Exception:
            pass
        sys.exit(1)
