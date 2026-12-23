# -*- coding: utf-8 -*-
"""owner 锁仓比例（v1.30.80）单元测试。

覆盖三件最容易错的事：
  1) 口径：taostats 的 locked_alpha **不含治理锁**（SN53 实测 owner 锁了 19.26 万 α
     而 locked_alpha=0），分子必须把两者合并且不重复计算；
  2) 降级：leaderboard 取不到时比例写「未获取」，绝不用锁仓量冒充持仓、绝不编 100%；
  3) 取数路径：直达命中就不整表扫（省 18 页），直达失败才扫描，扫描不全要标注。
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import lock_report as LR
import challenge_intel as C


def _rao(alpha):
    """α → RAO 整数串（leaderboard 返回格式）。"""
    return str(int(round(alpha * 1e9)))


OWNER_CK = "5H8SFVCxk52ag1YSC5bQw7B84NRNhAtYWAP81jEPfuJ3VL8Q"
OWNER_HK = "5DXSBCCKH5ENuyHFNaAvtaMfbhEEWpjSJB4rzc4mJfsc1uvJ"
OTHER_CK = "5GZJzCoZ6PcWjDtGp6gKSh7rHgpMxWgd6vHMq8rUq6eKSsBs"


def _lb_row(ck, bal, locked=0.0, hk=OWNER_HK, sn=53, rank=4):
    return {"coldkey": ck, "hotkey": hk, "netuid": sn,
            "balance": _rao(bal), "locked_alpha": _rao(locked),
            "free_alpha": _rao(bal - locked), "subnet_rank": rank}


def _page(rows, total=0, page=1):
    return {"data": rows,
            "pagination": {"current_page": page, "per_page": 200,
                           "total_items": total or len(rows),
                           "total_pages": max(1, (total + 199) // 200) if total else 1,
                           "next_page": None}}



# v1.30.85：排名缓存会落盘，测试必须隔离 cache 目录。
# 否则 mock 出来的「1 个子网」快照会写进真实 cache/，之后真实查询命中它，
# 报告变成「第 1 / 1 名」——数据错得毫无痕迹（真实踩过这次）。
import shutil as _shutil
import tempfile as _tempfile

_ISO = {"dir": None, "orig": None}


def setUpModule():
    _ISO["dir"] = _tempfile.mkdtemp(prefix="lockcache_")
    _ISO["orig"] = (LR._rank_cache_path, LR._rank_pos_path)
    LR._rank_cache_path = lambda cfg: os.path.join(
        _ISO["dir"], "owner_lock_ratio_rank.json")
    LR._rank_pos_path = lambda cfg: os.path.join(
        _ISO["dir"], "owner_lock_positions.json")


def tearDownModule():
    if _ISO["orig"] is not None:
        LR._rank_cache_path, LR._rank_pos_path = _ISO["orig"]
    if _ISO["dir"]:
        _shutil.rmtree(_ISO["dir"], ignore_errors=True)


class _FakeAPI:
    """按 (path, params) 回放 fixture，记录每个请求，用于断言「有没有整表扫描」。"""

    def __init__(self, holder=None, pages=None, fail_holder=False, fail_pages=()):
        self.holder = holder
        self.pages = pages or {}
        self.fail_holder = fail_holder
        self.fail_pages = set(fail_pages)
        self.calls = []

    def __call__(self, cfg, path, params=None, log=None, _fast=False):
        params = params or {}
        self.calls.append(dict(params))
        if params.get("coldkey"):
            if self.fail_holder:
                raise RuntimeError("429")
            rows = self.holder if isinstance(self.holder, list) else \
                ([self.holder] if self.holder else [])
            return _page(rows, len(rows))
        p = int(params.get("page") or 1)
        if p in self.fail_pages:
            raise RuntimeError("429")
        return self.pages.get(p, _page([], 0, p))

    @property
    def scanned_pages(self):
        return [c for c in self.calls if not c.get("coldkey")]


def _patch(api):
    LR.G._api_get = api


# 节流只在真实网络下有意义；单测里必须关掉，否则 23 条用例要白等半分钟。
_ORIG_GAP = LR.TK.min_gap()


def setUpModule():
    LR.TK.set_min_gap(0)
    _ISO["dir"] = _tempfile.mkdtemp(prefix="lockcache_")
    _ISO["orig"] = (LR._rank_cache_path, LR._rank_pos_path)
    LR._rank_cache_path = lambda cfg: os.path.join(
        _ISO["dir"], "owner_lock_ratio_rank.json")
    LR._rank_pos_path = lambda cfg: os.path.join(
        _ISO["dir"], "owner_lock_positions.json")


def tearDownModule():
    LR.TK.set_min_gap(_ORIG_GAP)
    if _ISO["orig"] is not None:
        LR._rank_cache_path, LR._rank_pos_path = _ISO["orig"]
    if _ISO["dir"]:
        _shutil.rmtree(_ISO["dir"], ignore_errors=True)


class TestRatioCalc(unittest.TestCase):
    def setUp(self):
        self._orig = LR.G._api_get

    def tearDown(self):
        LR.G._api_get = self._orig

    def test_sn53_real_case(self):
        """SN53 真实口径：治理锁 192,619 α / 持仓 227,299 α → 84.7%，且不重复计协议锁。"""
        _patch(_FakeAPI(holder=_lb_row(OWNER_CK, 227298.7)))
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 192619.0)
        self.assertIsNotNone(r["ratio"])
        self.assertAlmostEqual(r["ratio"] * 100, 84.74, delta=0.05)
        self.assertAlmostEqual(r["total"], 227298.7, delta=1)
        self.assertAlmostEqual(r["locked"], 192619.0, delta=1)
        self.assertAlmostEqual(r["free"], 34679.7, delta=1)
        self.assertEqual(r["proto"], 0.0)
        self.assertTrue(r["src_ok"])

    def test_protocol_lock_added_without_double_count(self):
        """locked_alpha 是另一类锁：治理锁 50 万 + 协议锁 60 万 = 60 万（重叠不重复加）。

        locked_alpha=60 万里已含治理锁 50 万，只多出 10 万重叠加算，
        故总锁仓 60 万而不是 110 万；total 300 万 → 20%。
        """
        _patch(_FakeAPI(holder=_lb_row(OWNER_CK, 3_000_000, locked=600_000)))
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 500_000.0)
        self.assertAlmostEqual(r["locked"], 600_000, delta=1)
        self.assertAlmostEqual(r["ratio"] * 100, 20.0, delta=0.05)
        self.assertAlmostEqual(r["free"], 2_400_000, delta=1)

    def test_protocol_subset_of_gov_not_double_counted(self):
        """locked_alpha ≤ 治理锁时视为已含，不再叠加（防 190% 这种荒谬值）。"""
        _patch(_FakeAPI(holder=_lb_row(OWNER_CK, 1_000_000, locked=100_000)))
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 400_000.0)
        self.assertAlmostEqual(r["locked"], 400_000, delta=1)
        self.assertAlmostEqual(r["ratio"] * 100, 40.0, delta=0.05)
        self.assertLessEqual(r["ratio"], 1.0)

    def test_gov_exceeds_balance_uses_gov_as_total(self):
        """两源打架：治理锁 > leaderboard 持仓 → 总量取锁仓，比例 100%，并写明不一致。"""
        _patch(_FakeAPI(holder=_lb_row(OWNER_CK, 100_000)))
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 500_000.0)
        self.assertAlmostEqual(r["total"], 500_000, delta=1)
        self.assertAlmostEqual(r["ratio"], 1.0)
        self.assertIn("两源不一致", r["note"])

    def test_no_owner_coldkey(self):
        r = LR.owner_lock_ratio({}, 53, "", 1000.0)
        self.assertIsNone(r["ratio"])
        self.assertIn("owner", r["note"])

    def test_holder_missing_falls_back_to_scan(self):
        """直达未命中 → 自动改走整表扫描，扫到就给出比例。"""
        api = _FakeAPI(holder=None, pages={
            1: _page([_lb_row(OTHER_CK, 50_000), _lb_row(OWNER_CK, 120_000, rank=40)], total=2),
        })
        _patch(api)
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 60_000.0)
        self.assertAlmostEqual(r["balance"], 120_000, delta=1)
        self.assertAlmostEqual(r["ratio"] * 100, 50.0, delta=0.05)
        self.assertTrue(api.scanned_pages, "直达失败后应当扫描全表")

    def test_direct_hit_does_not_scan(self):
        """直达命中即停，不应再翻 18 页（成本控制的关键断言）。"""
        api = _FakeAPI(holder=_lb_row(OWNER_CK, 227_298.7))
        _patch(api)
        LR.owner_lock_ratio({}, 53, OWNER_CK, 192_619.0)
        self.assertEqual(api.scanned_pages, [], "直达命中后不应整表扫描")
        self.assertEqual(len(api.calls), 1)

    def test_scan_partial_flags_note(self):
        """翻页中途失败且没扫到 owner → 不算比例，并如实说明扫描不完整。"""
        api = _FakeAPI(holder=None, pages={
            1: _page([_lb_row(OTHER_CK, 1_000)], total=2000),
        }, fail_pages={2, 3, 4, 5, 6})
        _patch(api)
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 20_000.0)
        self.assertFalse(r["src_ok"])
        self.assertIsNone(r["ratio"], "没扫到持仓就不能算比例")
        self.assertTrue(r["note"], "必须给出说明，不能静默")

    def test_partial_scan_with_hit_marks_lower_bound(self):
        """扫到 owner 但翻页不完整 → 给比例（下限）并写明不完整，不假装精确。"""
        # total=1000 → 5 页；第 1 页命中、第 2~5 页全部失败（构造「扫到但不完整」）
        api = _FakeAPI(holder=None, pages={
            1: _page([_lb_row(OWNER_CK, 80_000)], total=1000),
        }, fail_pages={2, 3, 4, 5})
        _patch(api)
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 20_000.0)
        self.assertFalse(r["src_ok"], "翻页失败必须标记为不完整")
        self.assertAlmostEqual(r["ratio"] * 100, 25.0, delta=0.05)
        self.assertIn("下限参考", r["note"])

    def test_total_failure_returns_none_ratio(self):
        """leaderboard 全挂 → ratio=None，不用锁仓量冒充持仓（不编造 100%）。"""
        _patch(_FakeAPI(holder=None, fail_holder=True, fail_pages={1, 2, 3, 4, 5}))
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 192_619.0)
        self.assertIsNone(r["ratio"])
        self.assertIn("取数失败", r["note"])
        self.assertIn("限流", r["note"])

    def test_scan_breaker_fires_on_interleaved_failures(self):
        """失败页**交错**出现时也必须熔断（v1.30.82 修的正是这个）。

        真实场景：并发 3 路，成功页夹在失败页中间，连续失败计数一直被归零，
        旧判据（连续失败）形同虚设——实测 37 页里 17 页失败却一次没熔断，
        白跑 3 分多钟。判据改为累计失败占比后必须能拦住。
        """
        pages = {}
        for p in range(1, 41):                      # 40 页
            pages[p] = _page([_lb_row(OTHER_CK, 100)], total=8000, page=p)
        pages[2] = _page([_lb_row(OWNER_CK, 80_000)], total=8000, page=2)
        # 失败页交错：2~31 中隔一个失败，连续失败最多 1 → 旧判据必漏
        fails = {p for p in range(3, 32) if p % 2 == 1}
        api = _FakeAPI(holder=None, pages=pages, fail_pages=fails)
        _patch(api)
        res = LR._lb_scan({}, 4, OWNER_CK, 0)
        self.assertFalse(res["ok"])
        self.assertLessEqual(res["pages"], 20,
                             "累计失败超阈值应熔断，实际翻了 %s 页" % res["pages"])
        self.assertIn("失败占比", res["err"])

    def test_scan_breaker_stops_on_mass_rate_limit(self):
        """整段限流时熔断（v1.30.81）：不该把 37 页全翻一遍再给个覆盖率 55% 的数。"""
        api = _FakeAPI(holder=None, pages={
            1: _page([_lb_row(OWNER_CK, 80_000)], total=7400),   # 37 页
        }, fail_pages=set(range(2, 40)))
        _patch(api)
        res = LR._lb_scan({}, 4, OWNER_CK, 0)
        self.assertFalse(res["ok"])
        self.assertLessEqual(res["pages"], 12, "连续失败应尽早熔断，实际翻了 %s 页" % res["pages"])
        self.assertIn("失败占比", res["err"])

    def test_scan_no_breaker_when_failures_sparse(self):
        """零星失败不熔断：还要把剩余页扫完（否则覆盖率被人为压低）。"""
        # 页数按 _LB_PAGE 动态算：v1.30.85 把单页上限从 200 改回 100
        # （200 实测会 400 Bad Request），写死 10 页会让这条用例跟着翻车。
        import math
        total_pages = int(math.ceil(2000.0 / LR._LB_PAGE))
        pages = {p: _page([_lb_row(OTHER_CK, 100)], total=2000)
                 for p in range(1, total_pages + 1)}
        owner_page = min(2, total_pages)
        pages[owner_page] = _page([_lb_row(OWNER_CK, 80_000)], total=2000,
                                  page=owner_page)
        fail_page = max(1, total_pages - 3)
        api = _FakeAPI(holder=None, pages=pages, fail_pages={fail_page})
        _patch(api)
        res = LR._lb_scan({}, 4, OWNER_CK, 0)
        self.assertFalse(res["ok"], "有失败页就该标不完整")
        self.assertEqual(res["pages"], total_pages, "零星失败不该熔断")
        self.assertEqual(res["rows"], 1)

    def test_holder_absent_no_ratio(self):
        """owner 地址在 leaderboard 查不到 → 不算比例（否则会得出 100% 的反向结论）。"""
        _patch(_FakeAPI(holder=[], pages={1: _page([], 0)}))
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 400_000.0)
        self.assertIsNone(r["ratio"])
        self.assertIn("无法计算比例", r["note"])

    def test_scan_disabled_returns_no_ratio(self):
        """scan=False 且直达未命中 → 不扫描，直接判无持仓。"""
        api = _FakeAPI(holder=None, pages={1: _page([_lb_row(OWNER_CK, 9_999)], total=1)})
        _patch(api)
        r = LR.owner_lock_ratio({}, 53, OWNER_CK, 100.0, scan=False)
        self.assertIsNone(r["ratio"])
        self.assertEqual(api.scanned_pages, [])


class TestRatioRender(unittest.TestCase):
    def _d(self, ratio):
        return {"netuid": 53, "name": "engy", "threshold": 773692.0, "eligible": 4298288.0,
                "snap_at": None, "block": 9781883, "owner_coldkey": OWNER_CK,
                "owner_hotkey": OWNER_HK, "registration": "2024-11-06",
                "rows": [], "third": [], "owner_rows": [],
                "third_mass": 0.0, "third_conv": 0.0,
                "owner_mass": 192619.0, "owner_conv": 192619.0, "owner_ratio": ratio}

    def _txt(self, ratio):
        return LR.format_report(self._d(ratio))

    def test_block_present_and_tiered(self):
        txt = self._txt({"ratio": 0.947, "total": 203_000.0, "locked": 192_619.0,
                         "gov": 192_619.0, "proto": 0.0, "balance": 203_000.0,
                         "free": 10_381.0, "rows": 1, "scanned": 0, "total_items": 0,
                         "src_ok": True, "note": ""})
        self.assertIn("【owner 锁仓比例】", txt)
        self.assertIn("94.70%", txt)
        self.assertIn("弹药已接近枯竭", txt)
        self.assertIn("按 owner 地址精确查询", txt)

    def test_mid_tier_wording(self):
        txt = self._txt({"ratio": 0.45, "total": 100_000.0, "locked": 45_000.0,
                         "gov": 45_000.0, "proto": 0.0, "balance": 100_000.0,
                         "free": 55_000.0, "rows": 1, "scanned": 0, "total_items": 0,
                         "src_ok": True, "note": ""})
        self.assertIn("押注中等", txt)

    def test_low_tier_wording(self):
        txt = self._txt({"ratio": 0.05, "total": 1_000_000.0, "locked": 50_000.0,
                         "gov": 50_000.0, "proto": 0.0, "balance": 1_000_000.0,
                         "free": 950_000.0, "rows": 1, "scanned": 0, "total_items": 0,
                         "src_ok": True, "note": ""})
        self.assertIn("押注很轻", txt)

    def test_none_ratio_says_unavailable_not_zero(self):
        txt = self._txt({"ratio": None, "total": 0.0, "locked": 192_619.0, "gov": 192_619.0,
                         "proto": 0.0, "balance": 0.0, "free": 0.0, "rows": 0,
                         "scanned": 0, "total_items": 0, "src_ok": False,
                         "note": "leaderboard 取数失败"})
        self.assertIn("未获取", txt)
        self.assertIn("不由现有数据推算比例", txt)
        self.assertNotIn("100.00%", txt)

    def test_no_ratio_key_does_not_crash(self):
        """旧调用方（未加 with_ratio）拿到 None 也不能崩。"""
        txt = LR.format_report(self._d(None))
        self.assertIn("SN53", txt)
        self.assertNotIn("owner 锁仓比例", txt)

    def test_partial_scan_note_rendered(self):
        txt = self._txt({"ratio": 0.5, "total": 200_000.0, "locked": 100_000.0,
                         "gov": 100_000.0, "proto": 0.0, "balance": 200_000.0,
                         "free": 100_000.0, "rows": 2, "scanned": 400, "total_items": 3538,
                         "src_ok": False, "note": "总量扫描不完整（3 页取数失败），比例为下限参考"})
        self.assertIn("全表 3,538 行，已扫 400 行", txt)
        self.assertIn("⚠️ 总量扫描不完整", txt)


class TestCollectWithRatio(unittest.TestCase):
    """collect 集成：比例段失败不能拖垮锁仓明细（ok 仍为 True）。"""

    def setUp(self):
        self._rows = C._rows
        self._api = LR.G._api_get

    def tearDown(self):
        C._rows = self._rows
        LR.G._api_get = self._api

    def _lock(self, ck, hk, mass, owner=False):
        return {"netuid": 53, "coldkey": ck, "hotkey": hk,
                "amount_locked": str(int(mass * 1e9)), "amount_tao": str(int(mass * 1e9)),
                "conviction": str(int(mass * 1e9)), "is_owner_hotkey": owner,
                "is_owner_coldkey": owner, "perpetual": True}

    def _setup_rows(self):
        C._rows = lambda cfg, path, params=None, log=None, required=False: {
            "/v1/subnets/conviction": [self._lock(OWNER_CK, OWNER_HK, 192619, True)],
            "/v1/subnets/pools": [{"netuid": 53, "block_number": 1, "price": "0.0285",
                                   "alpha_out": str(int(4298288e9)),
                                   "subnet_protocol_alpha": "0",
                                   "timestamp": "2026-12-23T00:34:48.000Z"}],
            "/v1/subnets/metrics": [{"netuid": 53, "owner": OWNER_CK,
                                     "owner_hotkey": OWNER_HK,
                                     "registration_timestamp": "2024-11-06T00:00:00.000Z"}],
        }.get(path, [])

    def test_ratio_included_by_default(self):
        self._setup_rows()
        _patch(_FakeAPI(holder=_lb_row(OWNER_CK, 227298.7)))
        d = LR.collect({}, 53)
        self.assertAlmostEqual(d["owner_ratio"]["ratio"] * 100, 84.74, delta=0.05)

    def test_with_ratio_false_skips_lookups(self):
        self._setup_rows()
        api = _FakeAPI(holder=_lb_row(OWNER_CK, 227298.7))
        _patch(api)
        # v1.30.84：自锁率排名段本身也要查 leaderboard（每个子网 1 次），
        # 所以这里必须同时关掉 with_rank，才能断言「没有任何 leaderboard 请求」。
        # 只关 with_ratio 而留着排名段，请求会来自排名，不是比例，断言会误报。
        d = LR.collect({}, 53, with_ratio=False, with_rank=False)
        self.assertIsNone(d["owner_ratio"])
        self.assertEqual(api.calls, [], "with_ratio/with_rank 都关掉后不应发起 leaderboard 请求")

    def test_ratio_failure_keeps_report_ok(self):
        self._setup_rows()

        def boom(*a, **k):
            raise RuntimeError("429")
        _patch(boom)
        res = LR.run_lock_report({}, 53, push=False)
        self.assertTrue(res["ok"], "比例段失败不应让整份锁仓明细失败")
        self.assertIn("owner 锁仓比例", res["digest"])
        self.assertIn("未获取", res["digest"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
