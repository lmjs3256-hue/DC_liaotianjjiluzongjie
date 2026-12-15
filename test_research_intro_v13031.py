#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.31：子网重要事件跟踪报告开头「🎯 项目介绍」回归。

用户要求：
  1) 报告开头一句话说清子网做什么，语言精炼通俗；
  2) 业务会变但不常变，有人工反馈时必须重新复核当前业务；
  3) 默认不额外调模型，避免为固定信息浪费 token。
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


META = {"sn": 117, "name": "everyframe.studio", "desc": "逐帧视频精加工",
        "url": "https://everyframe.studio/", "github": ""}

FOUR_SECTIONS = """**🗓 重要事件时间线**
- 2026-12-04 · <font color="red">**📰 官方发帖宣布新版本上线 [X]**</font> · ✅已验证（官方X+官网）
- 12-03 · 社区群内称价格异动，未见公告 [社区] · ⚠️未验证（仅群内称）
注：<font color="red">**红色加粗**</font>为最新资讯

**📊 当前数据**
当前价格：0.002504 τ [bittensor.ai]

**💰 收入与回购**
- 所有者收入：160.59 τ/日 [bittensor.ai]
- 所有者回购（近 30 天）：零（团队未用 owner cut 回购）[bittensor.ai]

**📌 预期跟踪**
- 盯官方 X 是否发布新版本 → 发布即兑现
- 盯回购地址是否发生买入 → 30 天内首次链上买入即兑现
"""

# 1) 业务反馈识别：只认业务词，改名不误判
check("业务词识别", SR._business_in_feedback("SN117 现在改做视频审查了"))
check("业务描述识别", SR._business_in_feedback("业务描述更新：做数据存储"))
check("改名不误判业务", not SR._business_in_feedback("127 已改名为 Zils"))
check("空反馈不误判", not SR._business_in_feedback(""))

# 2) 无业务反馈：直接取知识库描述，不调模型
calls = []
intro, changed = SR._project_intro_block(
    dict(META), feedback="", llm=lambda *a, **k: calls.append(k) or "不该被调用")
check("默认介绍含板块名", "🎯 项目介绍" in intro)
check("默认介绍通俗", "SN117 everyframe.studio：逐帧视频精加工。" in intro, intro)
check("不写Bittensor套话", "Bittensor" not in intro, intro)
check("默认不调模型", not calls, str(calls))

# 2b) 知识库/复核结果自带「是 Bittensor 子网」也要清掉，不重复占字数
intro, _ = SR._project_intro_block(
    {"sn": 130, "name": "demo", "desc": "是 Bittensor 的一个子网，做链上数据索引"})
check("清理自带套话", "Bittensor" not in intro and "做链上数据索引" in intro, intro)
check("默认无复核标记", not changed)

# 3) 有业务反馈：定向复核，用复核结果，不沿用旧描述
def recheck_llm(_body, **kwargs):
    calls.append(kwargs.get("system_prompt"))
    return "现主营企业级视频审查与剪辑自动化。"


intro, changed = SR._project_intro_block(dict(META), feedback="业务变了，现在做视频审查",
                                         llm=recheck_llm, text_block="官网称视频审查…")
check("业务复核走定向提示", SR._BUSINESS_RECHECK_PROMPT in calls, str(calls))
check("业务复核采用新描述", "企业级视频审查与剪辑自动化" in intro, intro)
check("业务复核记录旧描述", changed == "逐帧视频精加工", changed)

# 4) 业务复核失败：如实写未知，绝不编造
def broken_llm(_body, **kwargs):
    raise RuntimeError("mock upstream down")


intro, changed = SR._project_intro_block(dict(META), feedback="业务改做存储", llm=broken_llm)
check("复核失败写未知", "SN117 everyframe.studio：未知。" in intro, intro)
check("复核失败仍记录旧描述", changed == "逐帧视频精加工", changed)

# 6) v1.30.33：英文/笼统描述自检——用本次素材重写具体中文，不照抄、不烧无谓 token
def cn_recheck_llm(_body, **kwargs):
    calls.append(kwargs.get("system_prompt"))
    return "为创作者撮合品牌营销任务，按效果结算并回购平台代币。"


calls.clear()
_meta132 = {"sn": 132, "name": "kitani", "desc": "Uncensored language models for kitani.ai."}
intro, changed = SR._project_intro_block(
    _meta132, llm=cn_recheck_llm, text_block="官网称提供无审查大模型 API 并按量计费")
check("英文描述触发自检复核", SR._BUSINESS_RECHECK_PROMPT in calls, str(calls))
check("英文不再照抄", "Uncensored" not in intro and "品牌营销" in intro, intro)
check("复核成功记录旧描述", changed == "Uncensored language models for kitani.ai", changed)
check("复核中文写回meta", "品牌营销" in _meta132["desc"], _meta132)

calls.clear()
intro, changed = SR._project_intro_block(
    {"sn": 93, "name": "Bitcast", "desc": "去中心化创作者经济"},
    llm=cn_recheck_llm, text_block="官网称做创作者营销并按效果结算")
check("笼统描述触发复核", "品牌营销" in intro and "去中心化创作者经济" not in intro, intro)

# 短但具体（SN117 逐帧视频精加工）不复核，仍不调模型
calls.clear()
intro, changed = SR._project_intro_block(
    dict(META), llm=lambda *a, **k: calls.append(1) or "错", text_block="素材充足")
check("短而具体不复核", not calls and "逐帧视频精加工" in intro, intro)

# 复核吐英文 / 无素材：写未知，绝不把英文塞进报告
intro, changed = SR._project_intro_block(
    {"sn": 132, "name": "kitani", "desc": "Uncensored language models for kitani.ai."},
    llm=lambda *a, **k: "Still English models", text_block="素材")
check("复核吐英文走未知", "未知" in intro and "Still English" not in intro, intro)
intro, changed = SR._project_intro_block(
    {"sn": 132, "name": "kitani", "desc": "Uncensored language models for kitani.ai."},
    llm=lambda *a, **k: "不该被调用", text_block="")
check("无素材不照抄英文", "未知" in intro and "Uncensored" not in intro, intro)

# 旧版 llm 包装只收位置参数 sp：复核调用必须兼容，否则线上直接写「待复核」
_pos_ok = []
def pos_only_llm(_body, sp=None):
    _pos_ok.append(sp == SR._BUSINESS_RECHECK_PROMPT)
    return "为创作者撮合品牌营销任务，按效果结算。"


intro, changed = SR._project_intro_block(
    {"sn": 132, "name": "kitani", "desc": "Uncensored language models for kitani.ai."},
    llm=pos_only_llm, text_block="素材")
check("兼容仅位置参数llm", _pos_ok == [True] and "品牌营销" in intro, intro)

# 复核吐出重复项目名 / 「依托 Bittensor N 号子网」套话，必须清掉
def verbose_llm(_body, **kwargs):
    return "Bitcast为科技品牌撮合YouTube和X创作者制作赞助内容，依托Bittensor 93号子网运转。"


intro, changed = SR._project_intro_block(
    {"sn": 93, "name": "Bitcast", "desc": "去中心化创作者经济"},
    llm=verbose_llm, text_block="素材")
check("清重复项目名", "SN93 Bitcast：科技品牌撮合" in intro, intro)
check("清Bittensor套话", "Bittensor" not in intro, intro)


# 5) 端到端：报告开头插入介绍，且介绍在四段之前；默认不触发业务复核
def test_end_to_end():
    orig_sr = {k: getattr(SR, k) for k in (
        "_subnet_meta", "chain_name", "apply_chain_name", "collect",
        "enrich_meta", "build_input")}
    orig_a = {k: getattr(SR.A, k) for k in (
        "get_arc_dir", "resolve_sn", "load_archive", "sn_dir", "attach_research")}
    tmp = tempfile.mkdtemp(prefix="research_intro_")
    prompts = []

    def fake_llm(body, sp=None):
        prompts.append(sp or "")
        return FOUR_SECTIONS

    cfg = {"research_community_today": False, "research_sn_channel": False,
           "llm_verify_pass": False}
    try:
        SR.A.get_arc_dir = lambda _cfg: tmp
        SR.A.resolve_sn = lambda _arg, _cfg: 117
        SR.A.load_archive = lambda _dir, _sn: {}
        SR.A.sn_dir = lambda _dir, _sn: tmp
        SR.A.attach_research = lambda *a, **k: {}
        SR._subnet_meta = lambda _sn: dict(META)
        SR.chain_name = lambda _sn, log=None: ""
        SR.apply_chain_name = lambda meta, _name, log=None: meta
        SR.collect = lambda *a, **k: {}
        SR.enrich_meta = lambda meta, _sources, log=None: meta
        SR.build_input = lambda *a, **k: "dummy input"
        _title, digest, path = SR.run_research(
            cfg, "117", days=1, log=lambda *a: None, llm=fake_llm, push=False)
        check("成稿含项目介绍", "🎯 项目介绍" in digest, digest[:120])
        check("介绍在四段之前", digest.index("项目介绍") < digest.index("重要事件时间线"))
        check("未触发业务复核", SR._BUSINESS_RECHECK_PROMPT not in prompts)
        check("正文仍完整", SR._looks_like_research_body(digest), digest[:120])
        with open(path, encoding="utf-8") as f:
            saved = f.read()
        check("落盘含项目介绍", "🎯 项目介绍" in saved)
    finally:
        for k, v in orig_sr.items():
            setattr(SR, k, v)
        for k, v in orig_a.items():
            setattr(SR.A, k, v)


test_end_to_end()

# 7) 知识库完全没收录（SN132）：链上名/描述/官网要一起补进来，否则介绍没法复核
_empty = {"sn": 132, "name": "", "desc": "", "url": "", "github": ""}
_chain = {"name": "kitani", "desc": "Uncensored language models for kitani.ai",
          "url": "https://kitani.ai/", "github": ""}
_filled = SR.apply_chain_name(_empty, _chain, log=lambda *a: None)
check("空知识库补链上描述", _filled.get("desc") == _chain["desc"], _filled)
check("空知识库补链上官网", _filled.get("url") == _chain["url"], _filled)
# 档案已补上名字但描述仍空时也必须补齐（SN132 实测路径）
_partial = {"sn": 132, "name": "kitani", "desc": "", "url": "", "github": ""}
_filled2 = SR.apply_chain_name(_partial, _chain, log=lambda *a: None)
check("有名字缺描述也补链上",
      _filled2.get("desc") == _chain["desc"] and _filled2.get("url") == _chain["url"], _filled2)

print("\n通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
