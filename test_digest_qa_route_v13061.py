# -*- coding: utf-8 -*-
"""/retry 路由：频道名+日报/引用整句/上下文确认 → 日报问答，不读投研报告（v1.30.61）。

事故（12-11 12:10）：用户 `/retry DTAO price-talk日报"今晨 xzistance称Const愿意讨论
SN116 Carbon 的 IM…" 要求上下文确认`。旧判据 `_DIGEST_QA_POINTER` 只枚举
「刚才的日报/这份日报/今天的日报」，不认「DTAO price-talk日报」频道名写法；
核查词也不认「上下文确认」。于是没命中日报问答，掉进 `_research_question_sn`
（句里 SN116 + 疑问句 + SN116 近期有报告）→ 跑去读 5072 字投研报告，问牛答马。

修复要点（结构性，不再枚举关键词打补丁）：
  - 日报指针加「频道名+日报」（price-talk/rao/dtao/群/社区/频道…）；
  - 强核查词（上下文确认/原话确认/表述确认）单独命中即走日报问答；
  - 宽泛词（确认/这句/什么意思…）须配合日报指针或整句引用，防止抢走
    「SN23 phase4 是什么意思」这类真投研问答；
  - 投研问答 `_research_question_sn` 直接复用 `_is_digest_question` 一票否决，
    两处口径统一，杜绝漂移。
不依赖真实 key/网络。
"""
import pipeline as P
import tg_listener as T

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


ck(P.__version__ in ("1.30.61", "1.30.62", "1.30.63", "1.30.64", "1.30.65", "1.30.66", "1.30.67", "1.30.68", "1.30.69", "1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77", "1.30.78", "1.30.79", "1.30.80", "1.30.81", "1.30.82", "1.30.83", "1.30.84", "1.30.85", "1.30.86", "1.30.87"), "版本号 1.30.61+")


# ===== 1) 本次事故原句：必须走日报问答 =====
REAL = ('DTAO price-talk日报“今晨 xzistance称Const愿意讨论SN116 Carbon的IM，'
        '并预告下一场NS 会很激烈；随后称曾有子网承包商” 上下文确认')
ck(T._is_digest_question(REAL) is True, "事故原句（频道名+日报+上下文确认）→日报问答")
ck(T._research_question_sn(REAL) is None, "事故原句即使被问到也不判成 SN116 投研问答")

# 频道名 + 日报 各种写法
CHANNEL_CASES = [
    'DTAO日报里 xzistance 说 Const 愿讨论 SN116 的 IM，这句什么意思？',
    'price-talk日报那段关于SN116的表述确认一下',
    'rao日报里这段我没看懂，上下文是什么？',
    '刚生成的日报里 SN116 那句，帮我核实下原话',
    '社区日报 "Const 支持 SN116" 这句对吗？',
]
for fb in CHANNEL_CASES:
    ck(T._is_digest_question(fb) is True, "频道名+日报→日报问答：%s" % fb[:22])

# 整句引用 + 宽泛确认动词（无显式"日报"字样的场景）
QUOTED = '“今晨 xzistance称Const愿意讨论SN116 Carbon的IM，并预告下一场NS很激烈” 帮我确认下上下文'
ck(T._is_digest_question(QUOTED) is True, "整句引用+确认上下文→日报问答")

# ===== 2) 真正的投研报告问答：绝不能被抢走 =====
REPORT_CASES = [
    "SN23日报里提到的phase 4是什么？",
    "SN23 phase4 是什么意思？",
    "SN23 的 Phase 4 具体指什么",
    "SN116 的 IM 机制是什么？",
]
for fb in REPORT_CASES:
    ck(T._is_digest_question(fb) is False, "投研问答不被日报问答抢：%s" % fb[:24])

# ===== 3) 陈述句反馈不进问答（仍走重总结/投研重做）=====
for fb in ["SN34 是宣布转型不是跑路", "今天日报漏了 SN23 的进展"]:
    ck(T._is_digest_question(fb) is False, "陈述句不进日报问答：%s" % fb[:20])

# ===== 4) 旧事故回归：12-10 Cats/Const 表述核查仍命中 =====
OLD = ("刚才的日报，必读重点第一条，cats称const对此认可，表述是否正确，"
       "cats是非常反对116的新政策的，const表态的原话是什么")
ck(T._is_digest_question(OLD) is True, "旧事故（必读重点+表述核查）仍命中日报问答")

# ===== 5) 双保险：口径统一，_research_question_sn 对任何日报问答都返回 None =====
for fb in [REAL] + CHANNEL_CASES + [QUOTED, OLD]:
    ck(T._research_question_sn(fb) is None, "日报问答不被投研问答吞：%s" % fb[:20])

# ===== 6) 宽泛词单独出现不算日报问答（防误抢投研）=====
for fb in ["确认一下 SN23 phase4", "SN116 的 IM 是什么意思"]:
    ck(T._is_digest_question(fb) is False, "宽泛词单独出现不命中：%s" % fb[:20])

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
if FAIL:
    raise SystemExit(1)
