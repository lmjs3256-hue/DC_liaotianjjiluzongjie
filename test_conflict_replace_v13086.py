"""v1.30.86 自测：冲突口径改为「新消息直接替换旧结论 + 🔄 结论更新留痕」。

背景：2026-12-29 用户要求——
  「日报冲突规则更改为新消息替换旧消息，不要再人工核验，但是日报需做反馈，
    若有错误再人工反馈。」
即：不再产出「⚠️ 待人工确认」挂起专区，改为①正文直接写今日新说法；
②正文末尾「🔄 结论更新」留痕；③纠错交给人工事后反馈。

覆盖：
  1. strip_legacy_holds 能删干净旧格式挂起行，不误伤正常正文；
  2. extract_updates 能从正文中抽出散落的 🔄 行与独立小节；
  3. build_updates_section 渲染标题带条数；
  4. 提示词里已无「交人工确认」口径，且明确要求 🔄 留痕；
  5. 社区日报主流程端到端：输入旧格式挂起行 + 🔄 行，产出不含「待人工确认」、
     且末尾有「🔄 结论更新」小节。
"""
import io
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import community_digest as CD  # noqa: E402

_fails = []


def ck(cond, msg, extra=""):
    if cond:
        print("  ✅ %s" % msg)
    else:
        _fails.append(msg)
        print("  ❌ %s %s" % (msg, extra))


print("[1] strip_legacy_holds 删除旧格式挂起行")
dirty = """**🔥 社区热点**
- **SN55 NIOME** 收入说法有更新
⚠️待人工确认｜SN55 NIOME｜社区：taoscale 称 $120,000｜档案：2026-11-19 投研：团队自报｜冲突：可信度不一致
- **SN53 engy** 回购 696 TAO

**💡 一句话总结**
群内偏多。"""
clean = CD.strip_legacy_holds(dirty, log=lambda *_: None)
ck("待人工确认" not in clean, "挂起行已删除")
ck("SN55 NIOME** 收入说法有更新" in clean, "正文保留")
ck("SN53 engy** 回购 696 TAO" in clean, "其他正文保留")
ck(clean.count("\n") >= 4, "未把整段吃空")

print("[2] extract_updates 抽出散落 🔄 行")
with_upd = """**🔥 社区热点**
- 🔄 **SN55 NIOME** 更新：原「团队自报」→ 现「已查链上」
- 其他热点

**🔄 结论更新（今日消息替换旧结论，共 1 处）**
- 🔄 **SN53 engy** 更新：原「未回购」→ 现「已回购 696 TAO」"""
body, ups = CD.extract_updates(with_upd)
ck(len(ups) == 2, "抽到 2 条更新行", ups)
ck("🔄" not in body, "正文已剥离 🔄 行", body)
ck("其他热点" in body, "普通正文保留")
ck("结论更新" not in body, "旧更新小节标题已剥离")

print("[3] build_updates_section 渲染")
sec = CD.build_updates_section(ups)
ck(sec.startswith("**🔄 结论更新"), "标题正确", sec[:20])
ck("共 2 处" in sec, "条数正确")
ck(sec.count("- 🔄") == 2, "两条列表项")

print("[4] 提示词口径")
sp = CD.COMMUNITY_SYSTEM_PROMPT
ck("待人工确认" in sp and "禁止" in sp, "提示词明确禁止挂起")
ck("🔄 结论更新" in sp, "提示词要求 🔄 留痕")
ck("以今日社区消息为准" in sp, "提示词要求以今日为准")
ck("新消息直接替换旧结论" in sp or "新消息直接替换" in sp, "替换口径写明")

print("[5] 端到端：旧挂起行 + 🔄 行 → 无待确认、末尾有更新节")
sample = """**🔥 社区热点**
- **SN12 Horde** 跑路

**🧩 子网动态**
**SN55 NIOME**（3 条）
- 收入说法改成 $120,000

**👀 人物与观点**
- **const**：表示下周开流量闸门

**💡 一句话总结**
群内情绪偏空。

**🔄 结论更新（今日消息替换旧结论，共 1 处）**
- 🔄 **SN55 NIOME** 更新：原「收入为团队自报」→ 现「taoscale 称 $120,000」"""
sample = CD.strip_legacy_holds(sample, log=lambda *_: None)
b2, u2 = CD.extract_updates(sample)
out = b2 + "\n\n" + CD.build_updates_section(u2)
ck("待人工确认" not in out, "成稿无挂起表述")
ck(out.rstrip().endswith("）") or "🔄" in out.splitlines()[-1], "更新节在末尾", out.splitlines()[-1:])
ck("**🔄 结论更新" in out, "更新节标题存在")
ck("一句话总结" in out, "总结节保留")

print("[6] truncation_report 拦得住触顶硬截断")
good = ("**🔥 社区热点**\n- **SN12** 跑路\n\n**🧩 子网动态**\n**SN55**（3 条）\n- 收入改成 $120,000\n\n"
        "**👀 人物与观点**\n- **const**：表示下周开闸\n\n**💡 一句话总结**\n群内情绪偏空。")
ck(CD.truncation_report(good) == "", "完整成稿判定通过", CD.truncation_report(good))

bad1 = good.replace("**💡 一句话总结**\n群内情绪偏空。", "- **oli**：转推**bitts_io**，称其把**10")
ck(CD.truncation_report(bad1) != "", "触顶硬截断被拦（未闭合/奇偶）", CD.truncation_report(bad1))

bad2 = good + "**多出来的"
ck(CD.truncation_report(bad2) != "", "加粗不成对被拦", CD.truncation_report(bad2))

bad3 = good.replace("**💡 一句话总结**\n群内情绪偏空。", "")
ck("一句话总结" in CD.truncation_report(bad3), "缺总结节被拦", CD.truncation_report(bad3))

print()
if _fails:
    print("FAILED %d 项：" % len(_fails))
    for f in _fails:
        print("  -", f)
    sys.exit(1)
print("全部通过")
