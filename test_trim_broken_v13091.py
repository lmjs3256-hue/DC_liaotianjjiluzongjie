# -*- coding: utf-8 -*-
"""v1.30.91 残句拦截 + 纯数字语义判定修 400 回归测试。

实盘缺陷（12-29 成品 exports/dtao_2026-12-29.digest.txt）：
  `- 📌 **SN50**：kakashitao 问「为什么不买 Synth？`   ← 引号没闭合
  `- 📌 **SN88**：coinb_deficiency 表示。`              ← 只剩「谁+动词」，宾语全没了
对应日志：
  机械裁剪：编号条目收缩（54 分，108→34 字）→ 1600 字
  机械裁剪：逗号级收缩（48 分，40→23 字）→ 1782 字
即：不是模型写残，是收缩砍在了引号/宾语中间。

另一个实盘缺陷：
  纯数字语义判定失败（跳过这些候选）：... HTTP 错误 400:
  {"error":{"message":"Invalid request: the message with role 'user' must not be empty"}}
根因 `call_llm(cfg, "", ...)` 把 user 消息传了空串——这条功能从上线起就没生效过。
"""
import io
import os
import re
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pipeline as P

PASS = FAIL = 0
FAILS = []


def t(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  OK   %s" % name)
    else:
        FAIL += 1
        FAILS.append(name)
        print("  FAIL %s  %s" % (name, extra))


def nch(s):
    return P._nchars(s)


print("== 1) _is_broken_item 判据：引号/括号未闭合 ==")
t("左引号未闭合（实盘 SN50）", P._is_broken_item('- 📌 **SN50**：kakashitao 问「为什么不买 Synth？'))
t("右引号多出一个", P._is_broken_item('- 某人说」这句话'))
t("书名号未闭合", P._is_broken_item('- 提到《Bittensor 白皮书'))
t("中文括号未闭合", P._is_broken_item('- SN4 Targon（ttsheik单一信源待确认'))
t("圆括号未闭合", P._is_broken_item('- SN4 Targon (single source'))
t("引号成对 → 不算残句", not P._is_broken_item('- kakashitao 问「为什么不买 Synth？」'))
t("括号成对 → 不算残句", not P._is_broken_item('- ⚠️ SN4 Targon（ttsheik单一信源待确认）：官方钱包约100万Alpha。'))

print("== 2) _is_broken_item 判据：只剩动词无宾语 ==")
t("表示。→ 残句（实盘 SN88）", P._is_broken_item('- 📌 **SN88**：coinb_deficiency 表示。'))
t("称。→ 残句", P._is_broken_item('- 📌 **SN12**：elkio0807 称。'))
t("认为。→ 残句", P._is_broken_item('- 📌 **SN5**：fivebytes 认为。'))
t("追问。→ 残句", P._is_broken_item('- SN85 Vidaio：kakashitao追问。'))
t("无句号的「表示」→ 残句", P._is_broken_item('- 📌 **SN88**：coinb_deficiency 表示'))
t("带宾语的「表示…」→ 不算残句",
  not P._is_broken_item('- 📌 **SN5**：fivebytes 认为 Bittensor 正大举转向个性化 agents。'))
t("正常长条目 → 不算残句",
  not P._is_broken_item('- SN66 Arbos：kakashitao称无矿工排放仍大跌，下月开排放或更承压。'))
t("「观点」里带「认为」但句末是宾语 → 不算残句",
  not P._is_broken_item('- mamslbb 称 SN28 概念上更像 OpenRouter。'))

print("== 3) 空内容按残句处理 ==")
t("空串 → 残句", P._is_broken_item(""))
t("只有破折号 → 残句", P._is_broken_item("- "))
t("只有编号冒号 → 残句", P._is_broken_item("- 📌 **SN50**："))

print("== 4) 真实成品稿：两条残句都能被识别 ==")
_src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "exports", "dtao_2026-12-29.digest.txt")
if os.path.exists(_src):
    raw = open(_src, encoding="utf-8").read()
    _br = [ln for ln in raw.split("\n") if P._is_bullet(ln) and P._is_broken_item(ln)]
    t("成品稿里识别出残句", len(_br) >= 2, "实得 %d 条" % len(_br))
    t("SN50 那条被抓到", any("SN50" in x for x in _br))
    t("SN88 那条被抓到", any("SN88" in x for x in _br))
    # finalize 应该清掉它们
    _logs = []
    fixed = P.finalize_daily_digest(raw, log=_logs.append)
    t("finalize 后无残句",
      not any(P._is_bullet(ln) and P._is_broken_item(ln) for ln in fixed.split("\n")))
    t("finalize 后板块数仍为 4",
      sum(1 for ln in fixed.split("\n") if P._section_title(ln) is not None) == 4)
    t("finalize 打印了删除残句日志", any("残句" in m for m in _logs))
else:
    print("  SKIP 找不到 %s" % _src)

print("== 5) 收缩不会产出残句（引号在中间的那种）==")
_doc = """🔥 必读重点
- 📌 **SN50**：kakashitao 问「为什么不买 Synth？」，并补充说 Synth 的技术路线更像 Const 的子网，值得长期跟踪。
- 📌 **SN88**：coinb_deficiency 表示，这个钱包在 Const 接手之前就以 0.0025 买入，随后卖 Arbos 换成 SN12 Horde。
- ⚠️ SN4 Targon：官方钱包约 100 万 Alpha，零锁仓，团队称下月公布细则。

👥 重要人物观点
- iuac 称赞 SN86 RacksDock 产品，称所有者为 Carter，认为该团队交付节奏稳定。

📎 其他细节
- SN51 lium.io：capitalist_tao 判断获利了结将续，cats_cr 看好 Arbos 与 Lium。

💡 一句话总结
讨论围绕 Arbos、Affine 与消费端落地展开。
"""
for hi in (600, 450, 350, 300, 260):
    out = P.trim_to_limit(_doc, hi, log_fn=lambda m: None)
    br = [ln for ln in out.split("\n") if P._is_bullet(ln) and P._is_broken_item(ln)]
    secs = sum(1 for ln in out.split("\n") if P._section_title(ln) is not None)
    sn = set(P._SN_IN_TEXT.findall(out))
    t("hi=%d 无残句" % hi, not br, str(br))
    t("hi=%d 板块仍 %d 个" % (hi, secs), secs >= 3)
    t("hi=%d SN 编号未全丢" % hi, sn == {"50", "88", "4", "86", "51", "12"}, str(sorted(sn)))

print("== 6) 「宁超字数不写残句」：只有一条能删且会砍成残句时，允许超限 ==")
_doc2 = """🔥 必读重点
- 📌 **SN50**：kakashitao 问「为什么不买 Synth？」，并补充说 Synth 的技术路线更像 Const 的子网，值得长期跟踪。
- ⚠️ SN4 Targon：官方钱包约 100 万 Alpha，零锁仓，团队称下月公布细则。

👥 重要人物观点
- iuac 称赞 SN86 RacksDock 产品，称所有者为 Carter。

📎 其他细节
- SN51 lium.io：capitalist_tao 判断获利了结将续。

💡 一句话总结
讨论围绕 Arbos 展开。
"""
_out2 = P.trim_to_limit(_doc2, 60, log_fn=lambda m: None)
t("极限压缩下仍无残句",
  not any(P._is_bullet(ln) and P._is_broken_item(ln) for ln in _out2.split("\n")),
  _out2)
t("极限压缩下 SN 一条不丢",
  set(P._SN_IN_TEXT.findall(_out2)) == {"50", "4", "86", "51"},
  str(sorted(P._SN_IN_TEXT.findall(_out2))))

print("== 7) finalize 的残句清理有闸门保护（有内容板块 <3 就不删）==")
# 说明：这里不能简单喂一份「只有 2 个板块」的稿子——finalize 第 ① 步会先把
# 缺失标题补成空壳，送进闸门时看着像 4 个板块。所以必须用「标题都在、但有内容的
# 只有 1 个」这种真实形态：删掉残句后，其他两个板块只剩空标题。
_thin = """🔥 必读重点
- 📌 **SN88**：coinb_deficiency 表示。

👥 重要人物观点

📎 其他细节

💡 一句话总结
讨论围绕 Arbos 展开。
"""
_logs2 = []
_out3 = P.finalize_daily_digest(_thin, log=_logs2.append)
t("有内容板块不足 3 个时保留残句（不制造残篇）",
  any(P._is_broken_item(ln) for ln in _out3.split("\n") if P._is_bullet(ln)),
  repr(_out3))
t("并打印了未删原因", any("未删" in m for m in _logs2), str(_logs2))

# 反向验证：板块充足时必须真的删掉
_fat = """🔥 必读重点
- 📌 **SN88**：coinb_deficiency 表示。
- ⚠️ SN4 Targon：官方钱包约 100 万 Alpha，零锁仓。

👥 重要人物观点
- iuac 称赞 SN86 RacksDock 产品，称所有者为 Carter。

📎 其他细节
- SN51 lium.io：capitalist_tao 判断获利了结将续。

💡 一句话总结
讨论围绕 Arbos 展开。
"""
_logs3 = []
_out4 = P.finalize_daily_digest(_fat, log=_logs3.append)
t("板块充足时残句被删掉",
  not any(P._is_broken_item(ln) for ln in _out4.split("\n") if P._is_bullet(ln)),
  repr(_out4))
t("且打印了删除日志", any("删除" in m and "残句" in m for m in _logs3), str(_logs3))

print("== 8) 纯数字语义判定不再传空 user 消息（v1.30.91 修 400）==")
_src_code = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pipeline.py"),
                 encoding="utf-8").read()
# 只查**真正被执行的代码行**，跳过注释：注释里会引用 `call_llm(cfg, "", ...)` 说明历史缺陷
_code_only = "\n".join(ln for ln in _src_code.split("\n")
                       if not ln.lstrip().startswith("#"))
t('代码里没有 call_llm(cfg, "", ...) 这种空 user 调用',
  not re.search(r'call_llm\(\s*cfg\s*,\s*""\s*,', _code_only))

# 行为验证：mock call_llm，确认 user 消息非空且含候选
_orig_call = P.call_llm
_orig_bare = P.bare_number_candidates
_orig_log = P.log
_seen = {}


def _fake_call(cfg, user, system_prompt=None, tries=1, **kw):
    _seen["user"] = user
    _seen["sys"] = system_prompt or ""
    return "- 数字88"


# 静默生产日志：本测试会 mock 掉 call_llm，让 _semantic_bare_subnets 走「成功」路径
# 打印「纯数字语义判定：候选 1 个…」——不静默就会写进 run.log，成为假的生产记录。
P.log = lambda *_a, **_kw: None
P.call_llm = _fake_call
try:
    P.bare_number_candidates = lambda items: {88: ("alice", "88 这周涨得不错")}
    _r = P._semantic_bare_subnets({}, [], tag="")
    t("user 消息非空", bool((_seen.get("user") or "").strip()), repr(_seen.get("user")))
    t("user 消息含候选清单", "数字 88" in (_seen.get("user") or ""), repr(_seen.get("user")))
    t("system 消息含判定规则", "子网编号" in (_seen.get("sys") or ""))
    t("返回解析正确", _r == {88: [("alice", "88 这周涨得不错")]}, str(_r))
finally:
    P.call_llm = _orig_call
    P.bare_number_candidates = _orig_bare
    P.log = _orig_log

print("== 9) 幂等：残句过滤跑两遍结果一致 ==")
_o1 = P.finalize_daily_digest(_doc, log=lambda m: None)
_o2 = P.finalize_daily_digest(_o1, log=lambda m: None)
t("finalize 幂等", _o1 == _o2)

_tt1 = P.trim_to_limit(_doc, 300, log_fn=lambda m: None)
_tt2 = P.trim_to_limit(_tt1, 300, log_fn=lambda m: None)
t("trim_to_limit 幂等", _tt1 == _tt2, "差异：" + repr(_tt1[:80]) + " vs " + repr(_tt2[:80]))

print()
print("合计 %d/%d 通过" % (PASS, PASS + FAIL))
if FAILS:
    print("失败项：")
    for x in FAILS:
        print("  -", x)
    sys.exit(1)
