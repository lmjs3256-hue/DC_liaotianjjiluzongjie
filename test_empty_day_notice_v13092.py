#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.92：空日占位稿显式化 + 排队不丢 healing 标志。

两个都是「测试红了很久、看起来像功能坏了、其实是判据/签名脱节」的问题：
1) test_thinking_draft_guard 的「历史日报全部过闸门」长期 65/67。
   失败的是 rao_2026-12-22 / 12-23 两个「当日无实质讨论」占位稿——60 字，
   天然过不了闸门 150 字下限。占位稿不走模型、本来不需要过闸门，
   是测试分母把它当成了真实日报。
2) test_queue_heading 的排队机制 9 项失败 + IndexError。
   worker 给 _run_pipeline_sync 传 healing=…，而测试 mock 的 fake_run(args, chat_id)
   不收这个参数，每次调用都抛 TypeError 被 except 吞掉，executed 永远是空的。
   修 mock 时又发现真缺陷：队列元组只存 4 个字段，healing 在「忙时入队」这一步丢失。
"""
import os
import sys
import time
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pipeline as P
import tg_listener as T

P.log = lambda *_a, **_kw: None
T.log = lambda *_a, **_kw: None

PASS = FAIL = 0


def t(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  OK  " + name + (("  [%s]" % detail) if detail else ""))
    else:
        FAIL += 1
        print(" FAIL " + name + (("  [%s]" % detail) if detail else ""))


# ================================================================ 1) 占位稿判据
print("== 1) 空日占位稿判据 ==")

t("常量存在且含两个占位符", "%s" in P.EMPTY_DAY_NOTICE_FMT
  and P.EMPTY_DAY_NOTICE_FMT.count("%s") == 2)

_real_notice = P.EMPTY_DAY_NOTICE_FMT % ("rao", "2026-12-22")
t("标准占位稿被识别", P._is_empty_day_notice(_real_notice) is True)
t("带页脚的占位稿也被识别",
  P._is_empty_day_notice(_real_notice + "\n\n---\n令牌：-/3 · 次数：1/2") is True)
t("占位稿过不了正文闸门（这是它的正常属性，不是缺陷）",
  P._looks_like_daily_body(_real_notice) is False)

# 反例：不能把真实日报、空串、其他 📭 文案误判成占位稿
t("真实日报不被误判",
  P._is_empty_day_notice("🔥 必读重点\n- SN44 Score 有新进展，Max 宣布双轨战略。") is False)
t("空串不被误判", P._is_empty_day_notice("") is False)
t("None 不被误判", P._is_empty_day_notice(None) is False)
t("普通 📭 文案不被误判（只认完整句式）",
  P._is_empty_day_notice("📭 今天没啥聊的") is False)
t("只有 📭 但改了措辞的不算占位稿",
  P._is_empty_day_notice("📭 rao 频道 2026-12-22 有少量讨论。") is False)

# ================================================================ 2) 生成处用同一常量
print()
print("== 2) 生成处与判据共用同一常量 ==")
_src = open(os.path.join(HERE, "pipeline.py"), encoding="utf-8").read()
_code = "\n".join(ln for ln in _src.split("\n") if not ln.lstrip().startswith("#"))
t("生成占位稿时用 EMPTY_DAY_NOTICE_FMT",
  "EMPTY_DAY_NOTICE_FMT % (channel_name, day_str)" in _code)
# 这条文案只应出现在常量定义处；再出现一次就说明有人又在别处内联了字面量，
# 两处文案一旦改一处就会出现「判据认不出真占位稿」的漂移。
_lit = "📭 %s 频道 %s 当日无与 Bittensor 子网/重要成员相关的实质讨论。"
t("占位文案只在内联定义处出现 1 次", _code.count(_lit) == 1,
  "实得 %d 次" % _code.count(_lit))

# ================================================================ 3) 历史文件按性质归类
print()
print("== 3) 历史 exports 按性质归类（不按文件名硬编码）==")
import glob
import re

daily = [p for p in glob.glob(os.path.join(HERE, "exports", "*.digest.txt"))
         if re.search(r"(dtao|rao)_\d{4}-\d{2}-\d{2}\.digest\.txt$", os.path.basename(p))]
real = [p for p in daily
        if not P._is_empty_day_notice(open(p, encoding="utf-8").read())]
placeholders = [p for p in daily
                if P._is_empty_day_notice(open(p, encoding="utf-8").read())]

t("历史日报里存在占位稿样本（确认判据不是空转）", len(placeholders) >= 1,
  "%d 个占位稿 / %d 个文件" % (len(placeholders), len(daily)))
_bad = [os.path.basename(p) for p in real
        if not P._looks_like_daily_body(open(p, encoding="utf-8").read())]
t("所有非占位稿的历史日报都能过闸门", not _bad, "不过的：%s" % (_bad or "无"))

# 测试文件里不应再出现按文件名排除的硬编码
_tg = open(os.path.join(HERE, "test_thinking_draft_guard_v13059.py"),
           encoding="utf-8").read()
_tg_code = "\n".join(ln for ln in _tg.split("\n") if not ln.lstrip().startswith("#"))
t("测试里不再按文件名硬编码排除 12-09",
  'os.path.basename(p) != "rao_2026-12-09.digest.txt"' not in _tg_code)
t("测试改用 _is_empty_day_notice 按性质排除",
  "_is_empty_day_notice" in _tg_code)

# ================================================================ 4) 队列保留 healing
print()
print("== 4) 排队时 healing 标志不丢 ==")
executed = []
T.safe_send = lambda chat, text, **kw: None
T.send_async = lambda chat, text, **kw: None
T._run_pipeline_sync = lambda args, chat_id, healing=False: executed.append(
    (list(args), chat_id, healing))
with T._BUSY_LOCK:
    T._BUSY = False
    T._PIPELINE_QUEUE.clear()
executed.clear()

with T._BUSY_LOCK:
    T._BUSY = True
_st = T.run_pipeline(["daily", "x"], -100, quiet=True, healing=True)
t("忙时自愈重推入队", _st == "queued", _st)
t("队列元组是 5 字段（含 healing）",
  len(T._PIPELINE_QUEUE) == 1 and len(T._PIPELINE_QUEUE[0]) == 5,
  str(len(T._PIPELINE_QUEUE[0]) if T._PIPELINE_QUEUE else 0) + " 字段")
t("队列里 healing 为 True",
  T._PIPELINE_QUEUE[0][4] is True,
  repr(T._PIPELINE_QUEUE[0][4] if T._PIPELINE_QUEUE else None))

T._pump_queue()
for _ in range(100):
    if executed:
        break
    time.sleep(0.02)
t("拉起后 worker 收到 healing=True",
  len(executed) == 1 and executed[0][2] is True,
  repr(executed[0][2] if executed else None))
for _ in range(100):
    with T._BUSY_LOCK:
        if not T._BUSY:
            break
    time.sleep(0.02)

# 反向：普通任务排队后 healing 仍为 False，不能一律置 True
with T._BUSY_LOCK:
    T._BUSY = False
    T._PIPELINE_QUEUE.clear()
executed.clear()
with T._BUSY_LOCK:
    T._BUSY = True
T.run_pipeline(["daily", "y"], -100, quiet=True)
t("普通任务排队后 healing 为 False", T._PIPELINE_QUEUE[0][4] is False)
T._pump_queue()
for _ in range(100):
    if executed:
        break
    time.sleep(0.02)
t("拉起后 worker 收到 healing=False",
  len(executed) == 1 and executed[0][2] is False,
  repr(executed[0][2] if executed else None))
for _ in range(100):
    with T._BUSY_LOCK:
        if not T._BUSY:
            break
    time.sleep(0.02)

# ================================================================ 5) 签名一致性
print()
print("== 5) worker 调用签名与 mock 约定一致 ==")
import inspect

_sig = inspect.signature(T._run_pipeline_sync)
t("_run_pipeline_sync 接受 healing 形参", "healing" in _sig.parameters,
  str(_sig))
_tq = open(os.path.join(HERE, "test_queue_heading_v1308.py"), encoding="utf-8").read()
t("排队测试的 fake_run 也接受 healing",
  re.search(r"def fake_run\(args, chat_id, healing=", _tq) is not None)

print()
print("合计 %d/%d 通过" % (PASS, PASS + FAIL))
if FAIL:
    sys.exit(1)
print("ALL PASS")
