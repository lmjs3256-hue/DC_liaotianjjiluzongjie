# -*- coding: utf-8 -*-
"""测试用的版本断言小工具（v1.30.91 新增）。

背景：项目里 12 个测试各自硬编码了一份 `P.__version__ in ("1.30.70", "1.30.71", ...)`
的白名单。每升一次版本号，就得回头把这 12 处白名单逐个追加——漏一个就 FAIL，
而 FAIL 的原因和被测功能毫无关系。这是纯粹的维护噪音，也是「同一个问题反复犯」
的典型：升版 → 12 个测试红 → 逐个补 → 下次再升再补。

本模块只做一件事：把「版本号在某个列表里」换成「版本号 >= 某个下限」。
测试真正想表达的一直是「这个功能从 vX 起就该在」，而不是「版本号恰好等于这 12 个值之一」。

用法：
    from testver import at_least
    ck(at_least(P.__version__, "1.30.70"), "流水线版本 v1.30.70+")

注意：只做数字逐段比较，不处理 prerelease 后缀（本项目版本号一直是
`1.30.91` 这种纯数字三段式，没有 `-beta` 之类的后缀）。
"""


def _parts(v):
    """把 '1.30.91' 拆成 (1, 30, 91)；遇到非数字段当 0，长度不齐补 0。"""
    out = []
    for seg in str(v or "").strip().split("."):
        dig = "".join(ch for ch in seg if ch.isdigit())
        out.append(int(dig) if dig else 0)
    while len(out) < 3:
        out.append(0)
    return tuple(out[:3])


def at_least(version, floor):
    """version >= floor 吗。"""
    return _parts(version) >= _parts(floor)


def in_range(version, lo, hi):
    """lo <= version <= hi 吗（少数测试确实要锁定上界时用）。"""
    v = _parts(version)
    return _parts(lo) <= v <= _parts(hi)
