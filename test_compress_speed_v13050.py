"""v1.30.50 回归：投研压缩「空转」三招。

1) compress_digest 低收益熔断：单轮删减 < max(100, 5%) 时停止模型压缩、
   交机械裁剪收尾（不再空耗一次 40 秒 LLM 调用）；
2) pretrim_research 机械粗裁：只删时间线冗余，红色资讯/社区动态/收入段/SN编号全保留；
3) compress_digest 的 pretrim 钩子：超长稿先机械裁再进模型；
4) TG 进度回执文本改为诚实时间估计（3-6 分钟）+ 阶段日志说明；
5) 既有调用点不传 pretrim 时行为不变（默认 None）。
"""
import re
import pipeline as P

# 测试中途会把 trim_to_limit 换成哨兵值、还会用假 pretrim 把 2387 字裁成 4 字，
# 这些都不是生产行为。关掉 pipeline 的日志落盘，避免污染 run.log
# （此前正是测试 fake pretrim 写了「压缩前机械粗裁：2387 → 4 字」，
#   查看线上日志时极易误判成真实故障）。
P.log = lambda *_a, **_kw: None

OK = [0]
BAD = []


def check(name, cond, detail=""):
    if cond:
        OK[0] += 1
    else:
        BAD.append("%s %s" % (name, detail))


# ---------- 1) 低收益熔断 ----------
# 构造：初稿 1000 字级别，模型第一轮只删 40 字（<5%），应立即熔断转机械裁剪。
# 用 monkeypatch call_llm 模拟「挤牙膏」，记录调用次数。
def long_draft():
    # 用 trim_to_limit 能识别的日报节名，确保熔断后机械兜底确实能裁到线内
    secs = []
    for title in ("**📎 其他细节**", "**⚠️ 风险汇总**", "**👥 重要人物观点**",
                  "**🔥 必读重点**"):
        secs.append(title + "\n" + "\n".join(
            "- %s第%d条独有内容编号%03d，陈述一个独立事实与数字%04d，不与其它条目重复。"
            % (title, j, j, 1000 + j) for j in range(12)))
    return "\n\n".join(secs)


draft = long_draft()
calls = {"n": 0}

orig_llm = P.call_llm
orig_trim = P.trim_to_limit
trim_calls = {"n": 0}


def fake_trim(d, hi, log_fn=None):
    trim_calls["n"] += 1
    return "OK"          # 用哨兵值验证「熔断后确实走了机械裁剪兜底」


def fake_llm(cfg, text, *a, **kw):
    calls["n"] += 1
    # 返回只比输入略短一点点的稿子（低收益）：去掉空白后字数几乎不变
    # 用「去尾 20 个非空白字符」精确控制删减量
    body = text.rstrip()
    return body[:-20]


try:
    P.call_llm = fake_llm
    P.trim_to_limit = fake_trim
    # sanitize 用恒等，避免去重逻辑掩盖「模型只删 20 字」的真实低收益
    out = P.compress_digest({}, draft, 0, 200, rounds=3,
                            sanitize_fn=lambda s: s)
finally:
    P.call_llm = orig_llm
    P.trim_to_limit = orig_trim

check("低收益只调用一次模型", calls["n"] == 1, "实际调用 %d 次" % calls["n"])
check("熔断后走机械裁剪兜底", trim_calls["n"] >= 1 and out == "OK",
      "trim调用 %d 次, out=%r" % (trim_calls["n"], out[:20]))

# 高收益场景：模型每轮删掉一半，应继续正常调用多轮（不被熔断误停）
calls2 = {"n": 0}


def fake_llm2(cfg, text, *a, **kw):
    calls2["n"] += 1
    return text[:len(text) // 2]


try:
    P.call_llm = fake_llm2
    P.trim_to_limit = orig_trim
    P.compress_digest({}, draft, 0, 200, rounds=3)
finally:
    P.call_llm = orig_llm
check("高收益不误熔断", calls2["n"] >= 2, "实际调用 %d 次" % calls2["n"])

# ---------- 2) pretrim_research 保护项 ----------
report = """# 测试报告

**🎯 项目介绍**
某子网简介。

🗓 重要事件时间线
- 2026-12-09 · <font color="red">**📰 最新资讯 A，带红色标记 [X]**</font> · ⚠️未验证
- 12-08 · 最后一次更新：12-06，改的是证据与溯源；近 30 天 38 次提交（重复）
- 12-06 · 最后一次更新：12-06，改的是证据与溯源；近 30 天 38 次提交（重复）
- 11-20 · Florian 称 REAX（SN92）改进合约设置 [群聊] · ⚠️未验证
- 本期神经元 256/256 已满员，注册窗口仍开放，新矿工需 burn TAO 抢 slot · ✅已验证

📊 当前数据
当前价格：0.018 τ

💰 收入与回购
- 排放比例分配：所有者 26% / 矿工 33% / 验证人 41%
- 链上排放收入：52 τ/日

**📢 当日社区动态（按人提炼）**
- alice(X) 表示：观点一 ⚠️未验证
- bob(X) 转推 @x：观点二 ⚠️未验证

📌 预期跟踪
- 关注点一
"""

pre = P.pretrim_research(report, 200, log_fn=lambda m: None)
check("机械粗裁确实变短", P._nchars(pre) < P._nchars(report))
check("红色资讯保留", '<font color="red">**📰' in pre)
check("SN编号条目保留", "SN92" in pre)
check("收入段保留", "收入与回购" in pre and "排放比例分配" in pre)
check("当前价格保留", "当前价格" in pre)
check("社区动态两条全留", "alice(X) 表示" in pre and "bob(X) 转推" in pre)
check("重复行删掉一条", pre.count("最后一次更新：12-06") == 1,
      "剩 %d 条" % pre.count("最后一次更新：12-06"))
check("时间线至少留3条", sum(1 for l in pre.split("\n")
                         if l.strip().startswith("- ") and "·" in l) >= 3)

# 不认识结构 → 原样返回
weird = "随便一段没有投研小节结构的文字。"
check("非投研结构原样返回", P.pretrim_research(weird, 5) == weird)

# ---------- 3) pretrim 钩子接入 ----------
# pretrim 先裁到 5 字以内，则 compress_digest 直接返回、不再调模型
called = {"n": 0}


def fake_llm3(cfg, text, *a, **kw):
    called["n"] += 1
    return text


try:
    P.call_llm = fake_llm3
    hooked = P.compress_digest({}, draft, 0, 200,
                               pretrim=lambda d, hi: d[:5], rounds=3)
finally:
    P.call_llm = orig_llm
check("pretrim 先把字数压到线内", P._nchars(hooked) <= 5, "实际 %d" % P._nchars(hooked))
check("pretrim 到位后不再调模型", called["n"] == 0, "调用 %d 次" % called["n"])

# ---------- 4) TG 回执文本 ----------
tsrc = open("tg_listener.py", encoding="utf-8").read()
check("TG 去掉误导的1-3分钟", "约 1-3 分钟" not in tsrc)
check("TG 改为3-6分钟估计", "通常 3-6 分钟" in tsrc)
check("TG 说明不是卡住", "不是卡住" in tsrc)

# ---------- 5) 默认行为不变 ----------
check("pretrim 默认 None", "pretrim=None" in
      open(P.__file__, encoding="utf-8").read().split("def compress_digest")[1][:400])

print("=== %d passed, %d failed ===" % (OK[0], len(BAD)))
for b in BAD:
    print("FAIL:", b)
if BAD:
    raise SystemExit(1)
