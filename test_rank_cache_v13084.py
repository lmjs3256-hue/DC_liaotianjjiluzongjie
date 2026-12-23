# -*- coding: utf-8 -*-
"""自锁率排名缓存（v1.30.84）单元测试。

背景：排名要给 120 个子网各发 1 次请求（实测已确认 120 个 owner 冷钱包
两两不同、无任何合并空间），该端点约 1.2s/次且连续 5 次即 429，
实测量级 2~3 分钟。所以必须缓存，但缓存有三个坑，这里逐条锁死：

  1) **残缺快照不能落盘**：一次限流留下 20 个子的榜，若写进缓存，
     后面 6 小时都在读一个"缺人"的榜——名次会虚高，且没人看得出来。
  2) **过期必须失效**：不能拿一天前的排名当现在。
  3) **命中时要如实标注**：用了几小时前的快照是合理的，但读的人有权知道。

另外：`me` 是按"本次查询的子网"挑出来的，缓存存的是完整榜单，
命中后必须按入参 sn 重新定位，否则查 SN4 会返回别人。
"""
import datetime
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import lock_report as LR


def _rows(n, failed=0, **kw):
    """构造一份「完整榜单」——行数必须 >= _RANK_CACHE_MIN_ROWS，
    否则会被完整性闸拦下（那是 c1 的测试对象，不是这些用例的）。"""
    items = [_row(i, 0.5 - i * 0.001) for i in range(1, n + 1)]
    return {"ranked": items, "failed": failed, "count": n - failed,
            "contest": 0, "me": None}


def _row(sn, ratio, locked=1000.0, total=2000.0):
    return {"netuid": sn, "name": "SN%d" % sn, "rank": sn, "of": 3,
            "ratio": ratio, "locked": locked, "total": total,
            "free": total - locked, "gov": locked, "proto": locked,
            "owner_tao": locked / 20.0, "owner_alpha": locked, "own_rows": 1,
            "pct": 1.0, "share": 1.0, "total_tao": 100.0,
            "has_third": False, "is_me": False}


class RankCacheTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rankcache_")
        self.cfg = {"cache_dir": self.tmp}
        self._orig_pos = LR._rank_pos_path
        LR._rank_pos_path = lambda cfg: os.path.join(self.tmp, "pos.json")

    def tearDown(self):
        if getattr(self, "_orig_pos", None) is not None:
            LR._rank_pos_path = self._orig_pos
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _save(self, data):
        LR._rank_cache_save(self.cfg, data)

    def _path(self):
        return LR._rank_cache_path(self.cfg)

    # ---------- 基本存取 ----------

    def test_落盘后可读回(self):
        data = _rows(40)
        self._save(data)
        got = LR._rank_cache_load(self.cfg, 1)
        self.assertIsNotNone(got)
        self.assertEqual(len(got["ranked"]), 40)

    def test_无缓存文件返回None(self):
        self.assertIsNone(LR._rank_cache_load(self.cfg, 1))

    def test_me按查询子网重新定位(self):
        """缓存存完整榜单；查 SN2 必须返回 SN2 自己那一行，不能返回保存时那个 me。"""
        data = _rows(40)
        data["me"] = _row(1, 0.5)
        self._save(data)
        got = LR._rank_cache_load(self.cfg, 2)
        self.assertEqual(got["me"]["netuid"], 2)
        self.assertEqual(got["netuid"], 2)

    def test_查询子网不在榜时me为None(self):
        data = _rows(40)
        self._save(data)
        got = LR._rank_cache_load(self.cfg, 99)
        self.assertIsNone(got["me"])

    # ---------- 残缺快照不得落盘 ----------

    def test_残缺快照不写盘(self):
        """失败数超过 10%（且 >2）时不能落盘——否则后面 6 小时都在读缺人的榜。"""
        self._save(_rows(40, failed=10))
        self.assertFalse(os.path.exists(self._path()), "残缺快照绝不能落盘")

    def test_零星失败仍可落盘(self):
        """偶发 1~2 个失败属正常抖动，应当缓存（否则成功率太低，缓存形同虚设）。"""
        self._save(_rows(40, failed=1))
        self.assertTrue(os.path.exists(self._path()))

    def test_空榜单不写盘(self):
        self._save({"ranked": [], "failed": 120, "count": 0})
        self.assertFalse(os.path.exists(self._path()))

    def test_单子网快照不得作为全网榜单(self):
        """最危险的污染：只有 1 行的榜会被当成「全网 1 个子网、本子网第 1 名」。

        v1.30.85 真实踩过——单测 mock 出的 1 行结果写进了真实缓存目录，
        之后真实查询命中它，报告显示「第 1 / 1 名」，看上去完全正常。
        所以完整性闸必须挡住，且落盘与读取两道都要挡。
        """
        self._save({"ranked": [_row(53, 0.847)], "failed": 0, "count": 1})
        self.assertFalse(os.path.exists(self._path()), "单行榜不得落盘")

        # 即使文件已存在（旧版本写的 / 人工拷入），读取也要拒绝
        payload = {"ts": datetime.datetime.now(LR._TZ8).isoformat(),
                   "data": {"ranked": [_row(53, 0.847)], "failed": 0, "count": 1}}
        with open(self._path(), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        self.assertIsNone(LR._rank_cache_load(self.cfg, 53), "单行榜不得被采用")

    def test_行数达到下限即可用(self):
        """完整性闸不能过严：恰好到下限的完整榜要能用，否则缓存形同虚设。"""
        n = LR._RANK_CACHE_MIN_ROWS
        self._save(_rows(n))
        self.assertTrue(os.path.exists(self._path()))
        self.assertIsNotNone(LR._rank_cache_load(self.cfg, 1))

    def test_下限差一行即拒绝(self):
        n = LR._RANK_CACHE_MIN_ROWS - 1
        self._save(_rows(n))
        self.assertFalse(os.path.exists(self._path()))

    def test_已落盘的残缺快照不被采用(self):
        """即使文件已存在（比如人工拷入/旧版本写入），加载时也要二次校验。"""
        payload = {"ts": datetime.datetime.now(LR._TZ8).isoformat(),
                   "data": _rows(40, failed=10)}
        with open(self._path(), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        self.assertIsNone(LR._rank_cache_load(self.cfg, 1))

    # ---------- 过期 ----------

    def test_超过有效期返回None(self):
        old = datetime.datetime.now(LR._TZ8) - datetime.timedelta(
            hours=LR._RANK_CACHE_HOURS + 0.5)
        payload = {"ts": old.isoformat(), "data": _rows(40)}
        with open(self._path(), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        self.assertIsNone(LR._rank_cache_load(self.cfg, 1))

    def test_有效期内带回缓存年龄(self):
        ts = datetime.datetime.now(LR._TZ8) - datetime.timedelta(hours=2)
        payload = {"ts": ts.isoformat(), "data": _rows(40)}
        with open(self._path(), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        got = LR._rank_cache_load(self.cfg, 1)
        self.assertIsNotNone(got)
        self.assertAlmostEqual(got["cached_hours"], 2.0, delta=0.1,
                               msg="必须带回缓存年龄，报告要如实标注")

    def test_损坏文件不抛异常(self):
        with open(self._path(), "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertIsNone(LR._rank_cache_load(self.cfg, 1))

    # ---------- 命中缓存必须跳过全部取数 ----------

    def test_命中缓存不再发请求(self):
        """核心价值：命中时一次网络请求都不能发（省 120 次 + 2~3 分钟）。"""
        self._save(_rows(40))

        calls = {"n": 0}

        def boom(*a, **k):
            calls["n"] += 1
            raise AssertionError("命中缓存时不应发起任何取数请求")

        with mock.patch.object(LR.C, "_rows", side_effect=boom), \
                mock.patch.object(LR.G, "_api_get", side_effect=boom), \
                mock.patch.object(LR.P, "_CFG", {}, create=True):
            out = LR.owner_lock_ratio_ranking(self.cfg, 1, lambda s: None)
        self.assertEqual(calls["n"], 0)
        self.assertEqual(out["me"]["netuid"], 1)

    # ---------- 渲染要标注缓存 ----------

    def test_渲染标注缓存年龄(self):
        d = {"owner_rank": {
            "me": _row(1, 0.5), "ranked": [_row(1, 0.5), _row(2, 0.3)],
            "count": 2, "failed": 0, "contest": 0, "cached_hours": 3.4}}
        t = "\n".join(LR._fmt_rank_block(d))
        self.assertIn("3.4 小时前", t, "用了缓存必须标注，不能装作实时")

    def test_无缓存时不出现缓存提示(self):
        """实时取数时不能出现缓存提示，否则狼来了，久了就没人看。"""
        d = {"owner_rank": {
            "me": _row(1, 0.5), "ranked": [_row(1, 0.5), _row(2, 0.3)],
            "count": 2, "failed": 0, "contest": 0, "cached_hours": None}}
        t = "\n".join(LR._fmt_rank_block(d))
        self.assertNotIn("小时前的快照", t)


class RankPositionCacheTest(unittest.TestCase):
    """增量持仓缓存（v1.30.85）。

    **为什么需要它**：单 key 下 64 个子网要 2~5 分钟，实测失败率 30%~70%
    随窗口波动——每次从零跑几乎不可能一次凑齐（实测最好也只到 18/64）。
    但已算出的子网是有效的，存下来下次只补缺口，几次运行后就能凑齐。
    要锁死的是：①只增不减、②过期失效、③失败不写、④不重复请求已有子网。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rankpos_")
        self.cfg = {"cache_dir": self.tmp}
        self._orig = LR._rank_pos_path
        LR._rank_pos_path = lambda cfg: os.path.join(self.tmp, "pos.json")

    def tearDown(self):
        LR._rank_pos_path = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_存取往返(self):
        LR._rank_pos_save(self.cfg, {4: (963786.0, 0.0, 1), 8: (1037725.0, 5.0, 2)})
        got = LR._rank_pos_load(self.cfg)
        self.assertEqual(set(got), {4, 8})
        self.assertAlmostEqual(got[4][0], 963786.0, places=1)
        self.assertEqual(got[8][2], 2)

    def test_只增不减_分次运行能累积(self):
        """核心价值：第一次算出一半，第二次只补另一半，最终凑齐。"""
        LR._rank_pos_save(self.cfg, {1: (100.0, 0.0, 1)})
        LR._rank_pos_save(self.cfg, {2: (200.0, 0.0, 1)})
        got = LR._rank_pos_load(self.cfg)
        self.assertEqual(set(got), {1, 2}, "后一次写入不能覆盖掉前一次的成果")

    def test_同子网再次写入以新的为准(self):
        LR._rank_pos_save(self.cfg, {1: (100.0, 0.0, 1)})
        LR._rank_pos_save(self.cfg, {1: (999.0, 0.0, 1)})
        got = LR._rank_pos_load(self.cfg)
        self.assertAlmostEqual(got[1][0], 999.0, places=1)

    def test_空写入不动原文件(self):
        LR._rank_pos_save(self.cfg, {1: (100.0, 0.0, 1)})
        LR._rank_pos_save(self.cfg, {})
        self.assertEqual(set(LR._rank_pos_load(self.cfg)), {1})

    def test_过期失效(self):
        LR._rank_pos_save(self.cfg, {1: (100.0, 0.0, 1)})
        p = LR._rank_pos_path(self.cfg)
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
        old = datetime.datetime.now(LR._TZ8) - datetime.timedelta(
            hours=LR._RANK_POS_HOURS + 1)
        obj["rows"]["1"]["ts"] = old.isoformat()
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        self.assertEqual(LR._rank_pos_load(self.cfg), {}, "过期持仓必须失效")

    def test_文件损坏返回空dict(self):
        with open(LR._rank_pos_path(self.cfg), "w", encoding="utf-8") as f:
            f.write("{broken")
        self.assertEqual(LR._rank_pos_load(self.cfg), {})

    def test_已有子网不再重复请求(self):
        """增量缓存的意义：已缓存的子网绝不重复请求。"""
        import unittest.mock as mock
        # 预置两个子网的持仓
        LR._rank_pos_save(self.cfg, {1: (1000.0, 0.0, 1), 2: (2000.0, 0.0, 1)})

        locks = [
            {"netuid": 1, "coldkey": "ck1", "hotkey": "hk1",
             "amount_locked": str(int(100 * 1e9)), "amount_tao": str(int(10 * 1e9)),
             "conviction": str(int(100 * 1e9)), "is_owner_hotkey": True,
             "is_owner_coldkey": True, "perpetual": True,
             "timestamp": "2026-12-23T10:00:00.000Z"},
            {"netuid": 2, "coldkey": "ck2", "hotkey": "hk2",
             "amount_locked": str(int(200 * 1e9)), "amount_tao": str(int(20 * 1e9)),
             "conviction": str(int(200 * 1e9)), "is_owner_hotkey": True,
             "is_owner_coldkey": True, "perpetual": True,
             "timestamp": "2026-12-23T10:00:00.000Z"},
        ]
        mets = [{"netuid": 1, "owner": "ck1", "owner_hotkey": "hk1"},
                {"netuid": 2, "owner": "ck2", "owner_hotkey": "hk2"}]
        calls = []

        def fake_rows(cfg, path, params=None, log=None, required=False):
            return locks if path == "/v1/subnets/conviction" else mets

        def fake_get(cfg, path, params=None, log=None, _fast=False, attempts=None):
            calls.append(params["netuid"])
            return {"data": [], "pagination": {"total_items": 0}}

        with mock.patch.object(LR.C, "_rows", side_effect=fake_rows), \
                mock.patch.object(LR.G, "_api_get", side_effect=fake_get), \
                mock.patch.object(LR.P, "_CFG", {}, create=True):
            out = LR.owner_lock_ratio_ranking(self.cfg, 1, lambda s: None)
        self.assertEqual(calls, [], "全部命中增量缓存时不应发起任何请求")
        self.assertEqual(out["count"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
