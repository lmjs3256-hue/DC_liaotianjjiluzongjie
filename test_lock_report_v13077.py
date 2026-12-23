# -*- coding: utf-8 -*-
"""lock_report（/锁仓 <SN>）单元测试 v1.30.77。

用 12-19 已核实的真实链上数据做 fixture（SN43 / SN44），mock 掉取数，
只验证「取数 → 渲染」这段逻辑，不依赖网络与 taostats 额度。
"""
import datetime
import math
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import lock_report as LR
import challenge_intel as C

TZ8 = datetime.timezone(datetime.timedelta(hours=8))

# 单测在 mock 层做，不需要真实节流；v1.30.84 把默认间隔提到 1.1s（实测额度），
# 不关掉会让纯逻辑用例凭空慢十几秒。
_ORIG_GAP = LR.TK.min_gap()

# v1.30.85：排名缓存会落盘，测试必须隔离 cache 目录。
# 否则 mock 出来的「1 个子网」快照会写进真实 cache/，之后真实查询命中它，
# 报告变成「第 1 / 1 名」——数据错得毫无痕迹（真实踩过这次）。
import shutil as _shutil
import tempfile as _tempfile

_ISO = {"dir": None, "orig": None}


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

# ---- 真实 fixture（12-19 20:1x 快照，单位为 taostats base units 字符串）----
SN43_POOL = {
    "netuid": 43, "block_number": 9756306,
    "timestamp": "2026-12-19T12:37:36.000Z",
    "price": "0.002366176",
    "alpha_out": "1511953382547926", "subnet_protocol_alpha": "418387877525",
}
# 注意：上面 alpha_out 对应 19:32 快照 → 门槛 272,076 α。
# 20:1x 快照 alpha_out 涨到 eligible 1,538,632 → 门槛 276,954 α。
# 本 fixture 用的是 19:32 的 alpha_out，断言必须跟它对上（单位 α）。
SN43_MET = {
    "netuid": 43, "owner": "5HjMs5JDrLH3Hknmfm1gDq7nFYAv6M7t9v3EWMctSRXJS9HC",
    "owner_hotkey": "5HjMs5JDrLH3Hknmfm1gDq7nFYAv6M7t9v3EWMctSRXJS9HC",
    "registration_timestamp": "2024-07-17T23:58:24.000Z",
}
SN43_LOCKS = [
    {   # owner 自锁
        "netuid": 43, "coldkey": "5HMtFEQ9Kw3j4mKyQKX17HutMSB5o1jLWbFMTGgVkzeS8CCx",
        "hotkey": "5HjMs5JDrLH3Hknmfm1gDq7nFYAv6M7t9v3EWMctSRXJS9HC",
        "amount_locked": "3451069241962", "amount_tao": "8165840665",
        "conviction": "3451069241962", "is_owner_hotkey": True,
        "is_owner_coldkey": False, "perpetual": True,
    },
    {   # 第三方 1
        "netuid": 43, "coldkey": "5F3tocQmdMwdQDxbhA7g3NyGhKav1q5uhK1Ljn6LdnquTFk5",
        "hotkey": "5CfFz9b4iAureS8szbWJz9BtDjNKKaRnvenEGqnE3rfRWc3J",
        "amount_locked": "277542396828836", "amount_tao": "656714435901",
        "conviction": "2691729814705", "is_owner_hotkey": False,
        "is_owner_coldkey": False, "perpetual": True,
    },
    {   # 第三方 2
        "netuid": 43, "coldkey": "5GGqgt9z78cceSf4jQug3mcA3eyGeNkEniuPH3ZUBpYYtCsq",
        "hotkey": "5CfFz9b4iAureS8szbWJz9BtDjNKKaRnvenEGqnE3rfRWc3J",
        "amount_locked": "230000000000000", "amount_tao": "544220710000",
        "conviction": "2309567668384", "is_owner_hotkey": False,
        "is_owner_coldkey": False, "perpetual": True,
    },
]

SN44_POOL = {
    "netuid": 44, "block_number": 9756017,
    "timestamp": "2026-12-19T10:37:36.000Z", "price": "0.023537",
    "alpha_out": "3853765000000000", "subnet_protocol_alpha": "616435000000000",
}
SN44_MET = {
    "netuid": 44, "owner": "5CaCekuxb9pKQyLoxh3jbkEXig8fxjkeS4AQ6UmZa12xfQ9H",
    "owner_hotkey": "5FsREvyUXSZWYRqVyQLDdpYmZZPnkhZyW6HjooozKP1nQkwu",
}
SN44_LOCKS = [
    {"netuid": 44, "coldkey": "5HMtFEQ9Kw3j4mKyQKX17HutMSB5o1jLWbFMTGgVkzeS8CCx",
     "hotkey": "5FsREvyUXSZWYRqVyQLDdpYmZZPnkhZyW6HjooozKP1nQkwu",
     "amount_locked": "151699449528441", "amount_tao": "3570466660553",
     "conviction": "151699449528441", "is_owner_hotkey": True,
     "is_owner_coldkey": False, "perpetual": True},
    {"netuid": 44, "coldkey": "5DPrF5LDdw1cy8hE8E7fpR6gefX9yXyd92DGtGERNQRsfEtP",
     "hotkey": "5FsREvyUXSZWYRqVyQLDdpYmZZPnkhZyW6HjooozKP1nQkwu",
     "amount_locked": "136156785680548", "amount_tao": "3204647514487",
     "conviction": "136156785680548", "is_owner_hotkey": True,
     "is_owner_coldkey": False, "perpetual": True},
    {"netuid": 44, "coldkey": "5CaCekuxb9pKQyLoxh3jbkEXig8fxjkeS4AQ6UmZa12xfQ9H",
     "hotkey": "5FsREvyUXSZWYRqVyQLDdpYmZZPnkhZyW6HjooozKP1nQkwu",
     "amount_locked": "14089441270741", "amount_tao": "331615444086",
     "conviction": "14089441270741", "is_owner_hotkey": True,
     "is_owner_coldkey": True, "perpetual": True},
]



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


class _FakeRows:
    """按路径返回 fixture，记录调用次数。"""

    def __init__(self, table, fail=None):
        self.table = table
        self.fail = fail or set()
        self.calls = []

    def __call__(self, cfg, path, params=None, log=None, required=False):
        self.calls.append(path)
        if path in self.fail:
            raise RuntimeError(f"{path} 取数失败")
        return self.table.get(path, [])


def _patch(monkeypatch_rows):
    C._rows = monkeypatch_rows


class TestInitTimeReverse(unittest.TestCase):
    """发起时间反推（核心算法）。"""

    def test_sn43_third_party_init_time(self):
        """SN43 两笔第三方锁应反推出「约 10 小时前」且时刻接近。"""
        snap = datetime.datetime(2026, 12, 19, 10, 37, 36, tzinfo=datetime.timezone.utc)
        dts = []
        for r in SN43_LOCKS[1:]:
            mass = C._alpha(r["amount_locked"])
            conv = C._alpha(r["conviction"])
            dt, hint = LR._init_time(mass, conv, snap, True)
            self.assertIsNotNone(dt)
            self.assertIn("小时", hint)
            dts.append(dt)
        # 两笔独立反推应相差不到 1 小时
        gap = abs((dts[0] - dts[1]).total_seconds()) / 3600.0
        self.assertLess(gap, 1.0, f"两笔反推时间差 {gap:.2f} 小时，过大")

    def test_decay_lock_not_reversed(self):
        """衰减锁不做反推，如实说明。"""
        dt, hint = LR._init_time(1000.0, 900.0, None, False)
        self.assertIsNone(dt)
        self.assertIn("衰减锁", hint)

    def test_zero_mass(self):
        dt, hint = LR._init_time(0.0, 0.0, None, True)
        self.assertIsNone(dt)
        self.assertIn("无法反推", hint)

    def test_full_maturity(self):
        """成熟度≈100% 不给精确日期（防止 e 无穷大）。"""
        dt, hint = LR._init_time(1000.0, 1000.0, None, True)
        self.assertIsNone(dt)
        self.assertIn("100%", hint)

    def test_formula_matches_model(self):
        """反推值代回成熟度公式应还原原 conviction。"""
        mass, conv = 277542.396828836, 2691.729814705
        snap = datetime.datetime(2026, 12, 19, tzinfo=datetime.timezone.utc)
        dt, _ = LR._init_time(mass, conv, snap, True)
        t_days = (snap - dt).total_seconds() / 86400.0
        back = mass * (1 - math.exp(-t_days / LR._TAU_DAYS))
        self.assertAlmostEqual(back, conv, delta=conv * 0.01)


class TestCollectAndRender(unittest.TestCase):
    def setUp(self):
        self._orig = C._rows

    def tearDown(self):
        C._rows = self._orig

    def test_sn43_separates_third_and_owner(self):
        _patch(_FakeRows({
            "/v1/subnets/conviction": SN43_LOCKS,
            "/v1/subnets/pools": [SN43_POOL],
            "/v1/subnets/metrics": [SN43_MET],
        }))
        d = LR.collect({}, 43, with_ratio=False, with_rank=False)
        self.assertEqual(len(d["rows"]), 3)
        self.assertEqual(len(d["third"]), 2)
        self.assertEqual(len(d["owner_rows"]), 1)
        self.assertAlmostEqual(d["third_mass"], 507542.4, delta=1)
        self.assertAlmostEqual(d["third_conv"], 5001.3, delta=2)
        self.assertAlmostEqual(d["threshold"], 272076.0, delta=20)
        # 排序：锁仓量降序
        self.assertGreaterEqual(d["rows"][0]["mass"], d["rows"][-1]["mass"])

    def test_report_contains_key_facts(self):
        _patch(_FakeRows({
            "/v1/subnets/conviction": SN43_LOCKS,
            "/v1/subnets/pools": [SN43_POOL],
            "/v1/subnets/metrics": [SN43_MET],
        }))
        d = LR.collect({}, 43, with_ratio=False, with_rank=False)
        txt = LR.format_report(d)
        self.assertIn("SN43", txt)
        self.assertIn("Graphite", txt, "名称应从 subnets.json 取到")
        self.assertIn("第三方锁仓 2 行", txt)
        self.assertIn("owner 侧自锁 1 行", txt)
        self.assertIn("发起时间", txt)
        self.assertIn("锁仓量够、治理权重不够", txt)
        # 不能把 owner 自锁算进第三方
        self.assertNotIn("3451", txt.split("owner 侧自锁")[0].split("第三方锁仓")[1])

    def test_sn44_all_owner_side(self):
        """SN44 三行全是 owner 侧 → 第三方 0 行，必须明确说「无挑战方」。"""
        _patch(_FakeRows({
            "/v1/subnets/conviction": SN44_LOCKS,
            "/v1/subnets/pools": [SN44_POOL],
            "/v1/subnets/metrics": [SN44_MET],
        }))
        d = LR.collect({}, 44, with_ratio=False, with_rank=False)
        self.assertEqual(len(d["third"]), 0)
        self.assertEqual(len(d["owner_rows"]), 3)
        txt = LR.format_report(d)
        self.assertIn("第三方锁仓：无", txt)
        self.assertIn("不存在治理权挑战方", txt)

    def test_no_lock_rows(self):
        """该子网 conviction 表无行 → 明确说无锁仓，不报错。"""
        _patch(_FakeRows({
            "/v1/subnets/conviction": [],
            "/v1/subnets/pools": [SN44_POOL],
            "/v1/subnets/metrics": [SN44_MET],
        }))
        d = LR.collect({}, 44, with_ratio=False, with_rank=False)
        txt = LR.format_report(d)
        self.assertIn("没有任何锁仓行", txt)

    def test_pool_missing_raises(self):
        """pools 里没有该子网 → 抛错，不当成无锁仓。"""
        _patch(_FakeRows({
            "/v1/subnets/conviction": SN43_LOCKS,
            "/v1/subnets/pools": [SN44_POOL],
            "/v1/subnets/metrics": [],
        }))
        with self.assertRaises(RuntimeError) as ctx:
            LR.collect({}, 43, with_ratio=False, with_rank=False)
        self.assertIn("SN43", str(ctx.exception))

    def test_required_endpoint_fail_raises(self):
        """conviction 429 → 抛错，绝不渲染成「0 行锁仓」。"""
        _patch(_FakeRows({"/v1/subnets/pools": [SN43_POOL]},
                         fail={"/v1/subnets/conviction"}))
        with self.assertRaises(RuntimeError):
            LR.collect({}, 43, with_ratio=False, with_rank=False)


class TestRunLockReport(unittest.TestCase):
    def setUp(self):
        self._orig = C._rows
        self._orig_push = getattr(LR.P, "push_telegram", None)
        self.pushed = []
        LR.P.push_telegram = lambda cfg, title, digest: self.pushed.append((title, digest))

    def tearDown(self):
        C._rows = self._orig
        if self._orig_push is not None:
            LR.P.push_telegram = self._orig_push

    def test_success_pushes_once(self):
        _patch(_FakeRows({
            "/v1/subnets/conviction": SN43_LOCKS,
            "/v1/subnets/pools": [SN43_POOL],
            "/v1/subnets/metrics": [SN43_MET],
        }))
        res = LR.run_lock_report({}, 43, push=True)
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.pushed), 1)
        self.assertIn("SN43", self.pushed[0][0])
        self.assertIn("SN43", self.pushed[0][1])

    def test_nopush_does_not_push(self):
        _patch(_FakeRows({
            "/v1/subnets/conviction": SN43_LOCKS,
            "/v1/subnets/pools": [SN43_POOL],
            "/v1/subnets/metrics": [SN43_MET],
        }))
        res = LR.run_lock_report({}, 43, push=False)
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.pushed), 0)

    def test_failure_message_not_zero_locks(self):
        """失败文案必须写明「失败 ≠ 没有锁仓」。"""
        _patch(_FakeRows({}, fail={"/v1/subnets/conviction"}))
        res = LR.run_lock_report({}, 43, push=True)
        self.assertFalse(res["ok"])
        self.assertIn("查询失败 ≠ 没有锁仓", res["digest"])
        self.assertEqual(len(self.pushed), 0)

    def test_no_percent_format_crash(self):
        """文案含大量 % 与中文，必须无 %-格式化转义异常。"""
        _patch(_FakeRows({
            "/v1/subnets/conviction": SN43_LOCKS,
            "/v1/subnets/pools": [SN43_POOL],
            "/v1/subnets/metrics": [SN43_MET],
        }))
        res = LR.run_lock_report({}, 43, push=False)
        self.assertTrue(res["ok"])
        self.assertIn("%", res["digest"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
