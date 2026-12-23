# -*- coding: utf-8 -*-
"""限流熔断回归测试（taostats_keys.cooling + gamma_intel._api_get/_api_all 配合）。

背景（2026-12-23，v1.30.83）：
/锁仓 4 实测出现「taostats HTTP 429 限流，等待 1.5s 重试（第 1/8 次）」刷屏上百行、
整段白等 3 分钟。根因是**每层各自重试**：
  _lb_scan 并发 3 路 × 每路 _api_get 8 次 × _api_all 再包 2 次
一段已经打满的限流窗口被反复等待几十遍，等到的还是 429。

修复：taostats_keys 记进程级连续失败计数，连续 8 次失败判定「窗口已满」，
进入 20s 冷却期；冷却期内 `_api_get` 直接快速失败，把决策权交回上层。
任一请求成功即清零。

这些用例锁死四件事：
  ① 计数/清零/冷却的基本语义
  ② 冷却期内 _api_get **不发请求**直接抛错（不能又去打一遍）
  ③ 成功一次即解除冷却（避免误伤正常流量）
  ④ _api_all 翻页中途失败要抛错，不能静默返回残缺数据
"""
import unittest
from unittest import mock

import taostats_keys as TK
import gamma_intel as G


class _Resp(object):
    def __init__(self, payload):
        self._p = payload

    def decode(self, *a, **k):
        import json
        return json.dumps(self._p).encode("utf-8")


def _cfg(keys=("tao-a",)):
    return {"taostats_api_keys": list(keys)}


class CoolStateTest(unittest.TestCase):
    def setUp(self):
        TK.reset_cool()
        TK.set_min_gap(0)

    def tearDown(self):
        TK.reset_cool()
        TK.set_min_gap(0)

    def test_初始不在冷却(self):
        self.assertFalse(TK.cooling())

    def test_连续失败达到阈值进入冷却(self):
        for i in range(TK.COOL_STREAK - 1):
            self.assertFalse(TK.note_fail(), "第 %d 次不该判定冷却" % (i + 1))
        self.assertTrue(TK.note_fail(), "第 %d 次应判定冷却" % TK.COOL_STREAK)
        self.assertTrue(TK.cooling())

    def test_成功一次即清零(self):
        for _ in range(TK.COOL_STREAK - 1):
            TK.note_fail()
        TK.note_ok()
        # 清零后再失败，需要重新累计满阈值才会冷却
        for _ in range(TK.COOL_STREAK - 1):
            self.assertFalse(TK.note_fail())
        self.assertTrue(TK.note_fail())

    def test_reset_cool_清空(self):
        for _ in range(TK.COOL_STREAK):
            TK.note_fail()
        self.assertTrue(TK.cooling())
        TK.reset_cool()
        self.assertFalse(TK.cooling())


class ApiGetCoolingTest(unittest.TestCase):
    def setUp(self):
        TK.reset_cool()
        TK.set_min_gap(0)

    def tearDown(self):
        TK.reset_cool()
        TK.set_min_gap(0)

    def test_冷却期内不发请求直接失败(self):
        for _ in range(TK.COOL_STREAK):
            TK.note_fail()
        self.assertTrue(TK.cooling())
        with mock.patch.object(G.P, "net_open") as m:
            with self.assertRaises(RuntimeError) as cm:
                G._api_get(_cfg(), "/v1/alpha/leaderboard", {"page": 1}, None)
            self.assertEqual(m.call_count, 0, "冷却期内不得再发起真实请求")
        self.assertIn("冷却", str(cm.exception))

    def test_成功请求会解除冷却(self):
        for _ in range(TK.COOL_STREAK - 1):
            TK.note_fail()
        self.assertFalse(TK.cooling())
        with mock.patch.object(G.P, "net_open", return_value=_Resp({"data": [{"netuid": 4}]})):
            obj = G._api_get(_cfg(), "/v1/subnets/pools", {}, None)
        self.assertEqual(obj["data"][0]["netuid"], 4)
        # 清零后需要重新累计
        for _ in range(TK.COOL_STREAK - 1):
            self.assertFalse(TK.note_fail())
        self.assertTrue(TK.note_fail())

    def test_429_会计入失败计数(self):
        import urllib.error
        err = urllib.error.HTTPError("http://x", 429, "Too Many Requests", {}, None)
        err.read = lambda: b"{}"
        # 普通路径只重试 _API_RETRIES(4) 次，一次调用累计 4 次失败；
        # 需要两次调用才会累到阈值 8，说明计数是**跨调用**累计的——
        # 这正是要的行为：一个函数放弃后，下一个函数不必再从零开始撞墙。
        with mock.patch.object(G.P, "net_open", side_effect=err):
            with mock.patch.object(G.time, "sleep"):
                with self.assertRaises(RuntimeError):
                    G._api_get(_cfg(), "/v1/alpha/leaderboard", {}, None)
                self.assertFalse(TK.cooling(), "一次调用（4 次 429）不该到阈值")
                with self.assertRaises(RuntimeError):
                    G._api_get(_cfg(), "/v1/alpha/leaderboard", {}, None)
        self.assertTrue(TK.cooling(), "累计 8 次 429 应进入冷却")


class ApiAllNoSilentTruncateTest(unittest.TestCase):
    def setUp(self):
        TK.reset_cool()
        TK.set_min_gap(0)

    def tearDown(self):
        TK.reset_cool()
        TK.set_min_gap(0)

    def test_翻页中途失败抛错而非返回残缺数据(self):
        good = {"data": [{"i": 1}] * 100,
                "pagination": {"total_items": 1000, "next_page": 2}}
        calls = {"n": 0}

        def fake_get(cfg, path, params=None, log=None, _fast=False, attempts=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return good
            raise RuntimeError("taostats /v1/x 连续 8 次请求失败：HTTP Error 429")

        with mock.patch.object(G, "_api_get", side_effect=fake_get):
            with mock.patch.object(G.time, "sleep"):
                with self.assertRaises(RuntimeError) as cm:
                    G._api_all(_cfg(), "/v1/x", {}, None)
        self.assertIn("第 2 页", str(cm.exception))

    def test_冷却期内翻页失败不再重试等待(self):
        good = {"data": [{"i": 1}] * 100,
                "pagination": {"total_items": 1000, "next_page": 2}}
        calls = {"n": 0}

        def fake_get(cfg, path, params=None, log=None, _fast=False, attempts=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return good
            for _ in range(TK.COOL_STREAK):
                TK.note_fail()
            raise RuntimeError("429")

        with mock.patch.object(G, "_api_get", side_effect=fake_get):
            with mock.patch.object(G.time, "sleep") as sl:
                with self.assertRaises(RuntimeError):
                    G._api_all(_cfg(), "/v1/x", {}, None)
                # 冷却中不得出现「等 1.5s 再重试」那一跳
                self.assertEqual(sl.call_count, 0)

    def test_高成功率下连续抖动不熔断(self):
        """批量场景（v1.30.85）：偶发连续失败但整体成功率高时，绝不能熔断。

        真实踩过：批量跑 120 个子网，成功率约 80%，但偶发连续 8 次抖动，
        旧判据立刻判定「窗口已满」→ 上层见冷却即整体停手 → **整批任务被
        一次误判干掉**，最终 0 个子网可算、报告 0 名次。
        正确判据必须同时看「近期失败占比」，否则分不清「窗口打满」和「抖动」。
        """
        TK.reset_cool()
        # 模拟：5 成 1 败的健康流量，中间夹一段 8 连败的抖动
        for _ in range(10):
            TK.note_ok()
            TK.note_fail()
        for _ in range(TK.COOL_STREAK):
            TK.note_fail()
        self.assertFalse(TK.cooling(),
                         "成功率仍高时不得熔断，否则整批批量任务会被误杀")

    def test_近期几乎全失败则熔断(self):
        """真正的窗口打满：近期几乎全是失败 → 必须熔断，别空转。"""
        TK.reset_cool()
        fired = False
        for _ in range(TK.COOL_STREAK):
            fired = TK.note_fail() or fired
        self.assertTrue(fired)
        self.assertTrue(TK.cooling())

    def test_一次成功就解除冷却(self):
        TK.reset_cool()
        for _ in range(TK.COOL_STREAK):
            TK.note_fail()
        self.assertTrue(TK.cooling())
        TK.note_ok()
        self.assertFalse(TK.cooling(), "任一成功即视为窗口恢复")


if __name__ == "__main__":
    unittest.main(verbosity=2)
