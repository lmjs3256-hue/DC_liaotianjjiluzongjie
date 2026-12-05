#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.35：日报格式两处回归

1) 元标签带字数后缀「【压缩后稿件，1265字】」被 strip_report_meta 漏掉，
   直接推到飞书/TG（12-06 06:53 实测）。
2) 压缩轮删掉「👥 重要人物观点」标题后，finalize_daily_digest 把新标题
   插到「一句话总结」前 → 落在人物条目之后 → 空标题又被删 →
   人物条目挂在必读重点下面（同批实测）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pipeline as P

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, extra)


# 1) 元标签变体全部清掉
for label in ("【压缩后稿件，1265字】", "【压缩后稿件,1265字】",
              "【压缩后稿件：1265字】", "【压缩后稿件】", "[压缩稿]"):
    out = P.strip_report_meta(label + "\n\n**🔥 必读重点**\n- 内容")
    check("清元标签 " + label, "压缩" not in out and out.startswith("**🔥"), out[:60])

keep = P.strip_report_meta("**🔥 必读重点**\n- 今天压缩了仓位（正文正常表述）")
check("不误删正文里的压缩二字", "压缩了仓位" in keep, keep)

# 2) 孤儿人物条目：标题补回条目之前，不被当空板块删
DIGEST = """【压缩后稿件，1265字】

**🔥 必读重点**
- ⚠️ 量子安全恐慌致市场下挫，多方质疑消息真实性
- 📌 **SN114 Bitts**：**daanish** 称整合 18 个子网

- **SN53 engy**：**BROdin** 自称不负责任地看好
- **SN127 Zils**：**Buck** 列举看多理由；**Squir** 反驳
- **SN33 ReadyAI**：**Splash** 问当天发生什么

**💡 一句话总结**
TAO 与子网承压。
"""
logs = []
out = P.finalize_daily_digest(DIGEST, log=lambda s: logs.append(s))
check("无元标签残留", "压缩后稿件" not in P.strip_report_meta(out), out[:80])
pos_person = out.find("👥 重要人物观点")
pos_first = out.find("**SN53 engy**")
pos_sum = out.find("一句话总结")
check("人物观点标题已补回", pos_person >= 0, out)
check("标题在人物条目之前", 0 < pos_person < pos_first, (pos_person, pos_first))
check("人物条目在总结之前", pos_first < pos_sum, (pos_first, pos_sum))
check("标题未被当空板块删", not any("删除空板块「👥" in s for s in logs), str(logs))

# 3) 无孤儿条目时仍按原逻辑补标题（补到总结前，随后被空板块规则清掉，不误伤正文）
D2 = """**🔥 必读重点**
- 📌 一条事实

**💡 一句话总结**
完。
"""
o2 = P.finalize_daily_digest(D2, log=lambda s: None)
check("无人物条目不硬插标题", "重要人物观点" not in o2, o2)

print("\n通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
