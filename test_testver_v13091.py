# -*- coding: utf-8 -*-
"""testver.py 自测（v1.30.91）。

为什么单独测：这个模块被 12 个测试依赖，判错一次就会让「被测功能其实已回归」
被版本断言掩盖掉，或者反过来把没问题的版本判红。而它本身逻辑极短，值得钉死。
"""
import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from testver import at_least, in_range, _parts

PASS = FAIL = 0


def t(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  OK   %s" % name)
    else:
        FAIL += 1
        print("  FAIL %s  %s" % (name, extra))


print("== 1) _parts 解析 ==")
t("三段式", _parts("1.30.91") == (1, 30, 91))
t("两段式补 0", _parts("1.30") == (1, 30, 0))
t("单段补 0", _parts("2") == (2, 0, 0))
t("空串当 0", _parts("") == (0, 0, 0))
t("None 当 0", _parts(None) == (0, 0, 0))
t("带非数字字符仍能取数", _parts("v1.30.91-beta") == (1, 30, 91))

print("== 2) at_least 主路径 ==")
t("1.30.91 >= 1.30.70", at_least("1.30.91", "1.30.70"))
t("1.30.91 >= 1.30.91", at_least("1.30.91", "1.30.91"))
t("1.30.90 < 1.30.91", not at_least("1.30.90", "1.30.91"))
t("1.30.9 < 1.30.70（按数字比，不是按字符串比）", not at_least("1.30.9", "1.30.70"))
t("1.31.0 >= 1.30.99（进位上界）", at_least("1.31.0", "1.30.99"))
t("2.0.0 >= 1.99.99", at_least("2.0.0", "1.99.99"))

print("== 3) 关键：不能按字符串字典序比较 ==")
# 字符串比较下 "1.30.9" > "1.30.70"（因为 '9' > '7'），会漏掉真实降级
t("1.30.9 不被误判为 >= 1.30.70", not at_least("1.30.9", "1.30.70"))
# 字符串比较下 "1.9.0" < "1.30.0"（因为 '9' < '3' 不成立……实际 '9'>'3'），仍是错的方向
t("1.9.0 < 1.30.0（数字比较）", not at_least("1.9.0", "1.30.0"))

print("== 4) in_range ==")
t("区间内", in_range("1.30.75", "1.30.70", "1.30.80"))
t("等于下界", in_range("1.30.70", "1.30.70", "1.30.80"))
t("等于上界", in_range("1.30.80", "1.30.70", "1.30.80"))
t("低于下界", not in_range("1.30.69", "1.30.70", "1.30.80"))
t("高于上界", not in_range("1.30.81", "1.30.70", "1.30.80"))

print()
print("合计 %d/%d 通过" % (PASS, PASS + FAIL))
sys.exit(0 if FAIL == 0 else 1)
