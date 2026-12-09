#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.53 回归：新增 rao 频道导出与总结，规则复用 price-talk、数据完全隔离。"""
import io
import json
import os
import tempfile

import pipeline as P

FAIL = []
PASS = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    (PASS if cond else FAIL).append(name)


# ---- 1) 默认行为不变：老配置（无 channels）仍按 dtao 走 ----
old_cfg = {"channel_id": "1341812134807343114", "channel_name": "price-talk", "output_dir": "exports"}
P.apply_channel(old_cfg, None)
check("默认 key=dtao", P.channel_key(old_cfg) == "dtao")
check("默认标题不变", P.channel_title(old_cfg) == "🤖 DTAO price-talk 日报")
check("默认状态文件不变", os.path.basename(P._digest_state_path(old_cfg)) == "_digest_state.json")
check("默认导出文件名不变", os.path.basename(P._export_json_path(old_cfg, "2026-12-09", 1)) == "dtao_2026-12-09.1.json")
check("默认 digest 文件名不变", P._is_dc_daily_title("🤖 DTAO price-talk 日报 · 2026-12-09") is True)

# ---- 2) rao 频道配置与隔离 ----
cfg = P.load_config()
check("config 含 channels.rao", (cfg.get("channels") or {}).get("rao", {}).get("channel_id") == "1230665820859007039")
r = P.apply_channel(json.loads(json.dumps(cfg)), "rao")
check("rao key", P.channel_key(r) == "rao")
check("rao channel_id 覆盖", r["channel_id"] == "1230665820859007039")
check("rao 标题", "RAO" in P.channel_title(r))
check("rao 状态独立", os.path.basename(P._digest_state_path(r)) == "_digest_state_rao.json")
check("rao 导出文件独立", os.path.basename(P._export_json_path(r, "2026-12-09", 1)) == "rao_2026-12-09.1.json")
check("rao digest 白名单", P._is_dc_daily_title("🤖 RAO 日报 · 2026-12-09") is True)
check("其它日报仍排除", P._is_dc_daily_title("🌐 Bittensor 社区消息日报（dtt版）· 2026-12-09") is False)
check("rao 日期解析", P._day_str_of("rao_2026-12-09.2.json") == "2026-12-09")
check("dtao 日期解析未坏", P._day_str_of("dtao_2026-12-09.json") == "2026-12-09")

# ---- 3) 总结规则与 price-talk 一字不差，只换频道名 ----
sp_rao = P._daily_system_prompt(r)
sp_dtao = P._daily_system_prompt(old_cfg)
check("提示词只换频道名", sp_rao.replace("RAO - rao", "DTAO - price-talk") == sp_dtao)
check("提示词规则完整", all(k in sp_rao for k in ("【内容边界】", "【输出结构", "🔥 必读重点", "👥 重要人物观点")))

# ---- 4) 文件列表不串频道（临时目录） ----
with tempfile.TemporaryDirectory() as td:
    for fn in ("rao_2026-12-09.1.json", "dtao_2026-12-09.1.json"):
        with io.open(os.path.join(td, fn), "w", encoding="utf-8") as f:
            f.write("{}")
    rc = dict(r, output_dir=td)
    dc = dict(old_cfg, output_dir=td)
    orig_here = P.HERE
    try:
        P.HERE = td
        got_r = [os.path.basename(p) for p in P._day_json_files(rc, "2026-12-09")]
        got_d = [os.path.basename(p) for p in P._day_json_files(dc, "2026-12-09")]
    finally:
        P.HERE = orig_here
    check("rao 只读 rao 文件", got_r == ["rao_2026-12-09.1.json"])
    check("dtao 只读 dtao 文件", got_d == ["dtao_2026-12-09.1.json"])

# ---- 5) TG 命令与文档同步（源码文本检查） ----
tg = io.open(os.path.join(P.HERE, "tg_listener.py"), encoding="utf-8").read()
check("TG 命令分派", 'cmd in ("rao", "rao日报", "rao_daily")' in tg)
check("TG 帮助", "/rao RAO频道日报" in tg)
check("TG 键盘", '"/rao 昨日"' in tg)
check("BotFather 命令", "rao - RAO频道日报" in
      io.open(os.path.join(P.HERE, "botfather_commands.txt"), encoding="utf-8").read())
ex = json.load(io.open(os.path.join(P.HERE, "config.example.json"), encoding="utf-8"))
check("示例配置可复制", (ex.get("channels") or {}).get("rao", {}).get("channel_id") == "1230665820859007039")

# ---- 6) 潜力观察文件也按频道隔离（避免 /watch 串数据） ----
check("rao watchlist 文件名", P._watch_paths(r, "2026-12-09") ==
      ("watchlist_rao_2026-12-09.txt", "watchlist_rao_all.md"))
check("dtao watchlist 文件名不变", P._watch_paths(old_cfg, "2026-12-09") ==
      ("watchlist_2026-12-09.txt", "watchlist_all.md"))
with tempfile.TemporaryDirectory() as td:
    wdir = os.path.join(td, "exports")
    os.makedirs(wdir)
    for fn in ("watchlist_2026-12-09.txt", "watchlist_rao_2026-12-09.txt", "watchlist_all.md"):
        io.open(os.path.join(wdir, fn), "w", encoding="utf-8").write("x")
    orig_here = P.HERE
    try:
        P.HERE = td
        got_r = [os.path.basename(p) for p in P._watch_files(r)]
        got_d = [os.path.basename(p) for p in P._watch_files(old_cfg)]
    finally:
        P.HERE = orig_here
    check("rao /watch 只读 rao", got_r == ["watchlist_rao_2026-12-09.txt"])
    check("dtao /watch 不读 rao", got_d == ["watchlist_2026-12-09.txt"])

# ---- 7) 未知频道拒绝（避免静默用错频道） ----
try:
    P.apply_channel(json.loads(json.dumps(cfg)), "unknown")
    check("未知频道拒绝", False)
except RuntimeError:
    check("未知频道拒绝", True)

print("\n==== %d passed, %d failed ====" % (len(PASS), len(FAIL)))
if FAIL:
    raise SystemExit("FAILED: " + ", ".join(FAIL))
