# -*- coding: utf-8 -*-
"""SN74 进度播报节奏回归（脚本 v1.0.7）

v1.0.7 起播报节奏改为两档：
  · 默认（ETA > 30 分钟或无法估算）→ 每小时推一次
  · ETA <= 30 分钟              → 每 5 分钟推一次
  · 已过门槛（ratio >= 1.0）     → 不再推进度播报，只推一次性过线提醒

同时覆盖：owner 易主后停、429 取数失败保留真实进度不臆测、文案 % 转义、
播报含 ETA、mass 不足不硬编天数。

关键：所有 STATE/LOG 走临时目录，mock 底层取数与 push，绝不污染真实
exports/_sn74_owner_watch_state.json（规则 v1.77/v1.78 教训）。
"""
import datetime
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


class PushCadenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sn74_cad_")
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
        # mass 远高于门槛 → ETA 很长 → 走每小时档
        W._LAST_MASS = 800000.0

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

    def set_fast_mode(self):
        """构造 ETA <= 30 分钟的情形（实测约 18 分钟）。

        注意：真实运行中 _LAST_MASS 由 get_progress 内部写入；这里 get_progress
        被 mock 掉不会写，所以 mock 自己同步 mass，否则 ETA 判不出来。
        参数已按 tau=43.28 天实算：mass 710000 / conv 672130 / 门槛 672141 → 18.1 分钟。
        """
        self.conv = 672130.0
        self.ratio = self.conv / self.threshold
        W._LAST_MASS = 710000.0
        W.get_progress = self._progress_with_mass

    def _progress_with_mass(self, cfg):
        W._LAST_MASS = 710000.0
        return self.conv, self.threshold, self.ratio

    # ---------- 节奏判定纯函数 ----------

    def test_interval_normal_long_eta(self):
        self.assertEqual(W._push_interval_sec(0.98, 7200), W.PROGRESS_NORMAL_PUSH_SEC)

    def test_interval_normal_none_eta(self):
        # ETA 无法估算：仍按每小时，不因缺数据而停播
        self.assertEqual(W._push_interval_sec(0.99, None), W.PROGRESS_NORMAL_PUSH_SEC)

    def test_interval_boundary_60min(self):
        # v1.0.8：阈值由 30 分钟放宽到 60 分钟
        # 恰好 60 分钟 → 进快档
        self.assertEqual(W._push_interval_sec(0.999, 3600), W.NEAR_SUCCESS_PUSH_SEC)
        # 60 分零 1 秒 → 仍每小时
        self.assertEqual(W._push_interval_sec(0.999, 3601), W.PROGRESS_NORMAL_PUSH_SEC)
        # 旧口径 30 分钟（1800 秒）现在也必须进快档
        self.assertEqual(W._push_interval_sec(0.999, 1800), W.NEAR_SUCCESS_PUSH_SEC)

    def test_delta_trigger(self):
        # v1.0.8：进度涨幅 >= 0.05 个百分点 → 即使未满时间周期也播报
        st = {"last_push_ratio": 0.9981}
        # 涨 0.13 个百分点，且距上次已 55 分钟 → 触发
        self.assertTrue(W._should_push_by_delta(st, 0.9994, 3300))
        # 涨幅不足 0.05 个百分点 → 不触发
        self.assertFalse(W._should_push_by_delta(st, 0.9982, 3300))
        # 涨幅够但距上次不足 60 秒 → 不触发（防同一波数据连推）
        self.assertFalse(W._should_push_by_delta(st, 0.9994, 30))
        # 没有历史基线 → 不触发（首次交给时间节流）
        self.assertFalse(W._should_push_by_delta({}, 0.9994, 3300))
        # 基线非数值 → 不触发
        self.assertFalse(W._should_push_by_delta({"last_push_ratio": None}, 0.9994, 3300))

    def test_interval_over_line_stops(self):
        # 已过门槛：进度播报停，交给一次性过线提醒
        self.assertIsNone(W._push_interval_sec(1.0, 0))
        self.assertIsNone(W._push_interval_sec(1.02, 0))

    # ---------- 端到端：每小时档 ----------

    def test_first_push_happens_immediately(self):
        # 首次没有时间戳，应立即推一条，不用等满一小时
        self.ratio = 0.9845
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        self.assertEqual(len(self.pushed_tg), 1)
        self.assertEqual(st["pushed"]["near_success_count"], 1)

    def test_no_repeat_within_1hour(self):
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        # 59 分钟后：不该再推
        st["last_progress_push"] = iso_ago(59 * 60)
        st["last_progress_check"] = iso_ago(400)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)

    def test_repeat_after_1hour(self):
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        st["last_progress_push"] = iso_ago(3601)
        st["last_progress_check"] = iso_ago(400)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 2)
        self.assertEqual(st["pushed"]["near_success_count"], 2)

    def test_high_ratio_but_long_eta_still_hourly(self):
        # 99.8% 但 ETA 还有几小时 → 仍每小时，不再因"过 99.5%"就 5 分钟
        self.conv = 671000.0
        self.ratio = self.conv / self.threshold
        W._LAST_MASS = 900000.0
        self.assertGreater(self.ratio, 0.995)
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        self.assertEqual(st.get("push_interval_sec"), W.PROGRESS_NORMAL_PUSH_SEC)
        # 5 分钟后不该再推
        st["last_progress_push"] = iso_ago(300)
        st["last_progress_check"] = iso_ago(400)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)

    # ---------- 端到端：ETA<=30 分钟切 5 分钟档 ----------

    def test_fast_mode_switches_to_5min(self):
        self.set_fast_mode()
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        self.assertEqual(st.get("push_interval_sec"), W.NEAR_SUCCESS_PUSH_SEC)
        self.assertIn("即将完成", self.pushed_fg[0][0])

    def test_fast_mode_no_repeat_within_5min(self):
        self.set_fast_mode()
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        st["last_progress_push"] = iso_ago(240)
        st["last_progress_check"] = iso_ago(400)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)

    def test_fast_mode_repeat_after_5min(self):
        self.set_fast_mode()
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        st["last_progress_push"] = iso_ago(301)
        st["last_progress_check"] = iso_ago(400)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 2)

    def test_eta_seconds_matches_eta_text(self):
        # 快档判定与文案同源：都应给出「到门槛」的估算
        W._LAST_MASS = 800000.0
        eta = W._eta_seconds(660000.0, 672141.0)
        self.assertIsNotNone(eta)
        self.assertGreater(eta, 0)
        txt = W._eta_text(660000.0, 672141.0, 800000.0)
        self.assertIn("预计易主时间：约", txt)

    def test_eta_seconds_insufficient_mass(self):
        # 锁仓不足门槛 → 无 ETA（不硬编），节奏落回每小时
        W._LAST_MASS = 600000.0
        self.assertIsNone(W._eta_seconds(660000.0, 672141.0))
        self.assertEqual(W._push_interval_sec(0.98, None), W.PROGRESS_NORMAL_PUSH_SEC)

    # ---------- 成功 / 异常路径 ----------

    def test_stops_after_success(self):
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), 1)
        self.owner = CHAL
        st["last_progress_check"] = iso_ago(400)
        st["last_progress_push"] = iso_ago(4000)
        result = W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(result, "success")
        self.assertTrue(st["pushed"]["success"])
        self.assertEqual(len(self.pushed_fg), 2)
        self.assertIn("易主成功", self.pushed_fg[1][0])

    def test_progress_query_fail_keeps_last(self):
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        before = st["last_ratio"]
        W.get_progress = lambda cfg: (None, None, None)
        st["last_progress_check"] = iso_ago(400)
        st["last_progress_push"] = iso_ago(4000)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(st["last_ratio"], before)   # 真实值未被归零覆盖
        self.assertEqual(len(self.pushed_fg), 2)     # 用缓存进度继续按节奏播报

    def test_over_line_once_only(self):
        self.conv = 680000.0
        self.ratio = self.conv / self.threshold
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        self.assertTrue(st["pushed"]["over_line"])
        over = [x for x in self.pushed_fg if "已过线" in x[0]]
        self.assertTrue(over, "过线提醒未推送")
        # 第二轮：过线提醒不重复，进度播报也不推（interval=None）
        n = len(self.pushed_fg)
        st["last_progress_check"] = iso_ago(400)
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(len(self.pushed_fg), n)

    def test_digest_no_percent_format_error(self):
        st = self.fresh()
        try:
            W.check_once(self.cfg, st, nopush=False)
        except ValueError as e:
            self.fail("播报文案 %% 转义错误：%s" % e)
        self.assertIn("100%", self.pushed_fg[0][1])

    def test_broadcast_contains_eta(self):
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        body = self.pushed_fg[0][1]
        self.assertIn("预计易主时间", body)
        self.assertIn("仅供参考", body)

    def test_eta_mass_insufficient_no_hardcode(self):
        days, note = W.estimate_eta(660000.0, 672141.0, 600000.0)
        self.assertIsNone(days)
        self.assertIn("追加锁仓", note)
        txt = W._eta_text(660000.0, 672141.0, 600000.0)
        self.assertIn("无法估算", txt)

    def test_eta_missing_mass_no_hardcode(self):
        txt = W._eta_text(660000.0, 672141.0, None)
        self.assertIn("无法估算", txt)

    def test_consecutive_fail_logged(self):
        # v1.0.6：429 静默跳过不可观测 → 加连续失败日志
        W.get_metrics = lambda cfg: None
        st = self.fresh()
        r = W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(r, "skip")
        self.assertEqual(st.get("consecutive_fail"), 1)
        with open(self.log_path, encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("已连续 1 轮跳过", txt)

    def test_recover_logged(self):
        W.get_metrics = lambda cfg: None
        st = self.fresh()
        W.check_once(self.cfg, st, nopush=False)
        W.get_metrics = lambda cfg: {"owner_hotkey": OLD, "block_number": 1}
        W.check_once(self.cfg, st, nopush=False)
        self.assertEqual(st.get("consecutive_fail"), 0)
        with open(self.log_path, encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("取数恢复", txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
