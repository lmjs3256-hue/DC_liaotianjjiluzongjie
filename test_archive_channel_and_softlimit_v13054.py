#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.54 回归：
A) rao 日报写子网档案，档案条目带 price/rao 频道来源字段、来源行动态、逐条标识、投研透出；
B) 日报字数上限从写死 1200 改为可配置软上限 digest_max_chars（默认 1600），信息优先。
"""
import io
import json
import os
import tempfile

import pipeline as P
import subnet_archive as SA
import subnet_research as SR

FAIL = []
PASS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail and not cond else ""))
    (PASS if cond else FAIL).append(name)


# ===== A1) 频道字段推断 + 条目落字段 =====
check("dtao 文件名 -> price", SA._ch_of_src("dtao_2026-12-09.1.json") == "price")
check("rao 文件名 -> rao", SA._ch_of_src("rao_2026-12-09.1.json") == "rao")
check("legacy dtao 文件名 -> price", SA._ch_of_src("dtao_2026-12-09.json") == "price")
e_rao = SA._entry(
    {"id": "1", "timestamp": "2026-12-09T01:02:03+00:00", "content": "SN116 pool", "author": {"name": "x"}},
    "rao_2026-12-09.1.json", "strong", "SN116")
check("rao 条目写入 ch 字段", e_rao.get("ch") == "rao")
check("条目保留 src", e_rao.get("src") == "rao_2026-12-09.1.json")
check("老条目无 ch 默认 price", SA._ch_of_entry({"src": "dtao_2026-12-09.json"}) == "price")

# ===== A2) 来源行动态 + 逐条频道标识 =====
def _arc(chs):
    ents = []
    for i, ch in enumerate(chs):
        ents.append({"id": str(i), "ts": "2026-12-09T0%d:00:00+0800" % (i + 1),
                     "date": "2026-12-09", "time": "0%d:00" % (i + 1), "author": "A%d" % i,
                     "text": "SN116 msg %d" % i, "react": 0, "zh": "", "src": "%s_2026-12-09.1.json" % ch,
                     "ch": ch, "kind": "strong", "via": "SN116"})
    return {"sn": 116, "name": "Carbon", "days": {"2026-12-09": ents}, "weak_days": {}}

md_both = SA.build_md(_arc(["price", "rao"]))
check("来源行含两频道", "#price-talk / #rao" in md_both)
check("来源行含两导出文件", "exports/dtao_*.json / exports/rao_*.json" in md_both)
check("逐条 price 标识", "`price`：「SN116 msg 0」" in md_both)
check("逐条 rao 标识", "`rao`：「SN116 msg 1」" in md_both)

md_price = SA.build_md(_arc(["price"]))
check("单频道来源行只写 price-talk", "#price-talk 本地导出" in md_price and "#rao" not in md_price)
md_rao = SA.build_md(_arc(["rao"]))
check("纯 rao 来源行只写 rao", "#rao 本地导出" in md_rao and "#price-talk" not in md_rao)
md_old = SA.build_md({"sn": 116, "name": "C", "days": {
    "2026-12-09": [{"id": "9", "ts": "", "date": "2026-12-09", "time": "09:00", "author": "X",
                    "text": "SN116 old", "react": 0, "zh": "", "src": "dtao_2026-12-09.json",
                    "kind": "strong", "via": "SN116"}]}, "weak_days": {}})
check("老条目渲染默认 price", "`price`：「SN116 old」" in md_old)

# ===== A3) 全量建档文件匹配含 rao =====
with tempfile.TemporaryDirectory() as td:
    for fn in ("dtao_2026-12-09.1.json", "rao_2026-12-09.1.json", "dtao_2026-12-08.json"):
        json.dump({"channel": {}, "messages": []}, io.open(os.path.join(td, fn), "w", encoding="utf-8"))
    got = [os.path.basename(x) for x in SA._day_json_files(td, "2026-12-09")]
    check("手动建档当日含 rao 文件", "rao_2026-12-09.1.json" in got and "dtao_2026-12-09.1.json" in got)
    check("全量日期列表含 rao 日", "2026-12-09" in SA.list_export_days(td))

# ===== A4) 自动建档不再排除 rao（源码文本） =====
src = io.open(os.path.join(P.HERE, "pipeline.py"), encoding="utf-8").read()
check("自动建档无 dtao-only 闸门", 'and channel_key(cfg) == "dtao":\n        try:\n            import subnet_archive' not in src)

# ===== A5) 投研素材透出频道 =====
arc_txt, n, keys = SR._arc_block(_arc(["price", "rao"]))
check("投研素材带 [price]", "[price]" in arc_txt, arc_txt[:120])
check("投研素材带 [rao]", "[rao]" in arc_txt)
check("投研提示词说明频道标识", "[群聊 MM-DD·rao]" in SR.research_prompt(14))

# ===== B1) digest 上限可配置 =====
check("默认上限 1600", P.digest_limit({}) == 1600)
check("config 覆盖 2000", P.digest_limit({"digest_max_chars": 2000}) == 2000)
check("非法值回退 1600", P.digest_limit({"digest_max_chars": "x"}) == 1600)
check("下限保护不低于 1200", P.digest_limit({"digest_max_chars": 500}) == 1200)

# ===== B2) 提示词软上限措辞 =====
check("主提示词软上限", "软上限" in P.SYSTEM_PROMPT and "1600" in P.SYSTEM_PROMPT)
check("主提示词删旧硬限", "不超过 1200 字" not in P.SYSTEM_PROMPT)
check("深度提示词软上限", "软上限 1600 字" in P.DEEPEN_HINT)
check("反馈提示词软上限", "1600 字为软上限" in P.SYSTEM_PROMPT or
      "1600 字为软上限" in io.open(os.path.join(P.HERE, "pipeline.py"), encoding="utf-8").read())
cfg = P.load_config()
check("实际配置已设 digest_max_chars", cfg.get("digest_max_chars") == 1600)
ex = json.load(io.open(os.path.join(P.HERE, "config.example.json"), encoding="utf-8"))
check("示例配置已设 digest_max_chars", ex.get("digest_max_chars") == 1600)

# ===== B3) 压缩仍按传入 hi 工作（软上限不破坏机械兜底） =====
long = "**📎 其他细节**\n" + "\n".join(
    "- 第%d条不带编号的普通细节，描述一件不同的小事与进展" % i for i in range(30))
out = P.compress_digest({}, long, 0, 200, sanitize_fn=lambda s: s)
check("压缩仍收敛到 hi", P._nchars(out) <= 200, str(P._nchars(out)))

print("\n==== %d passed, %d failed ====" % (len(PASS), len(FAIL)))
if FAIL:
    raise SystemExit("FAILED: " + ", ".join(FAIL))
