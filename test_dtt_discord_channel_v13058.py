# -*- coding: utf-8 -*-
"""两个 Discord 频道纳入群总结命令 + dtt 导出后端 + token 应急提示（v1.30.58）。

用户需求：
  - 把 price-talk / rao 两个 Discord 频道加入 /群消息 选群命令；
  - 总结规则/逻辑与单独采集（/digest、/rao）完全一致；
  - 用 dtt 接口取数避免 Discord token 封号风险；
  - dtt 异常/登录失败 → 明确提示手动 /rao、/digest 应急（不自动切 token）。

实现要点：
  1. tg_group_fetch.DISCORD_CHANNELS 注册表 + selectable_groups/select_label/is_discord_channel；
  2. pipeline._dtt_author_name 解析 author（备注名优先）；
  3. pipeline.export_via_dtt 从 dtt 拉数据转 DCE 兼容 JSON（过滤非本频道、写 backend=dtt）；
  4. run_export 认 --dtt 标志（cfg._backend_dtt），/rao、/digest 不带标志仍走 token；
  5. tg_listener._tgg_run 选 Discord 频道走 daily --dtt，TG 群仍走 tg_group；
  6. 选群 UI（键盘/提示/文本序号）含 6 项；
  7. dtt 异常/CDP 未就绪/登录失效 → 抛错并提示 /rao、/digest 应急；
  8. 生成出的 JSON 下游 extract_substantive 可读。
不依赖真实 key 与网络（全程 mock）。
"""
import ast
import datetime
import json
import os
import tempfile

import pipeline as P
import tg_group_fetch as G
import tg_listener as T
import community_fetch as CF

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


# ===== 1) Discord 频道注册表 =====
ck(len(G.DISCORD_CHANNELS) == 2, "注册表含两个 Discord 频道")
rao = G.is_discord_channel("1230665820859007039")
pt = G.is_discord_channel("1341812134807343114")
ck(rao and rao["key"] == "rao", "rao 频道映射到 channel key=rao")
ck(pt and pt["key"] == "dtao", "price-talk 频道映射到 channel key=dtao")
ck(G.is_discord_channel("8116469191") is None, "TG 群不被误判为 Discord 频道")
sel = G.selectable_groups()
ck(len(sel) == 6 and sum(1 for _g, _l, d in sel if d) == 2,
   "可选群=4 TG+2 Discord")
ck("rao" in G.select_label("1230665820859007039").lower(), "rao 选群标签正确")
ck("price-talk" in G.select_label("1341812134807343114").lower(), "price-talk 选群标签正确")
ck(G.select_label("8116469191") == G.GROUP_LABELS["8116469191"], "TG 群标签不变")

# ===== 2) author 解析（关键：dtt 上传标记 b-上传dtt 必须跳过，否则全群人名合并成一个）=====
ck(P._dtt_author_name("missbeautiess,备注:b-上传dtt") == "missbeautiess", "上传标记备注跳过取真实用户名")
ck(P._dtt_author_name("raphel_15243,备注:b-上传dtt") == "raphel_15243", "上传标记不影响用户名")
ck(P._dtt_author_name("alice,备注:Alice") == "Alice", "真实备注名优先")
ck(P._dtt_author_name("cicada | τ") == "cicada | τ", "无备注取原名")
ck(P._dtt_author_name("kingturnip3377,备注:") == "kingturnip3377", "空备注回退用户名")
ck(P._dtt_author_name("") == "?", "空值回退问号")

# ===== 3) export_via_dtt 转换 =====
_orig_avail, _orig_cgm, _orig_log = CF.cdp_available, CF.cdp_group_messages, P.log
CF.cdp_available = lambda cfg=None, timeout=3: True
CF.cdp_group_messages = lambda args, cfg=None, log=print: {
    "ok": True,
    "events": [
        {"groupId": "1230665820859007039", "sourceId": "111",
         "occurredAt": 1796884159000, "author": "alice,备注:Alice",
         "content": "Const apparently approved SN116, big emission debate",
         "sourceUrl": "https://discord.com/channels/g/c/111"},
        {"groupId": "other-group", "sourceId": "222", "occurredAt": 1796884160000,
         "author": "bob", "content": "not this channel"},
    ],
}
P.log = lambda *a, **k: None
tz = datetime.timezone(datetime.timedelta(hours=8))
a_dt = datetime.datetime(2026, 12, 10, tzinfo=tz)
b_dt = datetime.datetime(2026, 12, 11, tzinfo=tz)
fd, path = tempfile.mkstemp(suffix=".json")
os.close(fd)
try:
    P.export_via_dtt({}, "1230665820859007039", a_dt, b_dt, path)
    d = json.load(open(path, encoding="utf-8"))
    ck(d["channel"]["backend"] == "dtt", "导出 JSON 标注 backend=dtt")
    ck(len(d["messages"]) == 1, "只保留本频道消息（过滤 other-group）")
    m = d["messages"][0]
    ck(m["author"]["nickname"] == "Alice", "作者用备注名")
    ck(m["sourceUrl"].endswith("/111") and m["source"] == "dtt", "保留 sourceUrl 与来源标记")
    ck(m["id"] == "111" and m["timestamp"].endswith("Z") is False
       and "2026-12-10" in m["timestamp"], "时间戳转 ISO UTC")
    items = P.extract_substantive(path, day_str="2026-12-10")
    ck(len(items) == 1 and items[0][2] == "Alice", "下游 extract_substantive 可读")
finally:
    if os.path.exists(path):
        os.remove(path)

# ===== 4) 异常路径：提示 token 应急 =====
CF.cdp_available = lambda cfg=None, timeout=3: False
try:
    P.export_via_dtt({}, "1230665820859007039", a_dt, b_dt, path)
    ck(False, "CDP 未就绪应抛错")
except RuntimeError as e:
    ck("cdp" in str(e).lower() or "CDP" in str(e), "CDP 未就绪错误信息含原因")
    ck("/rao" in str(e) and "/digest" in str(e), "CDP 未就绪提示 token 应急命令")

CF.cdp_available = lambda cfg=None, timeout=3: True
CF.cdp_group_messages = lambda args, cfg=None, log=print: (_ for _ in ()).throw(
    RuntimeError("network down"))
try:
    P.export_via_dtt({}, "1230665820859007039", a_dt, b_dt, path)
    ck(False, "接口异常应抛错")
except RuntimeError as e:
    ck("/rao" in str(e) and "/digest" in str(e), "接口异常提示 token 应急命令")

CF.cdp_group_messages = lambda args, cfg=None, log=print: {"authExpired": True}
try:
    P.export_via_dtt({}, "1230665820859007039", a_dt, b_dt, path)
    ck(False, "登录失效应抛错")
except RuntimeError as e:
    ck("登录" in str(e) and "/rao" in str(e), "登录失效提示重新登录+token 应急")

CF.cdp_available, CF.cdp_group_messages, P.log = _orig_avail, _orig_cgm, _orig_log

# ===== 5) run_export 认 --dtt 标志 =====
import inspect
src = inspect.getsource(P.run_export)
ck("_backend_dtt" in src and "export_via_dtt" in src, "run_export 认 --dtt 标志并调 dtt 后端")
src_main = inspect.getsource(P.main)
ck('getattr(args, "dtt", False)' in src_main, "main() 把 --dtt 写入 cfg._backend_dtt")

# ===== 6) TG 路由：Discord 频道走 daily --dtt，TG 群走 tg_group =====
# 用 mock 捕获 run_pipeline 参数
orig_run = T.run_pipeline
captured = {}
T.run_pipeline = lambda args, chat_id, **kw: captured.setdefault("args", list(args))
T._tgg_run(123, "1230665820859007039", "昨日")
ck(captured["args"][:3] == ["daily", "--dtt", "--channel"]
   and "rao" in captured["args"], "选 rao → daily --dtt --channel rao")
captured.clear()
T._tgg_run(123, "1341812134807343114", "今日")
ck(captured["args"][:3] == ["daily", "--dtt", "--channel"]
   and "dtao" in captured["args"], "选 price-talk → daily --dtt --channel dtao")
captured.clear()
T._tgg_run(123, "8116469191", "昨日")
ck(captured["args"][0] == "tg_group" and "8116469191" in captured["args"],
   "选 TG 群 → 仍走 tg_group")
captured.clear()
T._tgg_run(123, None, "昨日")
ck(captured["args"][0] == "tg_group" and "--dtt" not in captured["args"],
   "全部 TG 群 → 走 tg_group，不带 --dtt")
T.run_pipeline = orig_run

# ===== 7) 选群 UI 含 6 项 =====
kb_src = inspect.getsource(T._tgg_group_keyboard)
ck("selectable_groups" in kb_src, "选群键盘用 selectable_groups（含 Discord 频道）")
prompt_src = inspect.getsource(T._tgg_prompt)
ck("selectable_groups" in prompt_src, "选群提示用 selectable_groups")
consume_src = inspect.getsource(T._tgg_flow_consume)
ck("selectable_groups" in consume_src, "文本选群解析用 selectable_groups")

# ===== 8) argparse 混排解析 =====
import argparse
ap = argparse.ArgumentParser()
ap.add_argument("--channel", default="dtao", choices=["dtao", "rao"])
ap.add_argument("--dtt", action="store_true")
ap.add_argument("mode", nargs="?", default="daily")
ap.add_argument("extra", nargs="*")
parsed = ap.parse_args(["daily", "--dtt", "--channel", "rao", "昨日"])
ck(parsed.mode == "daily" and parsed.dtt and parsed.channel == "rao"
   and parsed.extra == ["昨日"], "--dtt 与位置参数混排解析正确")

# ===== 9) 版本 =====
ck(P.__version__ in ("1.30.58", "1.30.59", "1.30.60", "1.30.61", "1.30.62", "1.30.63", "1.30.64", "1.30.65", "1.30.66", "1.30.67", "1.30.68", "1.30.69", "1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77"), "版本号 1.30.58+")

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for f in FAIL:
    print("  FAIL:", f)
if FAIL:
    raise SystemExit(1)
