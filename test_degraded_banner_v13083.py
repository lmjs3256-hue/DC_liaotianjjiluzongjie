# -*- coding: utf-8 -*-
"""报告降级提示（v1.30.83）单元测试。

背景：限流熔断后 /锁仓 仍会「成功完成」，但比例与排名两段都是「未获取」。
实测日志只有 15 行、耗时 53 秒，命令退出码 0——**看着像正常完成**。
若不在报告头部挑明，读的人会以为「这子网 owner 没锁仓 / 没排名」，
把取数失败误读成业务结论，这是比慢更严重的问题。

锁死的三件事：
  ① 比例缺失 → 头部出现「不完整」提示
  ② 排名缺失 → 同上
  ③ 数据齐全时**不得**出现提示（否则狼来了，久了就没人看）
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import lock_report as LR


def _base_d():
    """一份「主体完整、比例/排名都正常」的最小数据。"""
    return {
        "netuid": 4, "name": "Targon", "snap_at": None, "block": 9780000,
        "threshold": 180000.0, "eligible": 1000000.0,
        "rows": [{"coldkey": "ck1", "hotkey": "hk1", "mass": 183019.0, "conv": 183019.0,
                  "tao": 8733.63, "perpetual": True, "owner_side": True,
                  "init_at": None, "init_hint": "估算", "mass_ratio": 1.0, "conv_ratio": 1.0}],
        "third": [], "owner_rows": [
            {"coldkey": "ck1", "hotkey": "hk1", "mass": 183019.0, "conv": 183019.0,
             "tao": 8733.63, "perpetual": True, "owner_side": True,
             "init_at": None, "init_hint": "估算", "mass_ratio": 1.0, "conv_ratio": 1.0}],
        "third_mass": 0.0, "third_conv": 0.0,
        "owner_mass": 183019.0, "owner_conv": 183019.0,
        "owner_hotkey": "hk1", "owner_coldkey": "ck1",
        "registration": "2024-01-01", "alpha_out": 1000000.0, "protocol": 0.0,
        "price": 0.0477,
        "owner_ratio": {
            "ratio": 0.19, "total": 963483.0, "locked": 183019.0, "gov": 183019.0,
            "proto": 0.0, "balance": 963483.0, "free": 780464.0, "rows": 1,
            "scanned": 0, "total_items": 0, "src_ok": True, "note": "",
        },
        "owner_rank": {
            "netuid": 4, "me": {"netuid": 4, "name": "Targon", "rank": 6, "of": 120,
                                "ratio": 0.1899, "total": 963786.0,
                                "locked": 183019.0, "gov": 183019.0,
                                "proto": 0.0, "free": 780767.0,
                                "owner_tao": 8733.63, "owner_alpha": 183019,
                                "own_rows": 1, "pct": 2.61, "share": 1.0,
                                "total_tao": 8733.63, "has_third": False, "is_me": True},
            "ranked": [], "count": 120, "total": 120, "contest": 24,
            "scanned": 120, "failed": 0, "snap_at": None,
        },
    }


def _txt(d):
    return LR.format_report(d)


class DegradedBannerTest(unittest.TestCase):
    def test_正常数据不出现降级提示(self):
        t = _txt(_base_d())
        self.assertNotIn("本次报告不完整", t)

    def test_比例缺失要提示(self):
        d = _base_d()
        d["owner_ratio"] = dict(d["owner_ratio"])
        d["owner_ratio"].update(ratio=None, note="alpha/leaderboard 取数失败（多为 taostats 限流），本次未取得持仓总量")
        t = _txt(d)
        self.assertIn("本次报告不完整", t)
        self.assertIn("owner 锁仓比例未获取", t)
        # 不能因为缺比例就编一个数出来：比例段必须写「未获取」而不是给公式算式。
        # 注意只看【owner 锁仓比例】段——v1.30.84 的排名段本身会算自锁率，
        # 那里出现「÷ owner 全部持仓」是正常的，用它判断会误报。
        seg = t.split("【owner 锁仓比例】")[1].split("【")[0]
        self.assertIn("未获取", seg)
        self.assertNotIn("÷ owner 全部持仓", seg)

    def test_排名缺失要提示(self):
        d = _base_d()
        d["owner_rank"] = {"netuid": 4, "me": None, "ranked": [], "count": 0,
                           "scanned": 0, "failed": 0, "contest": 0, "snap_at": None,
                           "note": "排名取数失败：taostats 限流"}
        t = _txt(d)
        self.assertIn("本次报告不完整", t)
        self.assertIn("全网排名未获取", t)
        # 不得出现「无锁仓，不参与排名」这种把失败说成业务结论的表述
        self.assertNotIn("不参与排名", t)

    def test_两者都缺合并成一行(self):
        d = _base_d()
        d["owner_ratio"] = dict(d["owner_ratio"])
        d["owner_ratio"].update(ratio=None, note="限流")
        d["owner_rank"] = {"netuid": 4, "me": None, "ranked": [], "count": 0,
                           "scanned": 0, "failed": 0, "contest": 0, "snap_at": None,
                           "note": "限流"}
        t = _txt(d)
        self.assertEqual(t.count("本次报告不完整"), 1, "只提示一次，不重复刷屏")
        self.assertIn("owner 锁仓比例未获取", t)
        self.assertIn("全网排名未获取", t)

    def test_提示出现在标题之后正文之前(self):
        d = _base_d()
        d["owner_ratio"] = dict(d["owner_ratio"])
        d["owner_ratio"].update(ratio=None, note="限流")
        lines = _txt(d).split("\n")
        idx_banner = next(i for i, s in enumerate(lines) if "本次报告不完整" in s)
        idx_title = next(i for i, s in enumerate(lines) if s.startswith("🔒 SN4"))
        idx_rows = next(i for i, s in enumerate(lines) if s.startswith("锁定行数"))
        self.assertLess(idx_title, idx_banner)
        self.assertLess(idx_banner, idx_rows)


if __name__ == "__main__":
    unittest.main(verbosity=2)
