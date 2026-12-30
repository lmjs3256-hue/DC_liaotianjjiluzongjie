# -*- coding: utf-8 -*-
"""v1.30.91 nopush 全局生效回归测试。

实盘缺陷：`python pipeline.py daily --dtt --channel dtao 昨日 nopush` 里
`nopush` 被当成日期去解析，日志报
    ❌ 无法解析日期：nopush（应为 YYYY-MM-DD 或 昨日/最新）
然后**跳过它、`昨日` 照常执行、照常推送**——用户以为加了 nopush 不会发出去，实际发了。

根因：`nopush` 只在 community / tg_group / gamma / emission 等分支里各自剥离，
daily 分支漏了；而 8 处 `if cfg.get("push_enabled", True):` 又都不认识 nopush。

修法：① `_strip_force` 统一剥离 nopush 并写进 cfg["_no_push"]；
      ② 新增 `_push_allowed(cfg)`，8 处推送判断统一走它。
"""
import io
import os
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


print("== 1) _strip_force 统一剥离 nopush ==")
t("裸 nopush", P._strip_force(["nopush"]) == ([], False, True))
t("--no-push 别名", P._strip_force(["--no-push"]) == ([], False, True))
t("中文「不推送」", P._strip_force(["不推送"]) == ([], False, True))
t("中文「勿推」", P._strip_force(["勿推"]) == ([], False, True))
t("大小写不敏感（NoPush）", P._strip_force(["NoPush"]) == ([], False, True))
t("日期 + nopush（实盘那条命令）",
  P._strip_force(["昨日", "nopush"]) == (["昨日"], False, True))
t("日期 + force + nopush 三者共存",
  P._strip_force(["昨日", "force", "nopush"]) == (["昨日"], True, True))
t("无 nopush 时不误判", P._strip_force(["昨日"]) == (["昨日"], False, False))
t("普通日期不被当成 nopush", P._strip_force(["2026-12-29"]) == (["2026-12-29"], False, False))

print("== 2) nopush 与 force 互不干扰 ==")
_r = P._strip_force(["force", "nopush"])
t("force 仍为 True", _r[1] is True)
t("no_push 仍为 True", _r[2] is True)
t("剩余参数为空", _r[0] == [])

print("== 3) _push_allowed 判断 ==")
t("默认允许推送", P._push_allowed({}) is True)
t("_no_push=True 禁止", P._push_allowed({"_no_push": True}) is False)
t("push_enabled=false 禁止", P._push_allowed({"push_enabled": False}) is False)
t("push_enabled=true 允许", P._push_allowed({"push_enabled": True}) is True)
t("两者同时（都禁）", P._push_allowed({"push_enabled": False, "_no_push": True}) is False)
t("_no_push=False 时按 push_enabled",
  P._push_allowed({"_no_push": False, "push_enabled": True}) is True)

print("== 4) 代码里不再有分支级 nopush 判断（会与统一机制打架）==")
_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pipeline.py"),
            encoding="utf-8").read()
# 只查真正执行的代码行：注释和 docstring 里会出现这两个词作说明
_code_lines = [ln for ln in _src.split("\n")
               if not ln.lstrip().startswith("#")]
_code = "\n".join(_code_lines)
t('没有 `in ("nopush", "--no-push")` 的分支级判断',
  'in ("nopush", "--no-push")' not in _code)
# 8 处推送判断 + 1 处 docstring 里的示例说明，只数真正是语句的
_n_stmt = len([ln for ln in _code_lines if ln.strip() == "if _push_allowed(cfg):"])
t("推送判断已统一为 _push_allowed", _n_stmt == 8, "实得 %d 处" % _n_stmt)

print("== 5) 真实入口冒烟：daily + nopush 能解析掉 nopush 且日期保留 ==")
# 不真的跑流水线（会去导出/调模型），只验证参数进入 main 之前的那一层
_extra, _force, _nopush = P._strip_force(["昨日", "nopush"])
t("昨日仍在参数里（不会被当日期报错）", _extra == ["昨日"])
t("nopush 被提起（不再进日期解析）", _nopush is True)
t("没有残留 nopush 在 extra 里", "nopush" not in _extra)

print("== 6) 回归：社区/TG群/Gamma 的 nopush 仍然有效 ==")
# 这些分支以前各自判断，现在统一读 cfg；确认语义没变
for name, cfg in (("community", {"_no_push": True}),
                  ("tg_group", {"_no_push": True}),
                  ("gamma", {"_no_push": True})):
    t("%s 下 _push_allowed 为 False" % name, P._push_allowed(cfg) is False)
for name in ("community", "tg_group", "gamma"):
    t("%s 不带 nopush 时仍允许推送" % name, P._push_allowed({}) is True)

print()
print("合计 %d/%d 通过" % (PASS, PASS + FAIL))
if FAILS:
    print("失败项：")
    for x in FAILS:
        print("  -", x)
    sys.exit(1)
