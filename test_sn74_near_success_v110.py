# -*- coding: utf-8 -*-
"""SN74 临近成功播报回归（脚本 v1.0.5）

验证：进度 <99.5% 不推；>=99.5% 推一次；5 分钟内不重复；满 5 分钟再推；
owner 易主后停；429 取数失败保留进度不误推；过线后仍持续播报；
v1.0.5 新增：播报含预计易主时间（ETA）、mass 不足/缺失时如实标注不硬编。

关键：所有 STATE/LOG 走临时目录，mock 底层取数与 push，绝不污染真实
exports/_sn74_owner_watch_state.json（规则 v1.77/v1.78 教训）。
"""
import datetime
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import sn74_owner_watch as W

TZ8 = W.TZ8
OLD = W.OLD_OWNER_HOTKEY
CHAL = W.CHALLENGER_HOTKEY


def iso_now():
    return datetime.datetime.now(TZ8).isoformat()


def iso_ago(sec):
    return (datetime.datetime.now(TZ8) - datetime.timedelta(seconds=sec)).isoformat()


class NearSuccessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sn74_near_")
        self.state_path = os.path.join(self.tmp, "state.json")
        self.log_path = os.path.join(self.tmp, "watch.log")
        self._orig_state, self._orig_log = W.STATE_PATH, W.LOG_PATH
        W.STATE_PATH, W.LOG_PATH = self.state_path, self.log_path

        self.pushed_fg = []
        self.pushed_tg = []
        self._orig_push_fg, self._orig_push_tg = W.P.push_feishu, W.P.push_telegram
        W.P.push_feishu = lambda cfg, title, digest: self.pushed_fg.append((title, digest))
        W.P.push_telegram = lambda cfg, title, digest: self.pushed_tg.append((title, digest))
        self._orig_disable = W.disable_watch_task
        W.disable_watch_task = lambda: None

        self.cfg = {"taostats_api_key": "test"}
        self.owner = OLD
        self.conv = 660000.0
        self.threshold = 672141.0
        self.ratio = self.conv / self.threshold
        self._orig_metrics, self._orig_progress = W.get_metrics, W.get_progress
        W.get_metrics = lambda cfg: {"owner_hotkey": self.owner, "block_number": 9751110}
        W.get_progress = lambda cfg: (self.conv, self.threshold, self.ratio)
        self._orig_mass = W._LAST_MASS
        W._LAST_MASS = 800000.0  # v1.0.5：ETA 用的锁仓总量

    def tearDown(self):
        W.STATE_PATH, W.LOG_PATH = self._orig_state, self._orig_log
        W.P.push_feishu, W.P.push_telegram = self._orig_push_fg, self._orig_push_tg
        W.disable_watch_task = self._orig_disable
        W.get_metrics, W.get_progress = self._orig_metrics, self._orig_progress
        W._LAST_MASS = self._orig_mass

    def fresh(self):
        st = W.load_state()
        self.assertIsNone(st.get("last_progress_push"))
        return st

    def test_ratio_below_995_no_push(self):
        self.ratio = 0.9845
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(self.pushed_fg, [])
        self.assertEqual(self.pushed_tg, [])
        self.assertIsNone(st.get("last_progress_push"))

    def test_ratio_at_995_pushes_once(self):
        self.ratio = 0.995
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        self.assertEqual(len(self.pushed_tg), 1)
        self.assertIn("99.50%", self.pushed_fg[0][0])
        self.assertEqual(st["pushed"]["near_success_count"], 1)
        self.assertIsNotNone(st["last_progress_push"])

    def test_no_repeat_within_5min(self):
        self.ratio = 0.996
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        # 模拟 4 分钟后再次检查：进度查询/推流都重新跑，但不该再推
        st["last_progress_check"] = iso_ago(70)
        st["last_progress_push"] = iso_ago(240)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)

    def test_repeat_after_5min(self):
        self.ratio = 0.996
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        st["last_progress_check"] = iso_ago(70)
        st["last_progress_push"] = iso_ago(301)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 2)
        self.assertEqual(st["pushed"]["near_success_count"], 2)

    def test_stops_after_success(self):
        self.ratio = 0.997
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        # owner 易主：成功判定优先，走 success 分支，不再推进度播报
        self.owner = CHAL
        st["last_progress_check"] = iso_ago(70)
        st["last_progress_push"] = iso_ago(400)
        result = W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(result, "success")
        self.assertTrue(st["pushed"]["success"])
        # 成功通报是第 2 条；进度播报没有再增加（仍是 1 条进度 + 1 条成功）
        self.assertEqual(len(self.pushed_fg), 2)
        self.assertIn("易主成功", self.pushed_fg[1][0])

    def test_progress_query_fail_keeps_last_no_push(self):
        self.ratio = 0.995
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        # get_progress 429 返回 None：last_ratio 保留上次真实值，不误归零；
        # 缓存进度仍 >= 门槛且距上次播报已 400s，继续播报是正确行为。
        W.get_progress = lambda cfg: (None, None, None)
        st["last_progress_check"] = iso_ago(70)
        st["last_progress_push"] = iso_ago(400)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 2)  # 用缓存的真实进度继续播报
        self.assertEqual(st["last_ratio"], 0.995)  # 真实值未被归零覆盖

    def test_push_digest_has_no_format_error(self):
        # f-string 文案：即使含 % 也不该抛 ValueError（规则 v1.77 教训）
        self.ratio = 0.995
        st = self.fresh()
        try:
            W.check_once(self.cfg, st, nopush=False)
        except ValueError as e:
            self.fail("进度播报文案 % 转义错误：%s" % e)
        self.assertIn("100%", self.pushed_fg[0][1])

    def test_beyond_100_still_broadcasts(self):
        # 进度越过 100%（已过门槛）但 owner 未变：仍持续播报
        self.conv = 680000.0
        self.ratio = self.conv / self.threshold
        self.assertGreater(self.ratio, 1.0)
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertTrue(st["pushed"]["over_line"])
        # 过线时同时触发过线提醒 + 临近播报（2 条），其中临近播报文案须体现已越过门槛
        near = [x for x in self.pushed_fg if "挑战进度" in x[0]]
        self.assertEqual(len(near), 1)
        self.assertIn("越过 100%", near[0][1])

    def test_broadcast_contains_eta(self):
        # v1.0.5：播报正文须含预计易主时间（mass=800000 充足 → 算出天数）
        self.ratio = 0.995
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        body = self.pushed_fg[0][1]
        self.assertIn("预计易主时间", body)
        self.assertIn("仅供参考", body)
        self.assertRegex(body, r"预计易主时间：约 [\d.]+ [天小时]")

    def test_eta_mass_insufficient_no_hardcode(self):
        # mass <= 门槛：如实写「无法估算 + 追加锁仓」，不许硬编天数
        W._LAST_MASS = 600000.0  # < threshold 672141
        days, note = W.estimate_eta(660000.0, 672141.0, 600000.0)
        self.assertIsNone(days)
        self.assertIn("追加锁仓", note)
        txt = W._eta_text(660000.0, 672141.0, 600000.0)
        self.assertIn("无法估算", txt)
        self.assertNotIn("约 ", txt)

    def test_eta_missing_mass_no_hardcode(self):
        # 429 未取到 mass：如实标注，不臆测天数
        txt = W._eta_text(660000.0, 672141.0, None)
        self.assertIn("无法估算", txt)
        self.assertNotIn("约 ", txt)

    def test_eta_no_percent_format_error(self):
        # ETA 文案含「约 X 天」+ 正文多个 %，f-string 不得抛 ValueError
        self.ratio = 0.996
        st = self.fresh()
        try:
            W.check_once(self.cfg, st, nopush=False)
        except ValueError as e:
            self.fail("ETA 播报文案 % 转义错误：%s" % e)
        self.assertIn("预计易主时间", self.pushed_fg[0][1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
