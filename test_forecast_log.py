"""test_forecast_log.py — Offline tests for the prospective forecast log.

Covers P3-001 (EOD record), P3-005..008 (predeclared outcome math),
P3-011 (idempotent, forecasts never mutated), P3-012 (audit integrity).
No network: bars are synthetic, files live in a temp dir.
"""
from __future__ import annotations
import json, os, sys, tempfile, unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import forecast_log as fl


def _dashboard(total=62, valid=True, version="v6.1") -> dict:
    return {
        "model_version": version,
        "total_score": total,
        "raw_total_score": total,
        "decision": "SELECTIVE",
        "natural_decision": "SELECTIVE",
        "data_quality": {"valid": valid},
        "as_of": {"calculated_at": "2026-07-10T16:05:00-04:00",
                  "market_data_as_of": "2026-07-10", "session": "afterhours",
                  "history_last_bar": "2026-07-10"},
        "pillars": {k: {"score": 50} for k in
                    ("volatility", "trend", "breadth", "momentum", "macro")},
        "reliability": {"level": "high", "coverage_pct": 100.0},
        "vol_target": {"exposure_pct": 60.0},
        "data_sources": {},
    }


_BARS = [
    {"date": "2026-07-09", "open": 99.0,  "high": 101.0, "low": 98.0,  "close": 100.0},
    {"date": "2026-07-10", "open": 100.5, "high": 102.0, "low": 99.5,  "close": 100.0},
    {"date": "2026-07-13", "open": 101.0, "high": 104.0, "low": 100.0, "close": 103.0},
]


class _TmpFiles(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (fl.FORECAST_FILE, fl.OUTCOME_FILE)
        fl.FORECAST_FILE = os.path.join(self._tmp.name, "forecasts.jsonl")
        fl.OUTCOME_FILE = os.path.join(self._tmp.name, "outcomes.jsonl")

    def tearDown(self):
        fl.FORECAST_FILE, fl.OUTCOME_FILE = self._orig
        self._tmp.cleanup()


class TestRecording(_TmpFiles):

    def test_record_is_idempotent(self):
        self.assertTrue(fl.record_forecast(_dashboard(), "2026-07-10"))
        self.assertFalse(fl.record_forecast(_dashboard(), "2026-07-10"))
        self.assertEqual(len(fl._read_jsonl(fl.FORECAST_FILE)), 1)

    def test_invalid_data_quality_is_not_a_forecast(self):
        self.assertFalse(fl.record_forecast(_dashboard(valid=False), "2026-07-10"))
        self.assertEqual(fl._read_jsonl(fl.FORECAST_FILE), [])

    def test_record_schema_and_hash(self):
        fl.record_forecast(_dashboard(), "2026-07-10")
        row = fl._read_jsonl(fl.FORECAST_FILE)[0]
        for key in ("forecast_date", "observation_track", "model_version",
                    "calculated_at", "market_data_as_of", "total_score",
                    "decision_band", "displayed_band", "pillars",
                    "reliability", "volatility_budget", "input_manifest_hash"):
            self.assertIn(key, row)
        self.assertEqual(row["input_manifest_hash"], fl._manifest_hash(row))

    def test_different_model_versions_do_not_collide(self):
        self.assertTrue(fl.record_forecast(_dashboard(version="v6.1"), "2026-07-10"))
        self.assertTrue(fl.record_forecast(_dashboard(version="v7.0"), "2026-07-10"))
        self.assertEqual(len(fl._read_jsonl(fl.FORECAST_FILE)), 2)


class TestOutcomeMath(_TmpFiles):
    """Predeclared formulas (docs/prospective-log.md) — P3-005..P3-008."""

    def test_outcome_values(self):
        fl.record_forecast(_dashboard(), "2026-07-10")
        fc = fl._read_jsonl(fl.FORECAST_FILE)[0]
        out = fl.compute_outcome(fc, _BARS)
        # C0=100; next bar: O 101, H 104, L 100, C 103
        self.assertEqual(out["next_bar_date"], "2026-07-13")
        self.assertAlmostEqual(out["next_return_pct"], 3.0)
        self.assertAlmostEqual(out["range_size_pct"], 4.0)
        self.assertAlmostEqual(out["range_efficiency"], 0.5)   # |103-101|/4
        self.assertAlmostEqual(out["favorable_excursion_pct"], 4.0)
        self.assertAlmostEqual(out["adverse_excursion_pct"], 0.0)
        self.assertTrue(out["large_move"])                      # 3.0 >= 1.5

    def test_record_keeps_liquidity_readings_for_later_grading(self):
        dash = _dashboard()
        dash["liquidity"] = {
            "tone": "Neutral", "loosening_votes": 1.0, "tightening_votes": 0,
            "longer": {"tone": "Tightening"}, "high_vol_tightening": False,
            "read": "copy that should not be logged",
            "items": [{"key": "two_year", "value": 4.61, "change": -0.17, "direction": "loosening",
                       "as_of": "2026-10-29", "label": "2Y yield %", "hint": "x", "source": "y",
                       "available": True, "level": None}],
        }
        fl.record_forecast(dash, "2026-07-10")
        logged = fl._read_jsonl(fl.FORECAST_FILE)[0]["liquidity"]
        self.assertEqual(logged["tone"], "Neutral")
        self.assertEqual(logged["longer_tone"], "Tightening")
        self.assertEqual(logged["series"]["two_year"],
                         {"value": 4.61, "change": -0.17, "direction": "loosening", "as_of": "2026-10-29"})
        self.assertNotIn("read", logged)
        self.assertEqual(fl.audit()["tampered"], [])

    def test_record_keeps_the_risk_read_for_later_grading(self):
        dash = _dashboard()
        dash["risk_read"] = {"level": "Elevated", "color": "orange",
                             "flags": ["SPY is below its 50-day average"]}
        fl.record_forecast(dash, "2026-07-10")
        logged = fl._read_jsonl(fl.FORECAST_FILE)[0]["risk_read"]
        self.assertEqual(logged, {"level": "Elevated", "flags": ["SPY is below its 50-day average"]})

    def test_record_keeps_the_next_session_range_for_grading(self):
        dash = _dashboard()
        dash["next_range"] = {"session": "2026-07-13", "vix": 17.0, "low_pct": 0.69, "high_pct": 1.24}
        fl.record_forecast(dash, "2026-07-10")
        self.assertEqual(fl._read_jsonl(fl.FORECAST_FILE)[0]["next_range"], dash["next_range"])

    def test_liquidity_failure_does_not_block_the_forecast(self):
        dash = _dashboard()
        dash["liquidity"] = {"valid": False}
        self.assertTrue(fl.record_forecast(dash, "2026-07-10"))
        self.assertIsNone(fl._read_jsonl(fl.FORECAST_FILE)[0]["liquidity"]["tone"])

    def test_flat_bar_efficiency_is_none(self):
        bars = _BARS[:2] + [{"date": "2026-07-13", "open": 100.0, "high": 100.0,
                             "low": 100.0, "close": 100.0}]
        fl.record_forecast(_dashboard(), "2026-07-10")
        out = fl.compute_outcome(fl._read_jsonl(fl.FORECAST_FILE)[0], bars)
        self.assertIsNone(out["range_efficiency"])
        self.assertFalse(out["large_move"])

    def test_no_next_bar_stays_ungraded(self):
        fl.record_forecast(_dashboard(), "2026-07-10")
        fc = fl._read_jsonl(fl.FORECAST_FILE)[0]
        self.assertIsNone(fl.compute_outcome(fc, _BARS[:2]))   # no bar after 07-10
        self.assertIsNone(fl.compute_outcome(fc, []))


class TestGrading(_TmpFiles):

    def test_grade_pending_is_idempotent_and_never_mutates_forecasts(self):
        fl.record_forecast(_dashboard(), "2026-07-10")
        before = open(fl.FORECAST_FILE).read()
        self.assertEqual(fl.grade_pending(bars=_BARS), 1)
        self.assertEqual(fl.grade_pending(bars=_BARS), 0)      # already graded
        self.assertEqual(open(fl.FORECAST_FILE).read(), before)
        self.assertEqual(len(fl._read_jsonl(fl.OUTCOME_FILE)), 1)

    def test_todays_bar_is_not_graded(self):
        # 2026-12-29 was graded at 16:30 the next day as -0.887%; the final
        # close made it -0.905%, and outcomes are never rewritten.
        from datetime import datetime
        fl.record_forecast(_dashboard(), "2026-07-10")
        with patch("data.et_now", return_value=datetime(2026, 7, 13, 19, 0)):
            self.assertEqual(fl.grade_pending(bars=_BARS), 0)
        with patch("data.et_now", return_value=datetime(2026, 7, 14, 17, 30)):
            self.assertEqual(fl.grade_pending(bars=_BARS), 1)

    def test_ungradeable_forecast_waits(self):
        fl.record_forecast(_dashboard(), "2026-07-13")          # last bar → no next
        self.assertEqual(fl.grade_pending(bars=_BARS), 0)
        self.assertEqual(fl._read_jsonl(fl.OUTCOME_FILE), [])


class TestAudit(_TmpFiles):

    def test_clean_log_passes(self):
        fl.record_forecast(_dashboard(), "2026-07-10")
        report = fl.audit()
        self.assertTrue(report["ok"])
        self.assertEqual(report["tampered"], [])
        self.assertEqual(report["duplicates"], [])

    def test_tampered_record_is_flagged(self):
        fl.record_forecast(_dashboard(total=62), "2026-07-10")
        row = fl._read_jsonl(fl.FORECAST_FILE)[0]
        row["total_score"] = 95                                 # edit after the fact
        with open(fl.FORECAST_FILE, "w") as f:
            f.write(json.dumps(row) + "\n")
        report = fl.audit()
        self.assertFalse(report["ok"])
        self.assertEqual(report["tampered"], ["2026-07-10"])

    def test_every_missed_trading_day_is_reported(self):
        fl.record_forecast(_dashboard(), "2026-07-01")
        fl.record_forecast(_dashboard(), "2026-07-07")          # Jul 3 holiday, 4-5 weekend
        self.assertEqual(fl.audit()["missed_days"], ["2026-07-02", "2026-07-06"])
        self.assertEqual(fl.status()["missed_days"], 2)

    def test_unreadable_line_does_not_hide_later_records(self):
        fl.record_forecast(_dashboard(), "2026-07-01")
        with open(fl.FORECAST_FILE, "a") as f:
            f.write('{"forecast_date": "2026-07-\n')
        fl.record_forecast(_dashboard(), "2026-07-06")
        self.assertFalse(fl.record_forecast(_dashboard(), "2026-07-06"))

    def test_status_shape(self):
        fl.record_forecast(_dashboard(), "2026-07-10")
        st = fl.status()
        self.assertEqual(st["count"], 1)
        self.assertEqual(st["last_forecast_date"], "2026-07-10")
        self.assertEqual(st["track"], "eod")


if __name__ == "__main__":
    unittest.main()
