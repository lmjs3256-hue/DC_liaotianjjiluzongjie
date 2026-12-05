#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.30：子网重要事件跟踪报告正文闸门回归。

2026-12-04 事故：SN117 的主模型初稿只有 85 字身份说明
「我是 Kimi…请提供输入或具体问题，我会按要求生成四段式报告」。
校对轮只按字数判缩水/扩写，废稿被保留；代码再把社区动态/频道补充拼上去，
最终推送了一个只有尾巴两段、四段骨架全缺的怪格式。
本测试确保：
  1) 身份说明/元说明/残篇/社区尾巴一律判为非法投研正文；
  2) 完整四段正文（即使写「未获取」）判为合法；
  3) 初稿不过闸门时严格指令重试一次，仍失败则抛错、不落盘、不推送。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import subnet_research as SR

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, extra)


IDENTITY = (
    "我是 Kimi，Moonshot AI（月之暗面）开发的 AI 助手，支持超长上下文阅读与多语言对话。"
    "关于我们子网的买方研究任务，请提供输入或具体问题，我会按要求生成四段式报告。"
)

COMMUNITY_TAIL = """**📢 当日社区动态（按人提炼）**
- 下面是只与 **SN117 everyframe.studio** 明确相关的发言要点： ⚠️未验证
- EveryFrame(X) 表示：同一提示词下，Vivix W1.2 以 2K 对比 Seedance 2.5 的 1080p，进行五轮水体、速度、细节等测试，每次消耗 27 credits。 ⚠️未验证
- TAO-update-DC(tg) 转推 @xeveryframe：发布 EveryFrame 更新，介绍 Vivix W1.2 与 Seedance 2.5 的五轮对比测试。 ⚠️未验证

**🔎 本子网频道讨论补充（DC 频道 · 2026-12-04、2026-12-03）**
- 117(dc) 未翻译原文：<@&1551661049617457202> https://x.com/xeveryframe/status/2128581124989333523 ⚠️未验证
小结：近两日该子网 DC 频道约 1 位成员发言；因自动提炼失败，以上仅列原文供参考。⚠️未验证
"""

META_REVIEW = """**🗓 重要事件时间线**
- 已核对，原文无新增事件。
**📊 当前数据**
当前价格：未获取
**💰 收入与回购**
- 收入：未获取
**📌 预期跟踪**
- 无可判定项
校对说明：改前原样校对｜只报差异｜用户原稿见上。
"""

VALID_NO_DATA = """**🗓 重要事件时间线**
- 2026-12-04 · 本期无外部资讯（X/新闻/官网 均未获取），无重大事件 · ⚠️未验证
- 2026-12-03 · 链上数据站未返回可用新字段，本期不写变化 · ⚠️未验证
注：<font color="red">**红色加粗**</font>为最新资讯

**📊 当前数据**
当前价格：未获取（数据源未返回）

**💰 收入与回购**
- 所有者收入：未获取（数据源未返回）
- 所有者回购：未获取（数据源未返回）
- 首次记录，下次投研起可对比变化

**📢 当日社区动态**
当日 dtt 关键词监控未抓到与 SN117（everyframe.studio）明确相关的社区消息，本节从略。⚠️未验证

**📌 预期跟踪**
- 盯官方 X 是否发布新版本 → 发布即兑现
- 盯数据站价格字段是否恢复 → 恢复即兑现
"""

VALID_NORMAL = """**🗓 重要事件时间线**
- 2026-12-04 · <font color="red">**📰 官方发帖宣布新版本上线 [X]**</font> · ✅已验证（官方X+官网）
- 12-03 · 社区群内称价格异动，未见公告 [社区] · ⚠️未验证（仅群内称）
注：<font color="red">**红色加粗**</font>为最新资讯

**📊 当前数据**
当前价格：0.002504 τ [bittensor.ai]

**💰 收入与回购**
- 所有者收入：160.59 τ/日 [bittensor.ai]
- 协议回购（近 30 天）：累计 9.85 τ [bittensor.ai]
- 所有者回购（近 30 天）：零（团队未用 owner cut 回购）[bittensor.ai]

**📢 当日社区动态**
- [社区][X 14:32] EveryFrame(X) 表示 Vivo W1.2 已完成五轮对比测试 · ⚠️未验证

**📌 预期跟踪**
- ✅已兑现：新版本上线 → 官方 X+官网均确认
- 盯回购地址是否发生买入 → 30 天内首次链上买入即兑现
"""

BAD = [
    ("身份说明", IDENTITY),
    ("社区尾巴", COMMUNITY_TAIL),
    ("元说明混四段", META_REVIEW),
    ("缺一段", VALID_NORMAL.replace("**📌 预期跟踪**", "**📌 待跟踪**")),
    ("残篇", "**🗓 重要事件时间线**\n- 一条没写完"),
    ("空稿", ""),
]
GOOD = [("无数据如实写", VALID_NO_DATA), ("正常稿", VALID_NORMAL)]

for name, text in BAD:
    check("拦截：" + name, not SR._looks_like_research_body(text), repr(text[:60]))
for name, text in GOOD:
    # 初稿闸门只验模型负责的四段；终检还要有代码插入的「项目介绍」
    check("放行四段（初稿）：" + name,
          SR._looks_like_research_body(text, require_intro=False), repr(text[:60]))
    with_intro = "**🎯 项目介绍**\nSN117 everyframe.studio 是 Bittensor 子网，主打逐帧视频精加工。\n\n" + text
    check("放行五段（终检）：" + name, SR._looks_like_research_body(with_intro), repr(text[:60]))

retry = SR._research_retry_prompt("原系统提示词")
check("重试提示含四段", all(w in retry for w in ("重要事件时间线", "当前数据", "收入与回购", "预期跟踪")))
check("重试提示声明介绍由代码生成", "项目介绍" in retry and "不要写" in retry)
check("重试提示禁身份说明", "不要写" in retry and "请提供输入" in retry)


# 闸门失败时 run_research 严格重试一次，仍失败则抛错、不落盘、不推送
def test_run_research_refuses_bad_body():
    orig_sr = {k: getattr(SR, k) for k in (
        "_subnet_meta", "chain_name", "apply_chain_name", "collect",
        "enrich_meta", "build_input")}
    orig_a = {k: getattr(SR.A, k) for k in ("get_arc_dir", "resolve_sn", "load_archive")}
    tmp = tempfile.mkdtemp(prefix="research_gate_")
    calls = []

    def fake_llm(_body, sp=None):
        calls.append(sp or "")
        return IDENTITY

    cfg = {"research_community_today": False, "research_sn_channel": False}
    thrown = ""
    try:
        SR.A.get_arc_dir = lambda _cfg: tmp
        SR.A.resolve_sn = lambda _arg, _cfg: 117
        SR.A.load_archive = lambda _dir, _sn: None
        SR._subnet_meta = lambda _sn: {"name": "everyframe.studio", "url": "", "github": ""}
        SR.chain_name = lambda _sn, log=None: ""
        SR.apply_chain_name = lambda meta, _name, log=None: meta
        SR.collect = lambda *a, **k: {}
        SR.enrich_meta = lambda meta, _sources, log=None: meta
        SR.build_input = lambda *a, **k: "dummy input"
        try:
            SR.run_research(cfg, "117", days=1, log=lambda *a: None,
                            llm=fake_llm, push=False)
        except RuntimeError as e:
            thrown = str(e)
        check("初稿失败抛错", "投研正文闸门" in thrown, thrown)
        check("严格指令重试一次", len(calls) == 2, "调用 %d 次" % len(calls))
        check("重试带四段要求", len(calls) > 1 and "重要事件时间线" in calls[1])
        check("废稿未落盘", not os.listdir(tmp), str(os.listdir(tmp)))
    finally:
        for k, v in orig_sr.items():
            setattr(SR, k, v)
        for k, v in orig_a.items():
            setattr(SR.A, k, v)


test_run_research_refuses_bad_body()

print("\n通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
