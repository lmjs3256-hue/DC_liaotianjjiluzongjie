"""v1.30.18 回归：社区日报人物观点三要素（平台/回复对象/DC频道）+ 翻译信达雅。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import community_digest as CD
import pipeline as P

ok = 0
bad = 0

def check(name, cond, detail=""):
    global ok, bad
    if cond:
        ok += 1
        print("PASS", name)
    else:
        bad += 1
        print("FAIL", name, detail)

# ===== 1) 频道解析（数字备注=频道号）=====
check("数字备注→频道号", CD._parse_channel({"author": "xcolwell,备注:25", "platform": "discord", "sn": [25]}) == "SN25频道")
check("多频道号", CD._parse_channel({"author": "qbittensorlabs,备注:63,48", "platform": "discord", "sn": [48]}) == "SN63/48频道")
check("人名型备注不当频道", CD._parse_channel({"author": "consttt,备注:const", "platform": "discord", "sn": []}) == "")
check("人名备注+归属兜底", "SN81" in CD._parse_channel({"author": "consttt,备注:const", "platform": "discord", "sn": [81]}))
check("twitter 无频道", CD._parse_channel({"author": "const@const_reborn", "platform": "twitter", "sn": []}) == "")

# ===== 2) 回复对象 =====
check("RT @ 对象", CD._reply_target({"content": "RT @gradients_ai: We outperformed"}) == "@gradients_ai")
check("开头 @ 对象", CD._reply_target({"content": "@Nick hope it is just miscommunication"}) == "@Nick")
check("无对象", CD._reply_target({"content": "The network is stable enough"}) == "")

# ===== 3) 输入元数据标注 =====
m1 = CD._input_meta({"author": "xcolwell,备注:25", "platform": "discord", "sn": [25], "content": "hi"})
check("dc 频道标注", "dc" in m1 and "SN25频道" in m1, m1)
m2 = CD._input_meta({"author": "const@const_reborn", "platform": "twitter", "sn": [], "content": "RT @gradients_ai: x"})
check("X 回复对象标注", "X" in m2 and "@gradients_ai" in m2, m2)

# ===== 4) build_input 注入到全部人物段 =====
payload = {
    "day": "2026-12-01",
    "bounds": {},
    "stats": {"total": 2, "with_sn": 2, "by_platform": {"twitter": 1, "discord": 1}},
    "events": [
        {"id": "e1", "author": "xcolwell,备注:25", "platform": "discord", "sn": [25],
         "content": "Working to get it all deployed today in SN25", "occurredAt": 1796137000000},
        {"id": "e2", "author": "const@const_reborn", "platform": "twitter", "sn": [53],
         "content": "RT @gradients_ai: we beat AutoML on bittensor subnets", "occurredAt": 1796137100000},
    ],
}
block, sns, excerpts = CD.build_input(payload, cfg={})
check("人物段带频道标注", "SN25频道" in block, block[-800:])
check("人物段带回复对象", "@gradients_ai" in block)
check("人物段带平台简写", "(X)" in block or "（X" in block or "·X" in block)

# ===== 5) 提示词三要素 + 翻译铁律 =====
sp = CD.COMMUNITY_SYSTEM_PROMPT
check("提示词含人物三要素", "人物观点三要素" in sp)
check("提示词要求点名回复对象", "回复/转推对象" in sp or "回复 @谁" in sp)
check("提示词要求 DC 频道", "Discord 子网频道" in sp)
check("提示词信达雅铁律", "信达雅" in sp and "less painful" in sp)
check("提示词禁生硬直译", "生硬直译" in sp)

# ===== 6) 翻译兜底 =====
s = "const 表示：注销分配给质押者是降低 dTAO 投资痛苦的临时补贴，不代表个人拥有池内 TAO；"
fixed, n = CD.fix_hard_translation(s, log=lambda *_: None)
check("修正投资痛苦", "投资痛苦" not in fixed and "投资顾虑" in fixed, fixed)
check("修正计数", n >= 1, n)
check("无损其它内容", "不代表个人拥有池内 TAO" in fixed)

# ===== 6b) 元说明清洗 =====
dirty = ("**⚠️ 待人工确认**\n　社区消息：x\n\n"
         "让我先全面分析输入数据，理解关键信息\n"
         "关键要点分析：\n1. 日期 2026-12-01\n2. 事件 715 条\n\n"
         "让我开始构建报告。\n关于const的重要发言：\n- 转推@xxx\n\n"
         "**🔥 社区热点**\n- **const** 表示：某观点\n\n"
         "**💡 一句话总结**\n主线收束。\n")
clean = CD.strip_thinking_preamble(dirty, log=lambda *_: None)
check("删思考段", "让我先全面分析" not in clean and "关键要点分析" not in clean)
check("保留冲突专区", clean.startswith("**⚠️ 待人工确认"))
check("保留真实板块", "**🔥 社区热点**" in clean and "**💡 一句话总结**" in clean)
check("保留正文观点", "**const** 表示：某观点" in clean)

# ===== 6c) 正文闸门 =====
full = ("**🔥 社区热点**\n- const（X）转推 @gradients_ai：其称已超越商业 AutoML 平台，"
        "并将挑战机器学习博士，成为当日跨平台反复提到的焦点事件之一。\n\n"
        "**🧩 子网动态**\n- SN64 Chutes（3 条）：团队确认 Deepseek 旗舰模型上线，"
        "全链路端到端加密、无审查、可用加密资产匿名支付，无需邮箱或姓名注册。\n\n"
        "**👀 人物与观点**\n- **const**（dc·SN56频道）表示：网络已足够稳定，"
        "建议尽快建立 Gradients 与 Affine 的竞争机制，并称相关代码只是探索性设想。\n\n"
        "**💡 一句话总结**\n- 当日主线是 const 澄清注销机制与推广加密智能体，"
        "市场情绪在机制担忧与真实需求间拉扯。\n")
check("完整日报通过闸门", CD._looks_like_community_body(full))
check("元说明残篇被拦", not CD._looks_like_community_body("我已将当日715条命中消息梳理成按子网分组的中文日报"))
check("短文本被拦", not CD._looks_like_community_body("社区热点 子网动态"))
check("重试提示词", "四个小节" in CD._community_retry_prompt(CD.COMMUNITY_SYSTEM_PROMPT))

# ===== 7) 版本号 =====
check("version >= 1.30.18", tuple(int(x) for x in P.__version__.split(".")) >= (1, 30, 18), P.__version__)

print("\n==== 结果：%d PASS / %d FAIL ====" % (ok, bad))
if bad:
    raise SystemExit(1)
