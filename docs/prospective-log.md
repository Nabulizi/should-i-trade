# Prospective Forecast Log — Predeclared Design

**Status:** Active (EOD track since 2026-07-12, model v6.1)
**Plan tasks:** P3-001, P3-005..P3-013 · **Decision:** D-009 (prospective
evidence outranks retrospective tuning)

Every trading day at the 17:30 ET snapshot, `forecast_log.py` appends one
immutable record of what the model said to `forecasts.jsonl`. Outcomes are
computed later from the next session's OHLC and appended to
`forecast_outcomes.jsonl`. Forecasts are never edited; `--audit` verifies
this with per-record hashes.

The point: the score gets graded by days it had not seen. No retrospective
tuning can touch these numbers.

## Tracks

| Track | Time (ET) | Status |
|---|---|---|
| `eod` | 17:30 close snapshot (16:05 until 2026-11-04, 16:30 until 2026-12-31, see below) | **Active** — the concept the 2005–2026 replay tested |
| `premarket` / `1000` / `1200` | — | Not started; separate tracks, never pooled with EOD |

## Observation time change (2026-11-04, P3-020)

The `eod` snapshot moved from 16:05 to 16:30 ET. VIX settles at 16:15 ET, so
an earlier run can read pre-final data: on 2026-11-02 the 16:10 run logged
45 where the final-close reading was 42. The 2005–2026 replay used final
closes, so 16:30 is closer to what was tested. Outcome formulas are
unchanged. Records before 2026-11-04 stay as written; when comparing, note
that they may have been taken before the settle.

## Observation time change (2026-12-31, P3-022)

The `eod` snapshot moved from 16:30 to 17:30 ET. SPY's volume keeps filling in
after the close, and the trend pillar scores it. Recomputing trend from final
bars for all 60 records written so far (40 on the scheduled job, 20 on the
server), the logged trend score was wrong in:

| Recorded at | Records | Wrong |
|---|---|---|
| 16:06–16:19 | 19 | 6 |
| 16:30 | 13 | 2 |
| 16:37–17:14 | 5 | 0 |
| 17:30 or later | 23 | 0 |

On 2026-12-17 the 16:30 run logged trend 20; the final 1.25x volume made it 28.
Records already written stay as they are.

Grading also waits one more day: a bar is graded only once its own date has
passed. 2026-12-29 was graded at 16:30 the next day as −0.887%, and the final
close made it −0.905%. Formulas are unchanged, and existing outcomes stay.

The live VIX percentile now uses 252 days, as the replay always did (it used
332). No logged day's points change, so `model_version` stays v6.1.

## Predeclared outcome definitions (P3-005..P3-008)

Declared **before** grading began; changing any formula requires a new track
or version — existing outcomes are never recomputed.

Let `C0` = SPY close on the forecast date; `O1/H1/L1/C1` = the next daily
bar's raw (unadjusted) open/high/low/close from Yahoo daily bars.

| Outcome | Formula | Notes |
|---|---|---|
| `next_return_pct` | `C1/C0 − 1` (%) | Close-to-close; direction context, not an alpha claim |
| `range_size_pct` | `(H1 − L1)/C0` (%) | Descriptive session size |
| `range_efficiency` | `\|C1 − O1\|/(H1 − L1)` | 1 ≈ clean trend day, ~0 ≈ round-trip chop; `null` when `H1 = L1` |
| `favorable_excursion_pct` | `H1/C0 − 1` (%) | Best case from the forecast reference |
| `adverse_excursion_pct` | `L1/C0 − 1` (%) | Worst case from the forecast reference |
| `large_move` | `\|next_return_pct\| ≥ 1.5%` | Event flag |

**Missing-data rule:** a forecast stays ungraded until its next daily bar
exists and its date has passed (weekends/holidays wait for the next trading day). Grading runs at
the following EOD job and via `python3 forecast_log.py --grade`.

**Grading delay:** outcomes are computed no earlier than one session after
the forecast; vendor bar revisions after grading are not re-applied.

## Liquidity readings (P3-018)

Each record also stores the liquidity card's 4-week and 13-week readings. They
are context and never feed the score. Declared before any live data existed:

**Question:** does either reading separate 10%+ SPY peak-to-trough drops within
the next 63 trading days better than the base rate, and is 13 weeks better than
4 weeks? **Sample:** one reading every 63 trading days, so outcomes don't
overlap. No conclusion before **8 non-overlapping Tightening readings** on that
lookback. Until then the 13-week reading stays secondary on the card.

## Risk line (P1-037)

Each record also stores the "Risk today" level and flags. Declared before any
live data existed, using the replay's outcome:

**Question:** do 10%+ SPY peak-to-trough drops within the next 63 trading days
become more frequent from Normal to Elevated to High? **Sample:** one reading
every 63 trading days, so outcomes don't overlap. No conclusion before **8
non-overlapping High readings**. If live data doesn't show that order, the line
stops leading the page.

## Next-session range (P2-024)

From 2026-12-31 each record stores `next_range`: the session it is for, the VIX used,
and the 25th, 50th and 75th percentile range. Declared before any record carried it:
once 60 records are graded, the share of `range_size_pct` values between `low_pct` and
`high_pct` should be 40-60%. Outside that, the page stops showing the range.

## Sample-size minimum (P3-009)

No rolling metric is displayed for a track with fewer than
**60 graded forecasts** (`MIN_SAMPLE_FOR_DISPLAY`). Early aggregate numbers
are noise theater; the raw records are still available for export.

## Storage & persistence (P3-010, Q-006)

Records are local JSONL files next to the code, git-ignored. **The public
Render demo's filesystem is ephemeral** — records vanish on spin-down, so
`/health` reports `forecast_log.persistent: false` there. A real archive
requires running locally (launchd/cron) or attaching durable storage —
`python3 eod_job.py` runs the snapshot + forecast + grading standalone
(no server needed), records only from 5:30 to 8 PM ET on trading days, and is
idempotent, so a launchd job can fire it after the close with retries. A day
the machine sleeps through that whole window has no record, and `--audit` shows
the gap.

## Integrity (P3-011, P3-012)

- One record per `(model_version, track, date)`; re-runs are no-ops.
- Days with invalid data quality are not recorded — a disabled reading is
  not a forecast.
- `input_manifest_hash` = SHA-256 over the canonical record body;
  `python3 forecast_log.py --audit` reports tampered records, duplicates,
  and every missed trading day, and exits non-zero on integrity
  failures.
- Model transitions are visible per record (`model_version`,
  `engine_commit`); different versions are never pooled silently (P3-017).

## What this is not

Not a trading system, not a performance claim, and not a leaderboard. It is
the mechanism by which the dashboard earns — or fails to earn — any future
claim, prospectively.
