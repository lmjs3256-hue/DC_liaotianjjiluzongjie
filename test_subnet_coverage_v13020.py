#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.20 回归：凡提到子网都不能被过滤；日报必须写清「谁对哪个子网什么观点」。

覆盖四类：
  1) is_substantive 不再因带链接一票否决（SN23 官推 Trishool）；
  2) 裸子网号短句（88/118/51）保留为实质消息；
  3) subnet_mentions 从正文+作者名提取锚点，排除价格/数量噪音；
  4) missing_subnets 正确识别日报里完全缺失的子网；
  5) trim_to_limit 机械裁剪不删带 SN 编号的独苗条目。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pipeline as P

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print("PASS", name)
    else:
        failed += 1
        print("FAIL", name, detail)


# --- 1) 带链接的实质消息不再被误杀 ---
tweet = ("The Trishool Betalist is open. 25M tokens a day of Abliterated GLM 5.3, "
         "free for 30 days. Only 25 spots. https://x.com/trishoolai/status/2127794189165584690")
check("带链接的产品发布=实质", P.is_substantive(tweet))
# v1.30.22 规则变更：纯推文链接改为保留（要抓正文解读），不再是水聊
check("纯推文链接=实质(v1.30.22)", P.is_substantive("https://x.com/user/status/1234567890123456789"))
check("纯表情仍非实质", not P.is_substantive("🔥🔥🔥"))
check("带链接的裸子网号=实质", P.is_substantive("88 will deregister soon https://x.com/a/status/123"))

# --- 2) 裸子网号短句保留 ---
check("88 is kabal free=实质", P.is_substantive("88 is kabal free"))
check("sn 118 短句=实质", P.is_substantive("sn 118.... a subnet can be down.. then 400% move"))
check("51 uninvestable=实质", P.is_substantive("the only one with buy backs outside of 51 as 51 is uninvestable"))

# --- 3) 锚点提取（正文+作者名，排除噪音）---
items = [
    (0, "23:58", "Nav | SN23", tweet),
    (0, "19:37", "There is no Spoon", "88 is kabal free"),
    (0, "01:22", "There is no Spoon", "sn 118.... a subnet can be down.. then 400% move"),
    (0, "17:51", "Banana", "the only one with serious buy backs outside of 51 as 51 is uninvestable"),
    (0, "10:00", "Someone", "its going to 0.1 no jokes"),          # 0.1 不是子网
    (0, "10:01", "Someone", "Beta model access opens 15 December"),  # 15/12 是日期
]
m = P.subnet_mentions(items)
cand = P.bare_number_candidates(items)
check("锚点含SN23(作者名)", 23 in m, sorted(m))
check("锚点含SN118(显式)", 118 in m, sorted(m))
check("纯数字88进语义候选", 88 in cand, sorted(cand))
check("纯数字51进语义候选", 51 in cand, sorted(cand))
check("锚点不含噪音0/1", 0 not in m and 1 not in m, sorted(m))
# 子网名称映射：engy→SN53；通用词 root/bittensor 不当子网
items2 = items + [(0, "10:00", "X", "engy is mooning"),
                  (0, "10:01", "Y", "root staked tao and bittensor network")]
m2 = P.subnet_mentions(items2)
check("名称engy映射SN53", 53 in m2, sorted(m2))
check("通用词root/bittensor不映射", 0 not in m2 and 36 not in m2, sorted(m2))

# --- 4) 缺失检测 ---
dig = "**🔥 必读重点**\n- **SN88** 被唱空。\n- **SN51** 有回购。"
miss = P.missing_subnets(dig, m)
check("缺失检测识别23/118", 23 in miss and 118 in miss, miss)
check("缺失检测不误报88/51", 88 not in miss and 51 not in miss, miss)
dig2 = dig + "\n- **SN23** Trishool 开放 betalist。\n- **SN118** 宕机后涨 400%。"
check("全覆盖时缺失为空", P.missing_subnets(dig2, m) == [], P.missing_subnets(dig2, m))

# --- 5) 机械裁剪不删带编号的独苗条目 ---
long_plain = "- 一条很长的无编号废话，" * 30
sn_line = "- 📌 **SN88 Investing**：There 称 kabal free。"
draft = ("**🔥 必读重点**\n- 主线。\n\n"
         "**📎 其他细节**\n" + long_plain + "\n" + sn_line + "\n\n"
         "**💡 一句话总结**\n- 收束。")
trimmed = P.trim_to_limit(draft, 60, log_fn=lambda m: None)
check("裁剪保住SN编号独苗", "SN88" in trimmed, trimmed[:200])

print("\n合计 %d/%d 通过" % (passed, passed + failed))
sys.exit(1 if failed else 0)
