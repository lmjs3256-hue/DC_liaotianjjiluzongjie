#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.19 自测：压缩阶段标签清洗 + 跨日重叠消息去重。"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pipeline as P

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS %s" % name)
    else:
        FAIL += 1
        print("  FAIL %s %s" % (name, extra))


print("=== v1.30.19 元标签清洗与跨日去重 ===")
check("版本号已升级", tuple(int(x) for x in P.__version__.split(".")[:3]) >= (1, 30, 19), P.__version__)

# 1) 压缩/校对阶段标题不能混进日报正文
meta_lines = [
    "【压缩后稿件】",
    "压缩后的完整稿件：",
    "[校对稿]",
    "修正稿",
]
for line in meta_lines:
    out = P.strip_report_meta(line + "\n\n**🔥 必读重点**\n- 一条正文。")
    check("清掉阶段标签：%s" % line,
          out.startswith("**🔥 必读重点**") and line not in out, out[:80])

dirty = "【压缩后稿件】\n\n" + (
    "**🔥 必读重点**\n- 鱼群讨论 SN53 回购，依据与数字都在这里。\n\n"
    "**👥 重要人物观点**\n- 某人称看多 SN53，依据是当日回购确实发生。\n\n"
    "**📎 其他细节**\n- 另有独立细节，主体和场景都写清楚，不与其他事件拼接。\n\n"
    "**💡 一句话总结**\n- 当日主线是少数回购叙事仍受关注。")
clean = P.sanitize_digest(dirty)
check("sanitize_digest 清掉压缩标签", "压缩后稿件" not in clean, clean[:80])

# 2) 压缩轮即使被模型加了阶段标题，也必须无条件清掉
long_draft = ("**🔥 必读重点**\n" + "\n".join(
    "- 第%d条：某人称某子网有进展，原文另有细节说明，不能丢掉主体与依据。"
    % i for i in range(18)) + "\n\n**👥 重要人物观点**\n- 某人称看多某子网。")
short_with_meta = ("【压缩后稿件】\n\n**🔥 必读重点**\n"
                   "- 压缩后保留的主干事实：某人称某子网回购已经发生，原文给出了明确数字与原因。\n\n"
                   "**👥 重要人物观点**\n"
                   "- 某人称看多某子网，依据是一笔回购，且他明确说明这是价格判断的主要理由。\n\n"
                   "**📎 其他细节**\n"
                   "- 另一个独立细节，主体和场景都写清楚，与前文没有拼接成不存在的因果关系。\n\n"
                   "**💡 一句话总结**\n"
                   "- 当日主线是回购叙事仍受关注，但流动性偏弱，风险提示也应同时保留。")
orig_llm = P.call_llm
try:
    P.call_llm = lambda *a, **kw: short_with_meta
    out = P.compress_digest({}, long_draft, 0, 200)
finally:
    P.call_llm = orig_llm
check("compress_digest 清掉阶段标签", "压缩后稿件" not in out, out[:80])
check("压缩后仍是完整日报正文", P._looks_like_daily_body(out), out[:120])

# 3) 前一日导出跨进今天的消息，已从今日日报输入与背景里剔除
old_here = P.HERE
try:
    with tempfile.TemporaryDirectory() as td:
        P.HERE = td
        ex = os.path.join(td, "exports")
        os.makedirs(ex, exist_ok=True)

        def msg(mid, ts, content):
            return {"id": mid, "timestamp": ts, "content": content,
                    "author": {"id": mid, "name": "tester", "nickname": "tester"},
                    "reactions": [], "attachments": []}

        overlap = msg("overlap-1", "2026-11-30T16:10:00.000000+00:00",
                      "SN53 engy 今日回购 5000 TAO，社区认为这是价格支撑。")
        prev_only = msg("prev-only", "2026-11-30T10:00:00.000000+00:00",
                        "SN41 Almanac 昨日下跌后无人抄底，流动性稀薄。")
        fresh = msg("fresh-1", "2026-12-01T02:10:00.000000+00:00",
                    "SN64 Chutes 今天发布新指标，收入口径与昨日不同。")

        with open(os.path.join(ex, "dtao_2026-11-30.1.json"), "w", encoding="utf-8") as f:
            json.dump({"channel": "price-talk", "messages": [prev_only, overlap]}, f)
        # 必须有前一日 digest：只有导出、没出报告时不应去重
        with open(os.path.join(ex, "dtao_2026-11-30.digest.txt"), "w", encoding="utf-8") as f:
            f.write("**🔥 必读重点**\n- 已推送的昨日报告。\n")
        cur = os.path.join(ex, "dtao_2026-12-01.1.json")
        with open(cur, "w", encoding="utf-8") as f:
            json.dump({"channel": "price-talk", "messages": [overlap, fresh]}, f)

        cfg = {"output_dir": "exports"}
        ids = P._overlap_ids_from_prev_day(cfg, "2026-12-01")
        check("识别出前一日已覆盖的今日消息", ids == {"overlap-1"}, ids)
        items = P.extract_substantive(cur, day_str="2026-12-01", exclude_ids=ids)
        joined = "\n".join(it[3] for it in items)
        check("今日日报输入剔除重复消息", "5000 TAO" not in joined, joined)
        check("今日日报输入保留新增消息", "新指标" in joined, joined)

        os.remove(os.path.join(ex, "dtao_2026-11-30.digest.txt"))
        check("昨日未出报告时不去重", not P._overlap_ids_from_prev_day(cfg, "2026-12-01"))
finally:
    P.HERE = old_here

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
