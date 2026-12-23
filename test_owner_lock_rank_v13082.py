# -*- coding: utf-8 -*-
"""全网项目方锁仓排名（v1.30.82）单元测试。

这个功能最容易错的是**口径**，不是排序。覆盖：
  1) 排名主口径必须是 amount_tao 而非 amount_locked（α）：
     各子网 α 价格差几倍，按 α 排会让便宜子网虚高；
  2) owner 侧判定必须与 collect() 同源（is_owner_* / coldkey==owner /
     hotkey==owner_hotkey），否则「本子网数字」和「排名里的本子网数字」对不上；
  3) owner 锁仓为 0 的子网不参与排名（没锁就没得排），但不能因此把名次算错；
  4) 取数失败要降级成「未获取」，绝不编名次、绝不显示成「第 0 名」；
  5) 渲染侧：榜首对比、相邻名次差距、无第三方锁仓的告警都要出现。
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import lock_report as LR

# 治理锁仓行：amount_locked / amount_tao / conviction 都是 RAO 整数串
def row(sn, ck, hk, alpha, tao, conv=None, owner_hk=False, owner_ck=False):
    return {
        "netuid": sn, "coldkey": ck, "hotkey": hk,
        "amount_locked": str(int(round(alpha * 1e9))),
        "amount_tao": str(int(round(tao * 1e9))),
        "conviction": str(int(round((conv if conv is not None else alpha) * 1e9))),
        "is_owner_hotkey": owner_hk, "is_owner_coldkey": owner_ck,
        "perpetual": True,
        "timestamp": "2026-12-23T06:00:00.000Z",
        "block_number": 9780000,
    }


OWNER_4_CK = "5CXGPMnq9RCCLUEvp9G2iUuabw69TSFM155UVS1S4Zmusaxv"
OWNER_4_HK = "5ERJLYPFSqWb7pv2NF64AnGjz5dL6DmJrsQ9WjiWy7ANrsJ8"
OTHER_CK = "5GZJzCoZ6PcWjDtGp6gKSh7rHgpMxWgd6vHMq8rUq6eKSsBs"

# 通用 fixture 用的 owner / 对手（与 SN4 无关）
OWNER_CK = "5FTestOwnerColdkey000000000000000000000000000"
OWNER_HK = "5FTestOwnerHotkey0000000000000000000000000000"


def _fake_rows(rows, mets=None, pools=None, fail_path=None):
    """替换 challenge_intel._rows：按 path 分发，模拟 taostats。"""
    def _rows(cfg, path, params=None, log=None, required=False):
        if fail_path and path == fail_path:
            if required:
                raise RuntimeError("conviction 取数失败：429")
            return []
        if path == "/v1/subnets/conviction":
            return list(rows)
        if path == "/v1/subnets/metrics":
            return list(mets or [])
        if path == "/v1/subnets/pools":
            return list(pools or [])
        return []
    return _rows



# v1.30.85：排名缓存会落盘，测试必须隔离 cache 目录。
# 否则 mock 出来的「1 个子网」快照会写进真实 cache/，之后真实查询命中它，
# 报告变成「第 1 / 1 名」——数据错得毫无痕迹（真实踩过这次）。
import shutil as _shutil
import tempfile as _tempfile

_ISO = {"dir": None, "orig": None}

# 单测不需要真实节流（v1.30.84 默认间隔 1.1s，不关会凭空慢十几秒）。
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


class TestRankCalc(unittest.TestCase):
    def setUp(self):
        self._orig = LR.C._rows

    def tearDown(self):
        LR.C._rows = self._orig

    def test_rank_by_tao_not_alpha(self):
        """核心口径：α 多但 TAO 少，名次必须按 TAO 排。

        SN10 锁 1,000,000 α 但只值 1,000 TAO（α 便宜）；
        SN20 锁 10,000 α 却值 5,000 TAO（α 贵）。
        按 α 排 SN10 第一，按 TAO 排 SN20 才是第一。
        """
        rows = [
            row(10, OWNER_CK, OWNER_HK, 1_000_000, 1_000),
            row(20, OWNER_CK + "x", OWNER_HK + "x", 10_000, 5_000),
        ]
        mets = [{"netuid": 10, "owner": OWNER_CK, "owner_hotkey": OWNER_HK},
                {"netuid": 20, "owner": OWNER_CK + "x", "owner_hotkey": OWNER_HK + "x"}]
        LR.C._rows = _fake_rows(rows, mets)
        r = LR.owner_lock_ranking({}, 20)
        self.assertEqual(r["ranked"][0]["netuid"], 20, "必须按 amount_tao 排名")
        self.assertEqual(r["ranked"][1]["netuid"], 10)
        self.assertEqual(r["me"]["rank"], 1)

    def test_owner_side_matches_collect_logic(self):
        """三路判定都要算 owner：is_owner_hotkey / coldkey==owner / hotkey==owner_hk。"""
        rows = [
            row(4, OTHER_CK, OTHER_CK + "h", 100, 10, owner_hk=True),   # 标志位
            row(4, OWNER_4_CK, OTHER_CK + "h2", 200, 20),               # coldkey == owner
            row(4, OTHER_CK + "z", OWNER_4_HK, 300, 30),                # hotkey == owner_hk
            row(4, "5Stranger000000000000000000000000000000000000", "5StrangeHK", 50, 5),
        ]
        mets = [{"netuid": 4, "owner": OWNER_4_CK, "owner_hotkey": OWNER_4_HK}]
        LR.C._rows = _fake_rows(rows, mets)
        r = LR.owner_lock_ranking({}, 4)
        me = r["me"]
        self.assertEqual(me["own_rows"], 3, "三路判定都应计入 owner 侧")
        self.assertAlmostEqual(me["owner_tao"], 60, delta=0.01)
        self.assertAlmostEqual(me["third_tao"], 5, delta=0.01)
        self.assertAlmostEqual(me["share"], 60 / 65.0, places=4)

    def test_zero_owner_lock_not_ranked(self):
        """owner 锁仓为 0 的子网不进榜；名次不能被它挤乱。"""
        rows = [
            row(1, OWNER_CK, OWNER_HK, 0, 0),           # 只有第三方
            row(1, OTHER_CK, OTHER_CK + "h", 500, 50, owner_hk=False),
            row(2, OWNER_CK + "b", OWNER_HK + "b", 900, 90),
        ]
        mets = [{"netuid": 1, "owner": OWNER_CK, "owner_hotkey": OWNER_HK},
                {"netuid": 2, "owner": OWNER_CK + "b", "owner_hotkey": OWNER_HK + "b"}]
        LR.C._rows = _fake_rows(rows, mets)
        r = LR.owner_lock_ranking({}, 1)
        self.assertEqual(r["count"], 1, "只有 SN2 有 owner 锁仓")
        self.assertIsNone(r["me"], "SN1 owner 无锁仓，不该上榜")
        self.assertEqual(r["ranked"][0]["netuid"], 2)
        self.assertEqual(r["ranked"][0]["rank"], 1)

    def test_share_uses_total_locked(self):
        """share = owner ÷ 本子网全部锁仓；有对手时不能是 100%。"""
        rows = [
            row(55, OWNER_CK, OWNER_HK, 600, 60),
            row(55, OTHER_CK, OTHER_CK + "h", 400, 40),
        ]
        mets = [{"netuid": 55, "owner": OWNER_CK, "owner_hotkey": OWNER_HK}]
        LR.C._rows = _fake_rows(rows, mets)
        r = LR.owner_lock_ranking({}, 55)
        self.assertAlmostEqual(r["me"]["share"], 0.6, places=3)
        self.assertTrue(r["me"]["has_third"])
        self.assertEqual(r["contest"], 1)

    def test_degraded_dict_is_isomorphic(self):
        """降级字典必须与正常返回同构——否则「正常能跑、限流才崩」，最难查。"""
        def _rows(cfg, path, params=None, log=None, required=False):
            if path == "/v1/subnets/metrics":
                return [{"netuid": 4, "owner": OWNER_4_CK, "owner_hotkey": OTHER_CK}]
            if path == "/v1/subnets/pools":
                return [{"netuid": 4, "alpha_out": str(1000 * 10**9),
                         "subnet_protocol_alpha": "0", "price": "0.5",
                         "block_number": 9780000,
                         "timestamp": "2026-12-23T06:00:00.000Z"}]
            if path == "/v1/subnets/conviction":
                return [{"netuid": 4, "coldkey": OWNER_4_CK, "hotkey": OTHER_CK,
                         "amount_locked": str(1000 * 10**9), "amount_tao": str(10 * 10**9),
                         "conviction": str(1000 * 10**9), "is_owner_hotkey": True,
                         "is_owner_coldkey": False, "perpetual": True,
                         "timestamp": "2026-12-23T06:00:00.000Z", "block_number": 9780000}]
            return []

        orig_rows, orig_rank = LR.C._rows, LR.owner_lock_ratio_ranking
        LR.C._rows = _rows
        LR.owner_lock_ratio_ranking = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("429"))
        try:
            d = LR.collect({}, 4, with_ratio=False, with_rank=True)
        finally:
            LR.C._rows, LR.owner_lock_ratio_ranking = orig_rows, orig_rank

        deg = d["owner_rank"]
        # 降级路径下渲染不得崩，且不能编造名次
        txt = "\n".join(LR._fmt_rank_block(d))
        self.assertIn("未获取", txt)
        self.assertNotIn("第 ", txt)
        # 结构同构：这些字段必须存在（用下标取，不吃 .get 兜底）
        # v1.30.84：自锁率排名的字段是 scanned/failed，不再是 total/sum_tao。
        for key in ("contest", "ranked", "me", "count", "scanned", "failed", "snap_at"):
            self.assertIn(key, deg, "降级字典缺字段 %s" % key)

    def test_failure_raises_not_fake_rank(self):
        """conviction 取数失败必须抛错，由调用方降级——不能返回空榜冒充「第 1 名」。"""
        LR.C._rows = _fake_rows([], fail_path="/v1/subnets/conviction")
        with self.assertRaises(RuntimeError):
            LR.owner_lock_ranking({}, 4)

    def test_collect_degrades_rank_without_breaking_report(self):
        """排名取数失败只影响排名段，锁仓明细与比例照常（ok=True）。"""
        self._orig_collect_rows = LR.C._rows
        try:
            rows = [
                {"netuid": 4, "coldkey": OWNER_4_CK, "hotkey": OTHER_CK,
                 "amount_locked": str(183019 * 10**9), "amount_tao": str(8733 * 10**9),
                 "conviction": str(183019 * 10**9), "is_owner_hotkey": True,
                 "is_owner_coldkey": False, "perpetual": True,
                 "timestamp": "2026-12-23T06:00:00.000Z", "block_number": 9780000},
            ]

            def _rows(cfg, path, params=None, log=None, required=False):
                if path == "/v1/subnets/metrics":
                    return [{"netuid": 4, "owner": OWNER_4_CK, "owner_hotkey": OTHER_CK}]
                if path == "/v1/subnets/pools":
                    return [{"netuid": 4, "alpha_out": str(1000 * 10**9),
                             "subnet_protocol_alpha": "0", "price": "0.5",
                             "block_number": 9780000,
                             "timestamp": "2026-12-23T06:00:00.000Z"}]
                if path == "/v1/subnets/conviction":
                    # 这里直接让排名独立失败：由 patch owner_lock_ratio_ranking 实现
                    # （v1.30.84 起 collect() 改用自锁率版本，patch 旧函数名不会生效）
                    return list(rows)
                return []

            LR.C._rows = _rows
            orig_rank = LR.owner_lock_ratio_ranking
            LR.owner_lock_ratio_ranking = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("429"))
            try:
                d = LR.collect({}, 4, with_ratio=False, with_rank=True)
            finally:
                LR.owner_lock_ratio_ranking = orig_rank
            self.assertEqual(len(d["rows"]), 1)
            self.assertTrue(d["owner_rank"]["note"].startswith("排名取数失败"))
            txt = LR.format_report(d)
            self.assertIn("未获取", txt)
            self.assertIn("锁仓明细", txt)
        finally:
            LR.C._rows = self._orig_collect_rows


class TestRankRender(unittest.TestCase):
    def _d(self, me_extra=None, ranked=None):
        # v1.30.84 起渲染段按**自锁率**展示，fixture 必须带 ratio/total/locked/free；
        # 本子网 SN4 实测 183,019 / 963,786 = 18.99%
        me = {"netuid": 4, "name": "Targon", "rank": 6, "of": 120,
              "ratio": 0.1899, "total": 963786.0, "locked": 183019.0,
              "gov": 183019.0, "proto": 0.0, "free": 780767.0,
              "owner_tao": 8733.63, "owner_alpha": 183019, "own_rows": 1,
              "pct": 2.61, "share": 1.0, "total_tao": 8733.63,
              "has_third": False, "is_me": True}
        me.update(me_extra or {})
        if ranked is None:
            # rank 必须连续（1..N），与真实数据一致；本子网排第 6
            rk = [
                {"netuid": 51, "name": "lium.io", "rank": 1, "of": 120, "owner_tao": 57870.2,
                 "ratio": 0.9821, "locked": 1000.0, "total": 1018.2,
                 "pct": 17.3, "is_me": False, "has_third": True},
                {"netuid": 64, "name": "Chutes", "rank": 2, "of": 120, "owner_tao": 45880.8,
                 "ratio": 0.9134, "locked": 1000.0, "total": 1094.8,
                 "pct": 13.7, "is_me": False, "has_third": True},
                {"netuid": 8, "name": "Vanta", "rank": 3, "of": 120, "owner_tao": 38101.2,
                 "ratio": 0.7508, "locked": 1000.0, "total": 1331.9,
                 "pct": 11.4, "is_me": False, "has_third": True},
                {"netuid": 0, "name": "Root", "rank": 4, "of": 120, "owner_tao": 28425.7,
                 "ratio": 0.6002, "locked": 1000.0, "total": 1666.1,
                 "pct": 8.5, "is_me": False, "has_third": True},
                {"netuid": 9, "name": "iota", "rank": 5, "of": 120, "owner_tao": 26479.8,
                 "ratio": 0.4125, "locked": 1000.0, "total": 2424.2,
                 "pct": 7.9, "is_me": False, "has_third": True},
                me,
                {"netuid": 21, "name": "any-ai", "rank": 7, "of": 120, "owner_tao": 6000.0,
                 "ratio": 0.1801, "locked": 1000.0, "total": 5552.5,
                 "pct": 1.8, "is_me": False, "has_third": False},
            ]
        else:
            rk = ranked
        return {"netuid": 4, "owner_rank": {
            "netuid": 4, "me": me, "ranked": rk, "count": 120, "total": 120,
            "scanned": 120, "failed": 0,
            "contest": 24, "sum_tao": 334918.7, "snap_at": None}}

    def _txt(self, d):
        return "\n".join(LR._fmt_rank_block(d))

    def test_block_shows_rank_and_share(self):
        """v1.30.84 口径改为自锁率：名次 + 比例 + 分子分母都要出现。"""
        t = self._txt(self._d())
        self.assertIn("第 6 / 120 名", t)
        self.assertIn("18.99%", t)
        self.assertIn("183,019", t)
        self.assertIn("963,786", t)

    def test_top_comparison(self):
        """必须给出与榜首的差距，只给名次信息量不够。

        v1.30.84 起按**百分点**比较（本节比的是比例），不再用「为其百分之几」。
        """
        t = self._txt(self._d())
        self.assertIn("榜首", t)
        self.assertIn("SN51", t)
        self.assertIn("个百分点", t)

    def test_gap_to_neighbors(self):
        t = self._txt(self._d())
        self.assertIn("落后上一名", t)
        self.assertIn("领先下一名", t)

    def test_third_party_warning(self):
        """无第三方锁仓要提醒：自锁率再高也只说明自己押得多，不代表守得住。"""
        t = self._txt(self._d())
        self.assertIn("无第三方锁仓", t)
        self.assertIn("自己押得多", t)

    def test_no_rank_owner_case(self):
        """owner 无锁仓：说清楚为什么不排名，不能显示成第 0 名或 100%。"""
        d = {"netuid": 4, "owner_rank": {"netuid": 4, "me": None, "ranked": [],
                                         "count": 120, "total": 120, "contest": 24,
                                         "sum_tao": 0.0}}
        t = self._txt(d)
        self.assertIn("不参与排名", t)
        self.assertNotIn("第 0", t)

    def test_failure_case_says_unavailable(self):
        d = {"netuid": 4, "owner_rank": {"netuid": 4, "me": None, "ranked": [],
                                         "count": 0, "total": 0, "sum_tao": 0.0,
                                         "note": "排名取数失败：429"}}
        t = self._txt(d)
        self.assertIn("未获取", t)
        self.assertIn("429", t)

    def test_missing_key_does_not_crash(self):
        """未开排名（norank）时渲染不能崩。"""
        self.assertEqual(LR._fmt_rank_block({"netuid": 4}), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
