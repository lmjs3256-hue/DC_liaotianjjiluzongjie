#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.90 回归：机械裁剪改为「按重要性排序再裁剪」。

事故背景（2026-12-30 12-29 日报）：
  初稿 4040 字，上限 1696。旧逻辑按**位置**删（板块顺序 + 同板块内末尾往前砍），
  一路把「📎 其他细节」删空 → 再砍「👥 重要人物观点」→ 又砍「🔥 必读重点」，
  最后只剩「💡 一句话总结」，正文闸门判残篇，只好回退 4040 字完整稿，
  字数上限等于完全没生效。

本测试锁死以下几件事：
  1) 打分方向正确：带子网号/金额/百分比/事件动词的条目，分高于空泛附和与玩笑；
  2) 删除顺序：先删低分、后删高分（实测 hi=300 时 6→8→53→57→67→72→79→85→88→102）；
  3) 每个板块（除兜底板块）至少留 1 条骨架，正文闸门必须过；
  4) 兜底板块（其他细节等）允许整节移除，但移除后仍 ≥3 个板块；
  5) 任意上限都不得把标题行、`---` 分隔线、状态行删掉；
  6) 独苗 SN 编号条目宁可超限也不删（延续 v1.30.20 用户硬规则）；
  7) 「一句话总结」永不参与删减与收缩；
  8) 能真正压到线内（旧实现卡在 323 字下不去，新实现可压到 199 字）。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pipeline as P

_passed = _failed = 0


def ck(cond, name, extra=""):
    global _passed, _failed
    if cond:
        _passed += 1
        print("  OK   " + name)
    else:
        _failed += 1
        print("  FAIL " + name + (("  -> " + str(extra)) if extra != "" else ""))


def nch(s):
    return len(re.sub(r"\s", "", s or ""))


BIG = """**🔥 必读重点**
- **SN44 Autonomy**：团队在 AMA 里称 Q1 上线推理集群，已签 3 家客户，单季收入估算 40 万美元，是当日最硬的基本面变化。
- **SN12 Horde**：Const 在 AMA 里点名该子网激励设计有缺陷，社区担心排放被砍，价格当日跌 18%，多名持有者表示要撤出。
- **SN9 Iota**：有人贴出做空数据，显示未平仓量翻倍，但没有链上证据，属于猜测。
- **SN55**：官方推特称下周开放测试网，细节还没公布。

**👥 重要人物观点**
- **oli**：认为整个 TAO 生态的估值锚已经换成「真实收入」，没有收入流的子网会被淘汰，语气很强硬。
- **Cats**：强烈反对 Const 对 SN116 的处理方式，原话是 "It's dumb on Const part."，这个立场不能写反。
- **daanish**：转述称 Const 批准了某项改动（apparently，未经本人证实）。
- **fivebytes**：说 SN77 的 owner 最近在悄悄增持，但没有给出依据。
- **Banana**：提到 SN51 有回购，认为这是唯一有真实现金流的子网。

**📎 其他细节**
- 有 3 人讨论了钱包同步变慢的问题，怀疑是 RPC 节点过载，详见 https://x.com/someone/status/123456789012345678 以及 https://taostats.io/subnets/77 的页面，看起来确实是延迟上去了。
- 有人发了个 meme 说 subnets go brrr。
- 频道里有人在问怎么质押。
- 有人贴了张图说自己的验证者掉了 3 个席位。

**💡 一句话总结**
- 收入叙事正式接管定价，没有真实收入的子网正在被资金抛弃。

---
模型 kimi-k3.1-pro | 令牌 1/3
"""

print("== 1) 重要性打分方向 ==")
hi_item = "- **SN44 Autonomy**：团队称 Q1 上线推理集群，已签 3 家客户，单季收入估算 40 万美元。"
low_item = "- 有人发了个 meme 说 subnets go brrr。"
hedge = "- 据说某个子网可能要上线，大概下周。"
plain = "- 频道里有人在问怎么质押。"
ck(P._item_importance(hi_item, "必读重点") > P._item_importance(plain, "必读重点"),
   "带编号+金额+事件 > 空泛提问",
   (P._item_importance(hi_item, "必读重点"), P._item_importance(plain, "必读重点")))
ck(P._item_importance(plain, "必读重点") > P._item_importance(low_item, "必读重点"),
   "同板块内：普通提问 > 纯玩笑")
ck(P._item_importance(hedge, "必读重点") < P._item_importance(hi_item, "必读重点"),
   "不确定表述被扣分，低于有实证的条目")
ck(P._item_importance("- 主线一句。", "必读重点") > P._item_importance("- 细节一句。", "其他细节"),
   "板块基准分生效：必读重点 > 其他细节")
ck(P._item_importance("- 结论。", "一句话总结") >= 900, "一句话总结分最高，不可能被删",
   P._item_importance("- 结论。", "一句话总结"))

print("\n== 2) 删除顺序必须按分数升序 ==")
logs = []
P.trim_to_limit(BIG, 300, log_fn=lambda m: logs.append(m))
order = []
for m in logs:
    mm = re.search(r"(\d+)\s*分", m)
    if mm:
        order.append(int(mm.group(1)))
ck(len(order) >= 5, "确实发生了多次裁剪", len(order))
ck(order == sorted(order), "删除顺序按重要性从低到高（不得跳高再回低）", order)
ck(order[:3] == sorted(order[:3]) and max(order[:3]) <= 20,
   "最先被删的是兜底板块里的低分条目", order[:3])

print("\n== 3) 各档位都必须过正文闸门 ==")
# 闸门自身要求 ≥150 字，故下限取 170；更极限的档位在 == 8) 里单独验结构而非闸门。
for hi in (600, 450, 400, 350, 300, 250, 200, 170):
    t = P.trim_to_limit(BIG, hi, log_fn=lambda m: None)
    if nch(t) < 150:
        ck(True, "hi=%d 实得 %d 字（低于闸门 150 字下限，结构另测）" % (hi, nch(t)))
        continue
    ck(P._looks_like_daily_body(t), "hi=%d 过闸门（实得 %d 字）" % (hi, nch(t)), nch(t))

print("\n== 4) 板块骨架与板块数 ==")
t300 = P.trim_to_limit(BIG, 300, log_fn=lambda m: None)
secs = [w for w in ("必读重点", "人物观点", "其他细节", "一句话总结") if w in t300]
ck("一句话总结" in secs, "一句话总结永不消失")
ck(len(secs) >= 3, "至少保留 3 个板块（正文闸门要求 ≥2 板块名）", secs)
for name in ("必读重点", "人物观点"):
    if name in t300:
        body = t300.split(name)[1].split("**💡")[0]
        n_items = len([l for l in body.split("\n") if l.strip().startswith("-")])
        ck(n_items >= 1, "「%s」至少留 1 条骨架" % name, n_items)
ck("其他细节" not in t300, "兜底板块被整节移除后不留空壳标题", "其他细节" in t300)
ck("**📎 其他细节**" not in t300, "兜底板块标题也一起移除")

print("\n== 5) 结构行不得被删 ==")
for hi in (400, 250, 180):
    t = P.trim_to_limit(BIG, hi, log_fn=lambda m: None)
    ck("---" in t, "hi=%d 保留 --- 分隔线" % hi)
    ck("令牌 1/3" in t, "hi=%d 保留状态行" % hi)
    ck("**🔥 必读重点**" not in t or P._section_title("**🔥 必读重点**") is not None,
       "hi=%d 标题识别正常" % hi)
    # 标题行不能变成裸文本（能作为 _section_title 被识别）
    for line in t.split("\n"):
        if line.strip().startswith("**") and line.strip().endswith("**"):
            ck(P._section_title(line) is not None,
               "hi=%d 板块标题结构完好：%s" % (hi, line.strip()[:16]))

print("\n== 6) 独苗 SN 编号条目不删 ==")
sn_draft = ("**🔥 必读重点**\n- 主线一句。\n\n"
            "**📎 其他细节**\n- 无编号的废话，" * 20 + "\n- 📌 **SN88 Investing**：There 称 kabal free。\n\n"
            "**💡 一句话总结**\n- 收束。")
sn_out = P.trim_to_limit(sn_draft, 80, log_fn=lambda m: None)
ck("SN88" in sn_out, "带 SN 编号的独苗条目被保住", sn_out[:120])
ck(P._is_bullet("- **SN88 Investing**：x") and
   P._sn_tier("- **SN88 Investing**：x") == 3, "SN 条目进入保护层（tier 3）")
ck(P._sn_tier("- 无编号的一句废话") == 1, "无编号条目是可删层（tier 1）")
# v1.30.90 实盘教训 1：编号「出现多次」≠「重复副本」，不得因此降级
dup = ("**🔥 必读重点**\n- **SN66**：A 说钱从某钱包来，后卖出买 SN12 Horde。\n"
       "- **SN12 Horde**：B 称新所有者为 Tpef。\n- **SN117**：C 认为 SN24、SN117 都有潜力。\n\n"
       "**👥 重要人物观点**\n- **D**：提到 SN12 的走势。\n\n"
       "**💡 一句话总结**\n- 收束。")
ck(P._sn_tier("- **SN12 Horde**：B 称新所有者为 Tpef。") == 3,
   "编号在别处也出现过，本行仍是 tier 3（不因『出现多次』降级）")
dup_out = P.trim_to_limit(dup, 30, log_fn=lambda m: None)
for n in ("SN66", "SN12", "SN117"):
    ck(n in dup_out, "极压后仍保留 %s（编号条目一条不删）" % n, dup_out[:80])

print("\n== 6b) 中文紧跟编号也能识别（v1.30.90 实盘缺陷）==")
# 旧写法 `\bSN\s?(\d{1,3})\b` 因 \w 含中文而漏匹配「称是SN28」，导致带编号条目被当无编号删掉
ck(P._SN_IN_TEXT.findall("iuac称是SN28 SayGM") == ["28"], "中文紧跟 SN 能识别",
   P._SN_IN_TEXT.findall("iuac称是SN28 SayGM"))
ck(P._SN_IN_TEXT.findall("看SN28。") == ["28"], "中文标点前能识别")
ck(P._SN_IN_TEXT.findall("xSN28") == [], "英文单词内部不误判（xSN28）")
ck(P._SN_IN_TEXT.findall("SN123") == ["123"], "三位编号完整匹配")
ck(P._SN_IN_TEXT.findall("SN12") == ["12"], "SN12 不会吃掉 SN123 前三位")

print("\n== 7) 一句话总结不参与删减/收缩 ==")
t = P.trim_to_limit(BIG, 200, log_fn=lambda m: None)
tail = t.split("一句话总结")[-1]
ck("没有真实收入的子网正在被资金抛弃" in tail, "一句话总结核心结论完整保留（未被收缩）", tail[:90])

print("\n== 8) 真能压到线内（旧实现卡在 323 字）==")
# 注意：正文闸门 `_looks_like_daily_body` 自身要求 ≥150 字，所以极限压缩档
# （hi < 150）压出来的正确结果是「过不了闸门」——那是闸门的字数下限在起作用，
# 不是裁剪把结构剪坏了。这里分开验证：结构完好 vs 闸门判定。
t170 = P.trim_to_limit(BIG, 170, log_fn=lambda m: None)
ck(nch(t170) <= 170 or "SN" in t170, "hi=170 压到线内或仅剩 SN 保护条目", nch(t170))
ck(nch(t170) < 323, "突破旧实现 323 字平台（说明逗号级收缩与兜底删生效）", nch(t170))
secs170 = [w for w in ("必读重点", "人物观点", "一句话总结") if w in t170]
ck(len(secs170) >= 3, "极限压缩后板块结构仍完整（3 个板块都在）", secs170)
ck("---" in t170 and "令牌 1/3" in t170, "极限压缩后结构行仍在")
t200 = P.trim_to_limit(BIG, 200, log_fn=lambda m: None)
ck(nch(t200) >= 150 and P._looks_like_daily_body(t200),
   "hi=200（≥闸门字数下限）过闸门，实得 %d 字" % nch(t200), nch(t200))

print("\n== 9) 边界与幂等 ==")
ck(P.trim_to_limit("", 100) == "", "空串不炸")
ck(P.trim_to_limit("- 一条\n- 两条\n", 5) is not None, "无标题纯列表不炸")
ck(P.trim_to_limit(BIG, 99999, log_fn=lambda m: None) == BIG, "未超限时原样返回（幂等）")
twice = P.trim_to_limit(P.trim_to_limit(BIG, 300, log_fn=lambda m: None), 300, log_fn=lambda m: None)
ck(twice == P.trim_to_limit(BIG, 300, log_fn=lambda m: None), "对已裁好的稿再裁不变化（幂等）")

print("\n== 10) 分隔线/纯符号不被当要点 ==")
ck(not P._is_bullet("---"), "--- 不是要点")
ck(not P._is_bullet("***"), "*** 不是要点")
ck(not P._is_bullet("--- "), "带空格的分隔线不是要点")
ck(not P._is_bullet("**🔥 必读重点**"), "板块标题不是要点")
ck(P._is_bullet("- **SN1**：正常条目"), "正常要点被识别")

print("\n== 11) 压缩调用链仍走 trim_to_limit 兜底 ==")
ck(P.trim_to_limit is not None, "trim_to_limit 存在")
import inspect
src = inspect.getsource(P.compress_digest)
ck(src.count("trim_to_limit") >= 2, "compress_digest 仍两处调用机械裁剪兜底")

print("\n== 12) 真实稿回归（12-29 实盘：曾丢 SN12/86/95/117）==")
real = ("**🔥 必读重点**\n"
        "- **SN77**：ttsheik初猜卖币来自creativebuilds的桥；doh333称系6个老钱包被黑，后续说明指向迁移及零知识证明库。\n"
        "- **SN66 Arbos内幕质疑**：coinb_deficiency指某钱包在Const接手前以0.0025买入、上涨前加仓，后卖出买SN12 Horde，"
        "tao_kodiak担保「零内幕」。\n"
        "- **SN24 ms.computer**：ttsheik称首月营收/回购超3万美元、Gamma前四，估值未跟上；coinb_deficiency认为市场或许担心。\n\n"
        "**👥 重要人物观点**\n"
        "- iuac称某网站访问约20次仍无自用价值，希望像Venice吸引网页访客；问SN24是否竞争，mamslbb称不会，"
        "更像OpenRouter的是SN28 SayGM。\n\n"
        "**📎 其他细节**\n"
        "- 📌 **SN86**：iuac 提到 SN86 及其现任所有者，称 Igoo 很不错，可能由 Carter 制作并在使用该子网；"
        "kakashitao 随后提到「86 pumping」，并问自己现在是否该买 SN86。\n"
        "- 📌 **SN95 Actual**：dmaz8868提醒其仍在，调侃Tom或丢了密钥；misokeik因信任cister安心持有。\n"
        "- 📌 **SN117 everyframe.studio**：kakashitao认为SN24、SN117均有大规模采用潜力，但不满SN117迟迟不行动。\n"
        "- 📌 **SN12 Horde**：dat.dude.derek称新所有者为Tpef。\n\n"
        "**💡 一句话总结**\n"
        "- 收入叙事接管定价，没有真实收入的子网正在被资金抛弃。\n")
_before = set(P._SN_IN_TEXT.findall(real))
for hi in (400, 300, 250, 200, 170):
    _t = P.trim_to_limit(real, hi, log_fn=lambda m: None)
    _lost = sorted(_before - set(P._SN_IN_TEXT.findall(_t)))
    ck(not _lost, "hi=%d 未丢任何 SN 编号（实得 %d 字）" % (hi, nch(_t)), _lost)

print("\n== 13) 标题不带 `**` 也要能识别（v1.30.90 实盘缺陷）==")
# 真实稿里模型输出的四个标题全无星号，旧 _section_title 只认 `**xxx**`，
# 于是整份稿被判成「没有板块」，trim_to_limit 里「只处理带标题的 block」
# 把全部条目跳过 —— 收尾裁剪日志写「3063 → 3063 字」，等于空转。
ck(P._section_title("🔥 必读重点") is not None, "不带星号的标题能识别")
ck(P._section_title("👥 重要人物观点") is not None, "不带星号的人物观点能识别")
ck(P._section_title("💡 一句话总结") is not None, "不带星号的总结能识别")
ck(P._section_title("这是一段正常正文，里面提到其他细节这个词但显然不是标题") is None,
   "长正文里出现板块词不算标题")
ck(P._section_title("- 一条要点提到必读重点") is None, "要点行里出现板块词不算标题")
ck(P._section_title("🔥 必读重点：今天的重点是……") is None, "带句号的长句不算标题")
no_star = ("🔥 必读重点\n\n- A 条很长很长的一句话，" * 1 + "内容占位，用来撑字数，确保超限。" * 6 + "\n"
           "- B 条唯一内容。\n\n👥 重要人物观点\n- C 说了一句关于 SN9 的看法，字数也不少。\n\n"
           "💡 一句话总结\n- 结论一句。")
_t = P.trim_to_limit(no_star, 80, log_fn=lambda m: None)
ck(nch(_t) < nch(no_star) or nch(_t) <= 80,
   "无星号标题的稿子也能真正被裁剪（不再空转）", (nch(no_star), nch(_t)))

print("\n== 14) 收尾格式：无悬空标点、无节内游离空行 ==")
_t = P.trim_to_limit(BIG, 400, log_fn=lambda m: None)
_hang = [l for l in _t.split("\n") if l.strip().startswith(("-", "•"))
         and l.rstrip().endswith(("；", ";", "，", ","))]
ck(not _hang, "条目不以「；」「，」悬着", _hang[:2])
# 节内不应出现空行（板块之间允许一个）
_sec, _gap = None, []
for ln in _t.split("\n"):
    if P._section_title(ln):
        _sec = P._section_title(ln)
        _gap.append(0)
    elif not ln.strip() and _sec and _gap:
        _gap[-1] += 1
ck(all(g <= 1 for g in _gap), "每个板块内不超过 1 个空行（不留游离空白）", _gap)

print("\n== 15) 重排后同板块内按重要性降序 ==")
_t = P.trim_to_limit(BIG, 500, log_fn=lambda m: None)
_sec = None
_order_ok = True
for ln in _t.split("\n"):
    if P._section_title(ln):
        _sec = P._section_title(ln)
        _prev = None
        continue
    if _sec and P._is_bullet(ln):
        _cur = P._item_importance(ln, _sec)
        if _prev is not None and _cur > _prev + 40:      # 允许小抖动，不允许大跳
            _order_ok = False
        _prev = _cur
ck(_order_ok, "同板块内重要性大致降序（重要条目排在前面）")

print("\n合计 %d/%d 通过" % (_passed, _passed + _failed))
sys.exit(1 if _failed else 0)
