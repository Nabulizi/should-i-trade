"""test_eod_job.py — Offline tests for the standalone EOD runner."""
from __future__ import annotations
import os, sys, unittest
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import eod_job

SETTLED = datetime(2026, 11, 2, 17, 30)


class TestEodJob(unittest.TestCase):

    def test_weekend_is_a_clean_noop(self):
        with patch("data.market_state", return_value={"state": "weekend"}), \
             patch("scoring.compute_dashboard") as mock_dash:
            self.assertEqual(eod_job.run(), 0)
            mock_dash.assert_not_called()

    def test_late_wake_outside_after_hours_records_nothing(self):
        # launchd fires a missed job on wake. A mid-session or next-morning run
        # must not be logged as that day's end-of-day forecast.
        for state in ("premarket", "open", "closed"):
            with patch("data.market_state", return_value={"state": state}), \
                 patch("scoring.compute_dashboard") as mock_dash, \
                 patch("forecast_log.record_forecast") as mock_fc:
                self.assertEqual(eod_job.run(), 0, state)
                mock_dash.assert_not_called()
                mock_fc.assert_not_called()

    def test_after_hours_before_settle_time_records_nothing(self):
        # SPY volume is unfinished at 16:30: on 2026-12-17 that run missed the
        # +8 for high volume that the final 1.25x ratio earned.
        early = datetime(2026, 12, 17, 16, 30)
        with patch("data.market_state", return_value={"state": "afterhours"}), \
             patch("data.et_now", return_value=early), \
             patch("scoring.compute_dashboard") as mock_dash:
            self.assertEqual(eod_job.run(), 0)
            mock_dash.assert_not_called()

    def test_invalid_data_records_nothing_and_exits_1(self):
        # Data stays invalid until the after-hours window closes.
        with patch("data.market_state",
                   side_effect=[{"state": "afterhours"}, {"state": "closed"}]), \
             patch("data.et_now", return_value=SETTLED), \
             patch("scoring.compute_dashboard",
                   return_value={"data_quality": {"valid": False}}), \
             patch("time.sleep"), \
             patch("daily_history.record_daily_snapshot") as mock_snap, \
             patch("forecast_log.record_forecast") as mock_fc:
            self.assertEqual(eod_job.run(), 1)
            mock_snap.assert_not_called()
            mock_fc.assert_not_called()

    def test_invalid_data_retries_while_after_hours(self):
        # 2026-12-02: launchd fired the job during 2-second macOS dark wakes
        # (17:40:17-17:40:19, 19:38:54-19:38:56). With no network every fetch
        # failed and the day went unrecorded. A retry runs at a later wake.
        payload = {"data_quality": {"valid": True}, "total_score": 61,
                   "decision": "SELECTIVE"}
        with patch("data.market_state", return_value={"state": "afterhours"}), \
             patch("data.et_now", return_value=SETTLED), \
             patch("scoring.compute_dashboard",
                   side_effect=[{"data_quality": {"valid": False}}, payload]), \
             patch("time.sleep") as mock_sleep, \
             patch("daily_history.record_daily_snapshot",
                   return_value={"date": "x"}) as mock_snap, \
             patch("forecast_log.record_forecast", return_value=True), \
             patch("forecast_log.grade_pending", return_value=0):
            self.assertEqual(eod_job.run(), 0)
            mock_sleep.assert_called_once()
            mock_snap.assert_called_once_with(payload, "2026-11-02")

    def test_trading_day_records_snapshot_forecast_and_grades(self):
        payload = {"data_quality": {"valid": True}, "total_score": 61,
                   "decision": "SELECTIVE",
                   "pillars": {p: {"score": 50} for p in
                               ("volatility", "trend", "breadth", "momentum", "macro")}}
        with patch("data.market_state", return_value={"state": "afterhours"}), \
             patch("data.et_now", return_value=SETTLED), \
             patch("scoring.compute_dashboard", return_value=payload), \
             patch("daily_history.record_daily_snapshot",
                   return_value={"date": "x"}) as mock_snap, \
             patch("forecast_log.record_forecast", return_value=True) as mock_fc, \
             patch("forecast_log.grade_pending", return_value=1) as mock_grade:
            self.assertEqual(eod_job.run(), 0)
            mock_snap.assert_called_once()
            mock_fc.assert_called_once()
            mock_grade.assert_called_once()


if __name__ == "__main__":
    unittest.main()
