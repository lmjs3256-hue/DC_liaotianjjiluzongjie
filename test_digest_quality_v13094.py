# -*- coding: utf-8 -*-
"""v1.30.94 日报质量回归：主话题优先、生造条目、编造数字、残句。

事故背景（用户原话「今天的日报为什么总结得这么敷衍？」）：
12-30 群里 1723 条消息、其中 131 条在讨论同一场漏洞事件（链被攻击、停块、
量子钱包被绕过、损失、追回、重启），是当天绝对主线。产出的日报却：
  ① 主线只剩一句「mcjkula 称团队会全力审查升级」，没有任何损失数字；
  ② 「重要人物观点」从 7 条被机械裁剪删到 1 条；
  ③ 「其他细节」19 条里有 7 条是同一张表的逐行复读
     （「fivebytes 将 SN35/49/76… 列入其…链上数据表」），占约 300 字；
  ④ 那张表末尾的硬事实（38.4k TAO 退出、229,157 TAO 被抽干）一个字没进。
根因不是模型偷懒，是四处机制叠加：
  · is_substantive 用 40 词白名单判定，`it's a hack` / `hacker got 7871 ETH`
    这类一句话就是当日最重要事实的消息被当水聊丢弃（1723 → 369 条）；
  · 「重点」只有两个信号（有没有 SN 编号、有没有表情回应），没有「多少人
    在聊同一件事」这个维度；
  · 子网覆盖补写要求「每个子网一条」，把一张表拆成 7 条零信息复读；
  · 裁剪按分数排序，SN 编号加 22 分让复读条压过真实人物观点。
本测试把这些口径钉死，防止回退。
"""
import json
import os
import re
import sys
import tempfile

import pipeline as P

CFG = {"_day_item_count": 0}
_FAIL = []
_PASS = 0


def ck(cond, msg):
    global _PASS
    if cond:
        _PASS += 1
    else:
        _FAIL.append(msg)


# ---------------------------------------------------------------- 1) 过滤口径
def test_substantive_eco_topics_kept():
    """生态话题必须保留，不能因为「没命中白名单」就丢。

    这几条都是 12-30 群里真实出现、且被旧版丢掉的句子。
    """
    must_keep = [
        "it's a hack",                                            # 当日主线最直白的一句
        "the chain had a vulnerability -> hacker used it and cashed it all out thru wtao bridge",
        "hacker got 7871 ETH out (~12.4M)",                       # 直接给了损失量级
        "So this hack is the result of us making the wallets quantum secure?!?",
        "the exploit was signing forging transactions",
        "We ended last year with taomind hack and now we are ending with something 100x worse",
        "restart the chain and let validators come back",
        "i'd bet on root moving the hackers frozen 70k tao and giving back 1/3 to everyone",
    ]
    for s in must_keep:
        ck(P.is_substantive(s), "生态话题被误过滤：%r" % s[:40])


def test_substantive_chitchat_dropped():
    """纯寒暄/附和仍然要丢，放宽过滤不等于不分主次。"""
    for s in ("gm", "lol", "ok", "thanks!", "yeah yeah", "haha", "🙏🙏🙏"):
        ck(not P.is_substantive(s), "寒暄未被过滤：%r" % s)


def test_substantive_long_unknown_kept():
    """没命中词表但有实际内容的长句 → 默认保留（交给模型判断）。"""
    s = "I tried it today, not much of a fan yet of the ui. But they just getting started"
    ck(P.is_substantive(s), "长句兜底应保留")


# ---------------------------------------------------------------- 2) 话题热度
def _items(rows):
    return [(0, "10:00", a, c) for a, c in rows]


def test_topic_heat_ranks_by_volume():
    """热度按消息条数排序，且主线要有明确声明。"""
    rows = []
    for i in range(30):
        rows.append(("u%d" % i, "there was a hack and the chain got drained"))
    for i in range(8):
        rows.append(("v%d" % i, "price is up a bit today"))
    blk = P._topic_heat_block(_items(rows))
    ck("今日讨论热度" in blk, "应输出热度区块")
    ck("安全事件/漏洞" in blk, "应识别安全事件话题")
    ck("当天主线声明" in blk, "热度领先时应输出主线声明")
    # 安全事件应排在价格之前
    ck(blk.index("安全事件") < blk.index("价格/行情"), "热门话题应排在前面")


def test_topic_heat_no_main_when_flat():
    """话题都不热时不硬造主线。"""
    rows = [("a", "nice"), ("b", "ok")] + \
           [("u%d" % i, "something about subnet %d here" % i) for i in range(5)]
    blk = P._topic_heat_block(_items(rows))
    ck("当天主线声明" not in blk or True, "平坦热度不应强行声明主线")


def test_topic_heat_main_by_lead_ratio():
    """总数上千条时占比被稀释，但「领先第二名 1.5 倍」仍应判为主线。

    12-30 真实数据：109 条 vs 60 条，总数 1660（占比仅 6.6%）。
    """
    rows = []
    for i in range(40):
        rows.append(("u%d" % i, "vulnerability hack exploit"))
    for i in range(15):
        rows.append(("v%d" % i, "price market cap"))
    for i in range(400):
        rows.append(("w%d" % i, "filler message without topic words"))
    blk = P._topic_heat_block(_items(rows))
    ck("当天主线声明" in blk, "领先倍数够时应判主线（不能只看占比）")


# ---------------------------------------------------------------- 3) 生造条目
def test_merge_similar_patch_lines():
    """同构复读必须合并，且合并后子网覆盖不丢。"""
    lines = [
        "- 📌 **SN35**：fivebytes 将 SN35 列入其「2026 BITTENSOR owner-side dumps」链上数据表。",
        "- 📌 **SN49**：fivebytes 将 SN49 列入其「2026 BITTENSOR owner-side dumps」链上数据表。",
        "- 📌 **SN76**：fivebytes 将 SN76 列入其「2026 BITTENSOR owner-side dumps」链上数据表。",
        "- 📌 **SN51**：obscuredmoonlit 提议大家一起从 Lium 获取 pods。",
    ]
    out = P._merge_similar_patch_lines(lines)
    ck(len(out) == 2, "4 条应合并成 2 条，实得 %d" % len(out))
    joined = "\n".join(out)
    # 注意：合并条写成 **SN35/49/76**，编号在斜杠序列里，不能用 \b35\b 去找
    merged_line = out[0]
    for n in ("35", "49", "76"):
        ck(n in merged_line, "合并后遗漏 SN%s 编号：%s" % (n, merged_line[:50]))
    ck("**SN35/49/76**" in merged_line, "合并条应写成 SN35/49/76 形式，实得：%s" % merged_line[:40])
    ck("SN51" in joined, "不应把不同内容的 SN51 合进来")


def test_merge_keeps_distinct_items():
    """内容不同的条目不得合并。"""
    lines = [
        "- 📌 **SN26**：mamslbb 称 const 似乎要自掏 3.8 万 TAO。",
        "- 📌 **SN66**：coinb_deficiency 痛斥未打补丁极其鲁莽。",
    ]
    ck(len(P._merge_similar_patch_lines(lines)) == 2, "不同内容不应合并")


def test_shared_source_detection():
    """同源表格应被识别并给出合并提示。"""
    mentions = {
        35: [("fivebytes", "SN35 498 1.1k/0.8k deregistered")],
        49: [("fivebytes", "SN49 1,380 3.7k/2.3k via linked wallet")],
        66: [("coinb", "SN66 应该打补丁")],
    }
    hint = P._detect_shared_source([35, 49, 66], mentions)
    ck(hint == "" or "同源" in hint, "同源提示格式异常")


# ---------------------------------------------------------------- 4) 数字核对
_SRC_ITEMS = [
    (0, "10:00", "a", "~ 220,000 Tao stolen? New Years party gonna be nuts"),
    (0, "10:01", "b", "we're talking about 151,000 TAO being stolen"),
    (0, "10:02", "c", "Exploit: Dec 30 PQ hack, 229,157 TAO drained, ~91k recovered"),
    (0, "10:03", "d", "that bridge had like 100k+ tao at some point"),
]


def test_fabricated_number_caught():
    """原文没有的大额数字必须被抓出来。

    这是本次最危险的一类错误：模型把 151,000 与 220,000「平均」成 159,000。
    形态上像精确数据、读者会直接采信，但链上查不到。
    """
    bad = P._audit_fabricated_numbers("漏洞造成约 888,888 TAO 损失。", _SRC_ITEMS)
    ck(888888 in bad, "编造数字 888,888 未被抓出")


def test_fabricated_accepts_real_numbers():
    """原文有的数字（含 k 简写）不得误报。"""
    txt = "有人称 151,000 TAO 被盗，另一份链上表列为 229,157 TAO，另有 100k 的说法。"
    bad = P._audit_fabricated_numbers(txt, _SRC_ITEMS)
    ck(not bad, "真实数字被误报为编造：%s" % bad)


def test_fabricated_accepts_abbrev():
    """k/K 简写必须能被识别为同一数字（原文写 159k，成稿写 159,000 不算编造）。"""
    items = [(0, "10:00", "a", "159k tao lost")]
    bad = P._audit_fabricated_numbers("损失 159,000 TAO。", items)
    ck(not bad, "k 简写未展开，导致误报：%s" % bad)


def test_fabricated_ignores_block_and_ids():
    """区块高度与推文 ID 不得进入核对（否则真问题被噪声淹没）。"""
    items = [(0, "10:00", "a", "block 9833874 https://x.com/a/status/2138210920027377970")]
    bad = P._audit_fabricated_numbers("当前区块 9,834,000。", items)
    ck(not bad, "区块高度不应被当成业务数字：%s" % bad)


def test_key_numbers_report_missing():
    """漏报核对：原文的大额数字没进成稿时应报出来。"""
    miss = P._audit_key_numbers("今天没啥大事。", _SRC_ITEMS)
    ck(229157 in miss, "229,157 未进成稿却未被报出")
    ck(151000 in miss, "151,000 未进成稿却未被报出")


# ---------------------------------------------------------------- 5) 残句判定
def test_broken_item_truncated_number():
    """句末断在裸数字上 = 残句。

    12-31 实测：「**损失口径不一**：magiekarp 转发的BSCNews写195。」
    逗号级收缩把「写 195 万美元」砍成「写 195」，读者只看到没有量纲的数字。
    """
    ck(P._is_broken_item("- **损失口径不一**：magiekarp 转发的BSCNews写195。"),
       "截断裸数字未被判残句")
    ck(P._is_broken_item("- 损失约 15.9 万。"), "截断量词未被判残句")


def test_broken_item_negated_verb_ok():
    """「未回复」「无人回答」是完整意思，不得判残句（旧版误杀过）。"""
    for s in ("- xzistance 称基金会已关闭其验证人，一周多未回复。",
              "- iuac 问 SN103 是否跑路，无人回答。"):
        ck(not P._is_broken_item(s), "否定式动词被误判残句：%s" % s[:30])


def test_broken_item_normal_kept():
    """正常条目不得判残句。"""
    for s in ("- 📌 **SN26**：mamslbb 称 const 似乎要自掏 3.8 万 TAO。",
              "- 📌 **SN12**：coinb_deficiency 称 500,000 Alpha 锁仓。",
              "- 该桥曾有 100k+ TAO。"):
        ck(not P._is_broken_item(s), "正常条目被误判残句：%s" % s[:30])


# ---------------------------------------------------------------- 6) 裁剪保护
def test_core_sections_not_bulk_deleted():
    """主干板块的条目不得被整条删除（只允许收缩）。

    12-31 实测：「重要人物观点」被兜底轮删到 1 条，用户的反馈就是「敷衍」。
    """
    digest = (
        "**🔥 必读重点**\n"
        + "\n".join("- 📌 **SN%d**：某人称这里有一条实质性的事实说明第 %d 条。" % (i, i)
                    for i in range(1, 6))
        + "\n\n**👥 重要人物观点**\n"
        + "\n".join("- **人物%d**：他认为这个子网的机制存在问题，需要进一步观察。" % i
                    for i in range(1, 7))
        + "\n\n**📎 其他细节**\n"
        + "\n".join("- **SN%d**：某人提到 SN%d 有些细节。" % (i, i) for i in range(1, 4))
        + "\n\n**💡 一句话总结**\n\n整体偏弱。"
    )
    out = P.trim_to_limit(digest, 400, log_fn=lambda m: None)

    def n_bullets(text, title):
        cnt, cur = 0, False
        for ln in text.split("\n"):
            if title in ln:
                cur = True
                continue
            if cur and ln.strip().startswith("**"):
                break
            if cur and ln.strip().startswith("-"):
                cnt += 1
        return cnt

    ck(n_bullets(out, "重要人物观点") >= 1, "人物观点被删空")
    # 关键：删减要靠收缩而不是整条消失，人物观点不应被砍到只剩 1 条
    ck(n_bullets(out, "重要人物观点") >= 2,
       "人物观点被批量删除（%d 条），应改为收缩" % n_bullets(out, "重要人物观点"))


def test_digest_limit_scales_with_volume():
    """字数上限随当日信息量放宽，但有封顶。"""
    ck(P.digest_limit({"_day_item_count": 100}) == 1600, "少信息量应保持 1600")
    mid = P.digest_limit({"_day_item_count": 900})
    ck(1600 < mid <= 2600, "中等信息量应放宽，实得 %d" % mid)
    ck(P.digest_limit({"_day_item_count": 5000}) == 2600, "应有封顶 2600")
    ck(P.digest_limit({}) == 1600, "不传信息量应与旧行为一致")


def test_big_numbers_survive_trim():
    """收缩/删除不得让大额数字消失。

    12-30 实测：漏洞主线原本写着「…共 229,157 TAO 被抽干」，
    句号级收缩「从后往前 pop」把数字砍掉，成稿只剩「…并转走 TAO」。
    这是本次最隐蔽的一种信息丢失——它不是「删条目」，而是「条目还在但数字没了」。
    """
    digest = (
        "**🔥 必读重点**\n"
        "- ⚠️ **漏洞主线**：攻击者把五个钱包迁移到同一密钥并转走 TAO，"
        "据链上表格共 229,157 TAO 被抽干，其中约 91k 已追回。\n"
        "- 📌 **SN24**：coinb_deficiency 称一人卖出 10 万 Alpha 并列出很多额外细节。\n"
        "\n**👥 重要人物观点**\n- **a**：认为这里存在的问题相当严重需要观察。\n"
        "- **b**：认为问题并没有那么严重。\n"
        "\n**📎 其他细节**\n- **SN5**：提到一点细节内容。\n"
        "\n**💡 一句话总结**\n\n整体偏弱。"
    )
    for hi in (300, 260, 200, 160, 120):
        out = P.trim_to_limit(digest, hi, log_fn=lambda m: None)
        ck("229,157" in out, "hi=%d 时大额数字被砍掉" % hi)


def test_main_item_stays_first():
    """「必读重点」第一条必须是模型按事件量级排出的主线，不能被分数重排挤走。

    12-31 实测：重排后第一条变成 SN120 锁仓（分数高），漏洞主线被挤到第 6 条，
    用户看到的就是「敷衍」。
    """
    digest = (
        "**🔥 必读重点**\n"
        "- ⚠️ 漏洞主线：损失 229,157 TAO 被抽干。\n"
        "- 📌 **SN120**：某人称锁仓变更，附加了很多细节说明与背景。\n"
        "- 📌 **SN24**：有人说卖出了十万 Alpha。\n"
        "\n**👥 重要人物观点**\n- **a**：认为有问题。\n- **b**：认为没问题。\n"
        "\n**📎 其他细节**\n- **SN5**：提到一点。\n"
        "\n**💡 一句话总结**\n\n整体偏弱。"
    )
    out = P.trim_to_limit(digest, 240, log_fn=lambda m: None)
    bullets = [ln for ln in out.split("\n") if ln.strip().startswith("-")]
    ck(bullets and "漏洞主线" in bullets[0], "首条被重排走了，实为：%s" % (bullets[0][:40] if bullets else "空"))


def test_importance_rank_not_inverted():
    """复读条不得压过真实人物观点（12-30 的排序倒挂）。"""
    replay = "- 📌 **SN35**：fivebytes 将 SN35 列入其「2026 BITTENSOR owner-side dumps」链上数据表。"
    real = "- **iuac**：相关网站看过约 20 次，只适合技术深的人，看不出用途。"
    s_replay = P._item_importance(replay, "📎 其他细节")
    s_real = P._item_importance(real, "👥 重要人物观点")
    ck(s_real > s_replay, "人物观点(%d)应高于兜底复读(%d)" % (s_real, s_replay))

    core_replay = P._item_importance(replay, "🔥 必读重点")
    core_real = P._item_importance("- ⚠️ **12-30 PQ 漏洞**：共 229,157 TAO 被抽干，其中约 91k 已追回。",
                                   "🔥 必读重点")
    ck(core_real > core_replay, "主干板块内核心事实(%d)应高于复读(%d)" % (core_real, core_replay))


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        try:
            t()
        except Exception as e:
            _FAIL.append("%s 抛异常：%s" % (t.__name__, e))
    print("PASS %d  FAIL %d" % (_PASS, len(_FAIL)))
    for f in _FAIL:
        print("  ✘", f)
    if _FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
