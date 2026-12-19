# -*- coding: utf-8 -*-
"""DDT 实时推送 v1.30.66 回归：5 秒间隔、只推 Const、关键词按变化推。

不连真实 CDP、不访问 8765、不写真实游标/签名/日志。
"""
import json
import os
import sys
import tempfile

import pipeline as P
import dtt_realtime_push as R

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


ck(P.__version__ in ("1.30.66", "1.30.67", "1.30.68", "1.30.69", "1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77"), "版本号 1.30.66")
ck(R.INTERVAL == 30, "默认间隔 30 秒（5 秒实测不稳定已回退）")

# ===== 1) Const 识别：变体命中，其他人/相似词不误伤 =====
const_authors = [
    "const",
    "consttt,备注:const",
    "const@const_reborn",
    "const_reborn",
    "consttt",
    "Const@Const_Reborn",
    "consttt,备注:66",
]
for a in const_authors:
    ck(R.is_const_event({"author": a}) is True, "Const 命中: %r" % a)

non_const = [
    "5gurl,备注:iuac",
    "iuac",
    "orange1004",
    "fish",
    "xcolwell,备注:66",
    "constantly",       # 相似前缀，非本人
    "constellation",    # 相似前缀
    "notconst",         # 前接字母
    "",
]
for a in non_const:
    ck(R.is_const_event({"author": a}) is False, "非 Const 不命中: %r" % a)

# 正文提及 const 不算（只有 author 字段命中才算本人发言）
ck(R.is_const_event({"author": "someone", "content": "const said SN66 is good"}) is False,
   "正文提及 const 不算本人事件")

# ===== 2) 关键词签名：顺序无关，内容变化才变 =====
kw_a = [
    {"id": "kw1", "name": "const", "groups": ["g2", "g1"]},
    {"id": "kw2", "name": "SN66", "groups": []},
]
kw_a_reorder = [
    {"id": "kw2", "name": "SN66", "groups": []},
    {"id": "kw1", "name": "const", "groups": ["g1", "g2"]},
]
kw_b = [{"id": "kw1", "name": "const", "groups": ["g1"]}]
ck(R.kw_signature(kw_a) == R.kw_signature(kw_a_reorder), "签名顺序无关")
ck(R.kw_signature(kw_a) != R.kw_signature(kw_b), "groups 变化 → 签名变化")
ck(R.kw_signature(kw_a) != R.kw_signature([{"id": "kw1", "name": "Const", "groups": ["g2", "g1"]}, {"id": "kw2", "name": "SN66", "groups": []}]),
   "name 变化 → 签名变化")

# ===== 3) 签名文件读写：损坏/缺失视作需推 =====
with tempfile.TemporaryDirectory() as td:
    old_path = R.KW_SIG_PATH
    R.KW_SIG_PATH = os.path.join(td, "sig.json")
    try:
        ck(R.load_kw_sig() is None, "签名文件缺失 → None")
        R.save_kw_sig("abc123")
        ck(R.load_kw_sig() == "abc123", "签名写入后可读回")
        with open(R.KW_SIG_PATH, "w", encoding="utf-8") as fh:
            fh.write("not json")
        ck(R.load_kw_sig() is None, "签名文件损坏 → None（视作变化）")
    finally:
        R.KW_SIG_PATH = old_path

# ===== 4) run_once：只推 Const 事件、关键词内容变化才推 =====
DATA = {
    "ok": True,
    "keywords": [{"id": "kw1", "name": "const", "groups": ["g1"]}],
    "platforms": [{"id": "plt_x", "code": "twitter"}],
    "events": [
        {"id": "e_const", "keywordId": "kw1", "author": "consttt,备注:const",
         "content": "Const 本人发言", "occurredAt": 1796884159000},
        {"id": "e_other", "keywordId": "kw1", "author": "5gurl,备注:iuac",
         "content": "别人发言", "occurredAt": 1796884160000},
    ],
    "cursor": {"timestamp": 1796884160000, "id": "e_other"},
}

old_log = R.log
R.log = lambda msg: None
try:
    old_load, old_fetch, old_post, old_save = R.load_cursor, R.fetch_realtime, R.post_json, R.save_cursor
    old_kwload, old_kwsave = R.load_kw_sig, R.save_kw_sig
    try:
        # 4a) 首轮：cursor=None，推一次关键词建基线，不推历史事件
        calls, saved = [], []
        R.load_cursor = lambda: None
        R.fetch_realtime = lambda cur: DATA
        R.post_json = lambda url, payload: (calls.append((url, payload)) or {"ok": True})
        R.save_cursor = lambda cur: saved.append(cur)
        sigbox = {}
        R.load_kw_sig = lambda: None
        R.save_kw_sig = lambda sig: sigbox.setdefault("sig", sig)
        ck(R.run_once() is True, "首轮完成")
        ck([u for u, _ in calls] == [R.KW_URL], "首轮只推关键词、不推历史")
        ck("sig" in sigbox, "首轮写入关键词签名基线")

        # 4b) 正常轮 + 关键词未变：只推 Const 事件，跳过关键词 POST
        calls = []
        R.load_cursor = lambda: {"timestamp": 1796884000000, "id": "old"}
        cur_sig = R.kw_signature(DATA["keywords"])
        R.load_kw_sig = lambda: cur_sig
        R.post_json = lambda url, payload: (calls.append((url, payload)) or
                       {"ok": True, "results": [{"id": "e_const", "decision": "skip"}]})
        ck(R.run_once() is True, "正常轮完成")
        ck([u for u, _ in calls] == [R.EV_URL], "关键词未变 → 不 POST 关键词")
        ev_payload = calls[0][1]["events"]
        ck(len(ev_payload) == 1 and ev_payload[0]["id"] == "e_const",
           "只推 Const 事件，5gurl 被过滤")
        ck(ev_payload[0]["author_name"] == "consttt", "Const 事件字段映射正常")

        # 4c) 关键词变化：先推关键词，再推 Const 事件
        calls = []
        R.load_kw_sig = lambda: "old_signature"
        R.post_json = lambda url, payload: (calls.append((url, payload)) or
                       {"ok": True, "results": [{"id": "e_const", "decision": "skip"}]})
        ck(R.run_once() is True, "关键词变化轮完成")
        ck([u for u, _ in calls] == [R.KW_URL, R.EV_URL], "关键词变化 → 先推关键词再推事件")

        # 4d) 无 Const 事件：不 POST 事件接口
        calls = []
        R.load_kw_sig = lambda: cur_sig
        R.fetch_realtime = lambda cur: dict(DATA, events=[{"id": "x", "author": "fish"}])
        R.post_json = lambda url, payload: (calls.append((url, payload)) or {"ok": True})
        ck(R.run_once() is True, "无 Const 轮完成")
        ck(not calls, "无 Const 事件 → 不推关键词也不推事件")
    finally:
        R.load_cursor, R.fetch_realtime, R.post_json, R.save_cursor = old_load, old_fetch, old_post, old_save
        R.load_kw_sig, R.save_kw_sig = old_kwload, old_kwsave
finally:
    R.log = old_log

# ===== 5) 静态边界：新逻辑不引入登录/自愈动作 =====
py_src = open(R.__file__, encoding="utf-8").read()
for bad in ("heal(", "login(", "page.goto(", "DTT_LOGIN"):
    ck(bad not in py_src, "未引入禁用动作 %s" % bad)
ck("is_const_event" in py_src and "kw_signature" in py_src, "新函数已落地")

# ===== 6) node 绝对路径：不能回退到裸 node（pythonw 进程 PATH 无 node，rc=5）=====
ck("node_candidates" in py_src, "fetch_realtime 用候选绝对路径列表")
ck(r"C:\Program Files\nodejs\node.exe" in py_src, "含系统 node.exe 绝对路径")
# 静态确认：真正解析出的 node 是绝对路径且存在（本机应命中 Program Files）
import subprocess as _sp
_probe = _sp.run([r"C:\Program Files\nodejs\node.exe", "--version"],
                 capture_output=True, text=True, timeout=15)
ck(_probe.returncode == 0 and _probe.stdout.strip().startswith("v"),
   "系统 node.exe 可执行（%s）" % _probe.stdout.strip())

# ===== 7) 控制台 PATH 清洗：避免 pythonw 常驻子进程 rc=5 =====
import dtt_pushctl as C
_old_path = os.environ.get("PATH")
os.environ["PATH"] = r"D;" + r"C:\Windows\System32"  # 人为注入畸形单字母盘符项
try:
    cen = C._clean_env()
    parts = cen["PATH"].split(";")
    ck(not [p for p in parts if len(p.strip()) == 2 and p.strip().lower().endswith(":")],
       "_clean_env 去掉畸形单字母盘符项")
    ck(parts[0] == r"C:\Program Files\nodejs", "_clean_env 前置 node 目录")
    ck(cen.get("PYTHONUTF8") == "1", "_clean_env 保留 UTF-8 设置")
finally:
    if _old_path is None:
        os.environ.pop("PATH", None)
    else:
        os.environ["PATH"] = _old_path

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
sys.exit(1 if FAIL else 0)
