# -*- coding: utf-8 -*-
"""v1.30.95 回归：时间线未来日期 + X 官方号误判 + 数据源失效必须在正文反馈。

三件事都来自 2027-01-02 SN71 那份报告的真实缺陷：

① 时间线首条写成 `2027-12-11`（今天 2027-01-02），于是 11-19/11-26 等历史条目
   全被归到 2027 年，倒序还把这条假的「未来事件」排到最前。
   根因：`base_year` 取「段内第一条带年份的条目」，模型写错一次全线跟着错。

② X 源整条 `X✗`：官方号 @leadpoetlabs 帖文里一句链上术语都没有，`topic_hits=0`，
   旧代码要求「名字对得上 **且** 命中 bittensor/tao/subnet 词表」才认定官方，
   于是真官推被判成「不可达」。同时 probe 用它（23.8s）在 6 个候选间耗掉 3.5 分钟。

③ 抓取失败只写在文件头「抓取状态」，推送的是正文，用户根本看不到 —— 于是
   「Poet-1 开放权重」这条官宣被悄悄漏掉，读者还以为报告覆盖了 X。
"""
import datetime
import inspect
import re
import sys

import subnet_research as S

TZ = datetime.timezone(datetime.timedelta(hours=8))
FAILS = []


def check(name, cond, extra=""):
    if cond:
        print("  PASS %s" % name)
    else:
        print("  FAIL %s %s" % (name, extra))
        FAILS.append(name)


def eq(name, got, want):
    check(name, got == want, "got=%r want=%r" % (got, want))


# ---------------------------------------------------------------- ① 未来日期
print("\n[1] 未来日期纠正")

# 今天 2027-01-02：12-11 应归到 2026，01-02 归到 2027
D1 = datetime.datetime(2027, 1, 2, 17, 0, tzinfo=TZ)
eq("跨年日 12-11 → 2026",
   S._tl_event_date("- 12-11 · X · ⚠️未验证", 2027, now=D1), (2026, 12, 11))
eq("跨年日 01-02 → 2027（当天算今年）",
   S._tl_event_date("- 01-02 · Y · ✅已验证", 2027, now=D1), (2027, 1, 2))

# 年内：2026-12-30 看 11-19 应仍是 2026
D2 = datetime.datetime(2026, 12, 30, 10, 0, tzinfo=TZ)
eq("年内 11-19 → 2026",
   S._tl_event_date("- 11-19 · Z · ⚠️未验证", 2026, now=D2), (2026, 11, 19))

# 年初：2026-01-05 看 12-20 应归到 2025
D3 = datetime.datetime(2026, 1, 5, 10, 0, tzinfo=TZ)
eq("年初 12-20 → 2025",
   S._tl_event_date("- 12-20 · W · ⚠️未验证", 2026, now=D3), (2025, 12, 20))

# 显式未来年份被纠正
eq("显式 2027-12-11 在 2027-01-02 下纠正为 2026",
   S._tl_event_date("- 2027-12-11 · V · ⚠️未验证", 2027, now=D1), (2026, 12, 11))

# 合理的历史年份不动（跨年报告要能写去年）
eq("显式 2026-11-19 不被误改",
   S._tl_event_date("- 2026-11-19 · U · ✅已验证", 2027, now=D1), (2026, 11, 19))

# 单行纠正：只改未来年份，格式其余部分原样保留
fixed = S._tl_fix_line_date("- 2027-12-11 · 群内 cryptoyoyo64 称在砸 · ⚠️未验证", D1)
check("单行纠正保留正文与验证状态", fixed.startswith("- 2026-12-11 · 群内")
      and fixed.endswith("⚠️未验证"), fixed)
eq("非未来日期原样返回",
   S._tl_fix_line_date("- 2026-11-19 · X · ⚠️未验证", D1), "- 2026-11-19 · X · ⚠️未验证")

# 整段兜底
DIG = ("**🗓 重要事件时间线**\n"
       "- 2027-12-11 · 群内 cryptoyoyo64 称 Mark 在砸 · ⚠️未验证\n"
       "- 11-26 · Discord 称目标市场是非技术人员 · ⚠️未验证\n"
       "- 01-02 · GitHub 最后更新在 01-02 · ✅已验证\n"
       "注：红色加粗为最新资讯\n"
       "**📊 当前数据**\n")
out, n = S._tl_fix_future_dates(DIG, log=lambda *_: None, now=D1)
eq("兜底纠正条数", n, 1)
check("兜底后正文无 2027-12（未来）", "2027-12" not in out, out)
check("兜底后历史条目原样保留", "- 11-26 ·" in out, out)

# 排序：纠正后的 2026-12-11 必须排在 2027-01-02 之后，且正文不再出现 2027-12
srt, st = S.sort_cap_timeline(DIG, log=lambda *_: None)
check("排序后不出现 2027-12", "2027-12" not in srt, srt)
lines = [ln for ln in srt.split("\n") if re.match(r"^\s*-\s*\d", ln)]
check("首条是今年 01-02（最新）", lines and "01-02" in lines[0], lines[:1])
# 2026-12-11 应被完整写出（跨年保留年份），且排在 01-02 之后
check("跨年条目保留完整年份并排在其后",
      len(lines) >= 2 and "2026-12-11" in lines[1], lines[:2])

# 排序幂等：再排一次不变
srt2, _ = S.sort_cap_timeline(srt, log=lambda *_: None)
eq("排序幂等", srt2, srt)

# ------------------------------------------------- ② 官方号不强制 topic_hits
print("\n[2] 官方号判定不再强制链上术语")

# 源码级断言：确认「名字命中 + 有原创贴文」这条独立认定分支存在，
# 且该分支自身不带 topic_hits 条件（否则 @leadpoetlabs 这种只讲产品的官推仍会被判不可达）
src = inspect.getsource(S.src_x)
check("存在「名字命中且有原创贴文」的官方认定分支",
      "trusted and name_in_id and own" in src, "")
_tail = src[src.find("trusted and name_in_id and own"):] if "trusted and name_in_id and own" in src else ""
_next = _tail.split("\n  ", 1)[0] if _tail else ""
check("该分支不附带 topic_hits 条件",
      "topic_hits" not in _next, _next[:80])
# 旧的唯一认定分支仍保留（官网/用户指定这类强证据）
check("强证据分支仍在（is_authority 直通）", "topic_hits >= 1 or is_authority" in src, "")

# 官推候选变体扩展到组织后缀
m = S._subnet_meta(71)
hi, lo = S._x_candidates(m, site_html="")
check("候选包含 leadpoetlabs（官网真官推）",
      any(h.lower() == "leadpoetlabs" for h in hi), hi)
check("候选上限放宽到 8", len(hi) <= 8, len(hi))

# x_user_posts 支持外部传入 prof，避免重复请求
sig = inspect.signature(S.x_user_posts)
check("x_user_posts 增加 prof 参数", "prof" in sig.parameters, list(sig.parameters))
check("prof 参数默认 None", sig.parameters["prof"].default is None, "")

# ------------------------------------------- ③ 抓取失败必须在正文里说
print("\n[3] 数据源失效必须在正文反馈")

w = S._source_health_section({
    "taostats": {"ok": True},
    "X": {"ok": False, "err": "Leadpoet:不可达；Leadpoet_ai:不可达"},
    "Google News": {"ok": False, "err": "超时跳过（>45s）"},
    "官网": {"ok": True},
})
check("告警节标题明确", "数据源告警" in w, w[:40])
check("列出失败的 X 源", "X 抓取失败" in w, w)
check("列出失败的 Google News", "Google News 抓取失败" in w, w)
check("写明可能漏掉什么", "新公告、新品" in w, w)
check("明确「不代表该渠道无动态」", "不代表该渠道无动态" in w, w)
check("成功源不出现", "官网 抓取失败" not in w and "taostats 抓取失败" not in w, w)

eq("全部成功时不产生告警节",
   S._source_health_section({"X": {"ok": True}, "官网": {"ok": True}}), "")
eq("空 sources 不炸", S._source_health_section({}), "")
eq("None 不炸", S._source_health_section(None), "")

# 告警节插入位置：在时间线之前、项目介绍之后
body = "**🎯 项目介绍**\nSN71 Leadpoet：面向销售团队的意向驱动AI。\n\n" + DIG
ins = S._insert_section(body, w, "🗓 重要事件时间线")
i_intro = ins.find("项目介绍")
i_warn = ins.find("数据源告警")
i_tl = ins.find("重要事件时间线")
check("告警节在项目介绍之后", i_intro >= 0 and i_warn > i_intro, (i_intro, i_warn))
check("告警节在时间线之前", i_warn < i_tl, (i_warn, i_tl))

# ------------------------------------------------ ④ 提示词年份改为动态
print("\n[4] 提示词不再写死年份、且带今天日期")

prompt = S.research_prompt(14)
today = datetime.datetime.now(TZ).strftime("%Y-%m-%d")
check("提示词含今天的完整日期", today in prompt, "")
check("提示词不再出现写死的 2026-10-30 示例", "2026-10-30" not in prompt, "")
check("提示词含「不许晚于今天」铁律", "不许晚于今天" in prompt, "")
check("提示词要求跨年往前推", "跨年往前推" in prompt, "")

# 传输层失败不能被当成「账号不存在」——2027-01-02 实测：连打 9 个候选把
# fxtwitter 打到超时，日志全写「账号不存在」，真官推 @leadpoetlabs 明明 4.6 秒可读。
check("超时判为网络失败", S._x_net_err("The read operation timed out"), "")
check("SSL EOF 判为网络失败", S._x_net_err("SSL: EOF occurred"), "")
check("429 判为网络失败", S._x_net_err("HTTP 429 Too Many Requests"), "")
check("404 不判为网络失败（真不存在）", not S._x_net_err("HTTP 404 Not Found"), "")
check("探测有总时长预算", isinstance(S._X_PROBE_BUDGET, int) and 30 <= S._X_PROBE_BUDGET <= 120,
      S._X_PROBE_BUDGET)

# x_profile_verbose 同时给出 profile 与失败原因
_pv = inspect.signature(S.x_profile_verbose)
check("x_profile_verbose 存在", callable(S.x_profile_verbose), "")
_eq = S.x_profile_verbose("")
check("空账号名返回 (None, 原因)", _eq[0] is None and bool(_eq[1]), _eq)

print("\n%s  共 %d 项，失败 %d 项" % (
    "OK" if not FAILS else "FAILED", 0, len(FAILS)))
if FAILS:
    print("失败项：" + "、".join(FAILS))
    sys.exit(1)
print("PASS 全部通过")
