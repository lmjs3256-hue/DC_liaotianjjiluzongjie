# -*- coding: utf-8 -*-
"""项目方自锁率排名（v1.30.84）单元测试。

**口径是本功能唯一重要的事**，用户明确纠正过：
  v1.30.82 按「锁仓 TAO 绝对量」排，答的是「谁押得多」；
  v1.30.84 要按「自锁率 = 锁仓 ÷ owner 自己全部 alpha」排，答的是
  「谁把自己的仓位押得干净」——**体量小的子网也必须能排到前面**。

因此这里锁死五件事：
  1) 排序主键是 ratio，不是 TAO：TAO 大的子网如果率低，必须排在后面；
  2) 分母是 owner **自己**的持仓，不是子网全部锁仓 / alpha_out（那是错的口径）；
  3) 同一 coldkey 名下多个 hotkey 要**合并**，否则持仓被低估、自锁率虚高；
  4) 取数失败的子网**不进榜**，绝不按 0% 计入（否则排名整体被拉偏）；
  5) 降级字典与正常返回同构，渲染侧不 KeyError。
"""
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import lock_report as LR


def lock_row(sn, ck, hk, alpha, tao, owner_hk=False, owner_ck=False, conv=None):
    return {
        "netuid": sn, "coldkey": ck, "hotkey": hk,
        "amount_locked": str(int(round(alpha * 1e9))),
        "amount_tao": str(int(round(tao * 1e9))),
        "conviction": str(int(round((conv if conv is not None else alpha) * 1e9))),
        "is_owner_hotkey": owner_hk, "is_owner_coldkey": owner_ck,
        "perpetual": True,
        "timestamp": "2026-12-23T10:00:00.000Z",
        "block_number": 9780000,
    }


def met(sn, owner, owner_hk=""):
    return {"netuid": sn, "owner": owner, "owner_hotkey": owner_hk}


def lb(bal_alpha, locked_alpha=0.0, coldkey="CK", sn=1, hotkey="HK"):
    return {"netuid": sn, "coldkey": coldkey, "hotkey": hotkey,
            "balance": str(int(round(bal_alpha * 1e9))),
            "locked_alpha": str(int(round(locked_alpha * 1e9)))}


class RatioRankingTest(unittest.TestCase):
    """排序主键必须是自锁率。"""

    def setUp(self):
        # 缓存隔离：cfg 里给临时 cache_dir，否则会读写真实 cache/ 目录，
        # 造成「上一个用例的快照被下一个用例命中」的假失败（v1.30.84 踩过）。
        import tempfile
        self._tmp = tempfile.mkdtemp(prefix="rankiso_")
        self._cfg = {"cache_dir": self._tmp}

        # 增量持仓缓存也要隔离：它同样会落盘
        self._orig_pos = LR._rank_pos_path
        LR._rank_pos_path = lambda cfg: os.path.join(self._tmp, "pos.json")

    def tearDown(self):
        import shutil
        LR._rank_pos_path = self._orig_pos
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _run(self, locks, mets, holdings):
        """holdings: {netuid: [(bal, locked, rows), ...]} —— 每个子网的返回行。"""
        def fake_rows(cfg, path, params=None, log=None, required=False):
            if path == "/v1/subnets/conviction":
                return locks
            if path == "/v1/subnets/metrics":
                return mets
            return []

        def fake_get(cfg, path, params=None, log=None, _fast=False, attempts=None):
            nu = params["netuid"]
            rows = [lb(b, l, coldkey=params["coldkey"], sn=nu, hotkey="HK%d" % i)
                    for i, (b, l, _r) in enumerate(holdings.get(nu, []))]
            return {"data": rows, "pagination": {"total_items": len(rows)}}

        with mock.patch.object(LR.C, "_rows", side_effect=fake_rows), \
                mock.patch.object(LR.G, "_api_get", side_effect=fake_get), \
                mock.patch.object(LR.P, "_CFG", {}, create=True):
            return LR.owner_lock_ratio_ranking(self._cfg, 1, lambda s: None)

    def test_按比例排序而不是按TAO(self):
        """SN1 锁 100 α/持 1000 = 10%；SN2 锁 5000 α/持 100000 = 5%。
        按 TAO 绝对量 SN2 更大，但按自锁率 SN1 必须排第一。"""
        locks = [
            lock_row(1, "ck1", "hk1", 100, 10, owner_hk=True),
            lock_row(2, "ck2", "hk2", 5000, 500, owner_hk=True),
        ]
        mets = [met(1, "ck1", "hk1"), met(2, "ck2", "hk2")]
        holdings = {1: [(1000.0, 0.0, 1)], 2: [(100000.0, 0.0, 1)]}
        out = self._run(locks, mets, holdings)
        self.assertEqual(out["ranked"][0]["netuid"], 1, "自锁率高的必须居首")
        self.assertAlmostEqual(out["ranked"][0]["ratio"], 0.10, places=6)
        self.assertEqual(out["ranked"][1]["netuid"], 2)
        self.assertAlmostEqual(out["ranked"][1]["ratio"], 0.05, places=6)

    def test_分母是owner自有持仓而非子网全部(self):
        """owner 锁 900 α，自有持仓 1000 α → 90%。
        若错用 alpha_out（比如 100000）当分母会算出 0.9%，必须能识别出来。"""
        locks = [lock_row(1, "ck1", "hk1", 900, 90, owner_hk=True)]
        mets = [met(1, "ck1", "hk1")]
        holdings = {1: [(1000.0, 0.0, 1)]}
        out = self._run(locks, mets, holdings)
        self.assertAlmostEqual(out["me"]["ratio"], 0.9, places=6)

    def test_同一coldkey多hotkey要合并(self):
        """owner 在 SN1 名下两个 hotkey：400 + 600 = 1000 α 持仓。
        锁 500 α。正确自锁率 50%；若不合并只取第一行 → 125%（被 min 到 100%）。"""
        locks = [lock_row(1, "ck1", "hk1", 500, 50, owner_hk=True)]
        mets = [met(1, "ck1", "hk1")]
        holdings = {1: [(400.0, 0.0, 1), (600.0, 0.0, 1)]}
        out = self._run(locks, mets, holdings)
        self.assertAlmostEqual(out["me"]["total"], 1000.0, places=3)
        self.assertAlmostEqual(out["me"]["ratio"], 0.5, places=6)

    def test_协议锁与治理锁去重(self):
        """gov=100、proto=150 → 锁仓 150（不是 250）。持仓 1000 → 15%。"""
        locks = [lock_row(1, "ck1", "hk1", 100, 10, owner_hk=True)]
        mets = [met(1, "ck1", "hk1")]
        holdings = {1: [(1000.0, 150.0, 1)]}
        out = self._run(locks, mets, holdings)
        self.assertAlmostEqual(out["me"]["locked"], 150.0, places=3)
        self.assertAlmostEqual(out["me"]["ratio"], 0.15, places=6)

    def test_取数失败的子网不进榜(self):
        """SN2 持仓取数失败（返回空行）→ 不进榜；不能按 0% 或 100% 计入。"""
        locks = [
            lock_row(1, "ck1", "hk1", 100, 10, owner_hk=True),
            lock_row(2, "ck2", "hk2", 200, 20, owner_hk=True),
        ]
        mets = [met(1, "ck1", "hk1"), met(2, "ck2", "hk2")]
        holdings = {1: [(1000.0, 0.0, 1)], 2: []}
        out = self._run(locks, mets, holdings)
        self.assertEqual(out["count"], 1)
        self.assertEqual([x["netuid"] for x in out["ranked"]], [1])
        self.assertEqual(out["failed"], 1, "失败数要如实计入，供报告提示")

    def test_他人锁在owner_hotkey上不算自锁(self):
        """v1.30.85 实测发现的致命口径错误（SN3 真实案例）。

        SN3 的 conviction 里有 10 个**不同 coldkey** 都把币锁在同一个 hotkey
        `5E6yHkmZ` 上——那是 owner 的验证者 hotkey，合计 219,706 α。
        若按 `is_owner_hotkey` 判定，这 10 个人的钱会被全算成「owner 自锁」，
        而分母只取 metrics.owner 那一个 coldkey（3,414 α），
        结果算出 219706/3414 → 被 min 到 **100% 自锁**，纯属虚高，
        而且会让 SN3 挤进榜首，把整张榜带偏。

        自锁率答的是「项目方**自己出钱**锁了多少」，所以分子分母必须是同一个
        coldkey。对「锁仓明细」用 hotkey 判定是对的（那些行确实锁在 owner 的
        hotkey 上），但那个口径不能拿来算自锁率。
        """
        HK_OWNER = "hk_owner"           # owner 的验证者 hotkey
        locks = [
            # owner 自己的锁仓（同一 coldkey）
            lock_row(1, "ck_owner", HK_OWNER, 100, 10, owner_hk=True, owner_ck=True),
            # 另外 9 个第三方 coldkey 也锁在这个 hotkey 上——都是别人的钱
            lock_row(1, "ck_a", HK_OWNER, 90, 9, owner_hk=True),
            lock_row(1, "ck_b", HK_OWNER, 80, 8, owner_hk=True),
            lock_row(1, "ck_c", HK_OWNER, 70, 7, owner_hk=True),
        ]
        mets = [met(1, "ck_owner", HK_OWNER)]
        # owner 自己持仓 1000 α
        holdings = {1: [(1000.0, 0.0, 1)]}
        out = self._run(locks, mets, holdings)
        me = out["me"]
        self.assertIsNotNone(me, "owner 自己有锁仓，应当进榜")
        self.assertAlmostEqual(me["locked"], 100.0, places=3,
                               msg="分子只能是 owner 自己 coldkey 的锁仓，"
                                   "不能把锁在同一 hotkey 上的他人资金算进来")
        self.assertAlmostEqual(me["ratio"], 0.10, places=6,
                               msg="100/1000 = 10%；旧口径会算出 340/1000=34% 甚至更高")

    def test_owner无锁仓但有他人在其hotkey锁仓_不参与排名(self):
        """SN3 的真实情形：owner coldkey 一行锁仓都没有，219,706 α 全是别人的。"""
        locks = [
            lock_row(1, "ck_a", "hk_owner", 219706, 21970, owner_hk=True),
            lock_row(1, "ck_b", "hk_owner", 500, 50, owner_hk=True),
        ]
        mets = [met(1, "ck_owner", "hk_owner")]
        holdings = {1: [(3414.0, 0.0, 1)]}
        out = self._run(locks, mets, holdings)
        self.assertIsNone(out["me"], "owner 自己没锁仓，就不该有自锁率")
        self.assertEqual(out["count"], 0, "不该进榜，否则 100% 自锁会把榜带偏")
        # 必须给出具体原因，不能只说「不参与排名」——
        # 「没押注」是业务事实，「取不到数」是取数问题，读者要能分清。
        self.assertIn("conviction", out.get("me_missing_reason") or "")

    def test_有锁仓但持仓取不到_原因要说清是取数问题(self):
        """owner 自己有锁仓，但持仓查不到（限流/未索引）——不能只说「不参与排名」。

        注意与上一条的区别：上一条 owner 压根没锁仓（业务事实），
        这一条 owner 确实锁了，只是分母取不到（取数问题）。两者结论不同，
        报告里必须能分清，否则会把「取数失败」读成「没押注」。
        """
        # owner 自己的 coldkey 真的锁了仓
        locks = [lock_row(1, "ck_owner", "hk_owner", 183019, 18301,
                          owner_hk=True, owner_ck=True)]
        mets = [met(1, "ck_owner", "hk_owner")]
        holdings = {1: []}          # 持仓查不到
        out = self._run(locks, mets, holdings)
        self.assertIsNone(out["me"])
        reason = out.get("me_missing_reason") or ""
        self.assertIn("183019", reason.replace(",", ""),
                      "要写出锁仓量，让读者知道确实有锁仓")
        self.assertTrue("取数失败" in reason or "无可查记录" in reason,
                        "必须说明是取数受限/未索引，不能让人以为没押注")


        """批量场景必须 attempts=1：单个子网失败立刻跳过，不原地重试。

        实测教训：120 个子网若每个都重试 4 次，重试本身会吃掉后面的额度，
        把「偶发失败」放大成「整段 429 雪崩」——40 个子网里 8 个失败，
        重试等待占了大半时间。批量取数应失败即跳，把额度留给后面的子网。
        """
        seen = []

        def fake_rows(cfg, path, params=None, log=None, required=False):
            if path == "/v1/subnets/conviction":
                return [lock_row(1, "ck1", "hk1", 100, 10, owner_hk=True)]
            if path == "/v1/subnets/metrics":
                return [met(1, "ck1", "hk1")]
            return []

        def fake_get(cfg, path, params=None, log=None, _fast=False, attempts=None):
            seen.append(attempts)
            return {"data": [lb(1000.0, 0.0, coldkey=params["coldkey"], sn=1,
                                hotkey="HK")],
                    "pagination": {"total_items": 1}}

        with mock.patch.object(LR.C, "_rows", side_effect=fake_rows), \
                mock.patch.object(LR.G, "_api_get", side_effect=fake_get), \
                mock.patch.object(LR.P, "_CFG", {}, create=True):
            LR.owner_lock_ratio_ranking(self._cfg, 1, lambda s: None)
        self.assertTrue(seen, "应当发起过取数")
        self.assertEqual(set(seen), {1},
                         "批量取数必须 attempts=1，否则重试会拖垮后续子网")

    def test_无owner锁仓的子网不参与(self):
        locks = [lock_row(1, "ck1", "hk1", 0, 0, owner_hk=True),
                 lock_row(2, "ck2", "hk2", 100, 10, owner_hk=True)]
        mets = [met(1, "ck1", "hk1"), met(2, "ck2", "hk2")]
        holdings = {2: [(1000.0, 0.0, 1)]}
        out = self._run(locks, mets, holdings)
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["ranked"][0]["netuid"], 2)

    def test_名次连续且of正确(self):
        locks = [lock_row(i, "ck%d" % i, "hk%d" % i, 100 * i, 10 * i, owner_hk=True)
                 for i in (1, 2, 3)]
        mets = [met(i, "ck%d" % i, "hk%d" % i) for i in (1, 2, 3)]
        holdings = {1: [(1000.0, 0, 1)], 2: [(1000.0, 0, 1)], 3: [(1000.0, 0, 1)]}
        out = self._run(locks, mets, holdings)
        self.assertEqual([x["rank"] for x in out["ranked"]], [1, 2, 3])
        self.assertTrue(all(x["of"] == 3 for x in out["ranked"]))

    def test_同率时锁仓量大的在前(self):
        """比例相同时用 TAO 做次级排序：体量大者更能守住门槛。"""
        locks = [lock_row(1, "ck1", "hk1", 100, 10, owner_hk=True),
                 lock_row(2, "ck2", "hk2", 100, 500, owner_hk=True)]
        mets = [met(1, "ck1", "hk1"), met(2, "ck2", "hk2")]
        holdings = {1: [(1000.0, 0, 1)], 2: [(1000.0, 0, 1)]}
        out = self._run(locks, mets, holdings)
        self.assertEqual(out["ranked"][0]["netuid"], 2, "同为 10%，TAO 大的在前")


class RenderTest(unittest.TestCase):
    def _d(self, **kw):
        me = {"netuid": 4, "name": "Targon", "rank": 6, "of": 120,
              "ratio": 0.1899, "total": 963786.0, "locked": 183019.0,
              "gov": 183019.0, "proto": 0.0, "free": 780767.0,
              "owner_tao": 8735.31, "own_rows": 1,
              "has_third": False, "is_me": True, "owner_coldkey": "ck"}
        me.update(kw.pop("me_extra", {}))
        ranked = kw.pop("ranked", None) or [
            {"netuid": 51, "name": "lium.io", "rank": 1, "of": 120, "ratio": 0.98,
             "locked": 1000.0, "total": 1020.0, "owner_tao": 57387.0, "is_me": False},
            me,
        ]
        r = {"netuid": 4, "me": me, "ranked": ranked, "count": 120,
             "scanned": 120, "failed": 0, "contest": 25, "snap_at": None}
        r.update(kw)
        return {"netuid": 4, "owner_rank": r}

    def _txt(self, d):
        return "\n".join(LR._fmt_rank_block(d))

    def test_标题说明是自锁率(self):
        t = self._txt(self._d())
        self.assertIn("自锁率", t)

    def test_展示比例与分子分母(self):
        t = self._txt(self._d())
        self.assertIn("18.99%", t)
        self.assertIn("183,019", t)
        self.assertIn("963,786", t)

    def test_未锁部分要给出来(self):
        """只给锁仓比例不够，还要说「还有多少没押」——这才是决策信息。"""
        t = self._txt(self._d())
        self.assertIn("780,767", t)
        self.assertIn("81.01%", t)

    def test_与榜首按百分点比较(self):
        t = self._txt(self._d())
        self.assertIn("百分点", t)
        self.assertIn("SN51", t)

    def test_失败子网要提示(self):
        t = self._txt(self._d(failed=8))
        self.assertIn("8 个子网取数失败", t)

    def test_无第三方锁仓告警(self):
        t = self._txt(self._d())
        self.assertIn("无第三方锁仓", t)

    def test_降级不崩且说明未获取(self):
        d = {"netuid": 4, "owner_rank": {"netuid": 4, "me": None, "ranked": [],
                                         "count": 0, "scanned": 0, "failed": 0,
                                         "contest": 0, "snap_at": None,
                                         "note": "排名取数失败：限流"}}
        t = self._txt(d)
        self.assertIn("未获取", t)
        self.assertNotIn("第 ", t.replace("第 0", ""))   # 不得编造名次

    def test_不参与排名时不写第0名(self):
        d = {"netuid": 4, "owner_rank": {"netuid": 4, "me": None, "ranked": [],
                                         "count": 50, "scanned": 50, "failed": 2,
                                         "contest": 0, "snap_at": None}}
        t = self._txt(d)
        self.assertIn("不参与排名", t)
        self.assertNotIn("第 0 名", t)


if __name__ == "__main__":
    unittest.main(verbosity=2)
