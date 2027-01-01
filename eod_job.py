#!/usr/bin/env python3
"""
eod_job.py — standalone end-of-day snapshot + forecast + grading.

Runs the same work as the server's 17:30 ET scheduler job, without needing
the server to be up: records the daily close snapshot (daily_history.json),
appends the day's immutable forecast record (forecasts.jsonl, P3-001), and
grades any pending forecasts whose next session has completed.

Intended for launchd/cron on a machine where the server isn't running all
day. Safe by construction:
  - it only records in after-hours (4-8 PM ET on a trading day); anything else
    is a no-op, so a job launchd fires late on wake can't log a mid-session
    reading as that day's end-of-day forecast; before EOD_SNAPSHOT_TIME_ET it
    also waits, since SPY's volume is still filling in (P3-022)
  - every write is idempotent (same-date replace / one record per day),
    so overlapping with a running server or a retry run is harmless
  - invalid data quality records nothing (a disabled reading is not a
    forecast)

Run:  python3 eod_job.py          # 4-8 PM ET on a trading day
Exit: 0 on success or clean no-op, 1 when live data was unusable.
"""
from __future__ import annotations

import logging
import sys
import time

logger = logging.getLogger("eod_job")
_RETRY_SECS = 30  # same cadence as the server's scheduler loop


def run() -> int:
    from config import EOD_SNAPSHOT_TIME_ET
    from data import et_now, market_state
    from scoring import compute_dashboard
    from daily_history import record_daily_snapshot
    import forecast_log

    state = market_state()["state"]
    if state != "afterhours":
        logger.info("Not after hours on a trading day (state=%s) — nothing to do.", state)
        return 0

    now = et_now()
    if now.strftime("%H:%M") < EOD_SNAPSHOT_TIME_ET:
        logger.info("Closing data not settled until %s ET — nothing to do.", EOD_SNAPSHOT_TIME_ET)
        return 0

    today = now.date().isoformat()
    # launchd often fires this during a seconds-long macOS dark wake with no
    # network, so every fetch fails. Retry until the after-hours window closes;
    # the process sleeps with the Mac and tries again at a later wake.
    while not (data := compute_dashboard()).get("data_quality", {}).get("valid", False):
        if market_state()["state"] != "afterhours":
            logger.warning("Live data invalid on %s — nothing recorded.", today)
            return 1
        logger.warning("Live data invalid on %s — retrying in %ds.", today, _RETRY_SECS)
        time.sleep(_RETRY_SECS)

    snap = record_daily_snapshot(data, today)
    recorded = forecast_log.record_forecast(data, today)
    graded = forecast_log.grade_pending()
    logger.info("EOD job %s: snapshot=%s forecast=%s graded=%d score=%s (%s)",
                today, "ok" if snap else "skipped",
                "new" if recorded else "already-recorded", graded,
                data.get("total_score"), data.get("decision"))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s")
    sys.exit(run())
