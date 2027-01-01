# Backtest Methodology

This document records how the Market Quality Score claims should be reproduced
and interpreted. The dashboard is a market-conditions and exposure gauge, not a
return predictor or financial advice.

## Current Headline Claim

The README summarizes the composite score conservatively:

- Higher scores did not reliably predict which individual days would be
  profitable.
- A rule that stays long SPY when the score clears the engagement threshold must
  be judged against same-exposure SPY and no-pillar volatility baselines before
  it can claim timing value.
- A no-pillar volatility-targeting baseline at matched exposure outperformed
  the score-timing rule on return, Sharpe, and max drawdown in the validation
  window; treat any timing claim as unsupported until this baseline is beaten
  out of sample.
- Drawdown reduction is useful only after separating it from the mechanical
  benefit of simply holding less SPY.
- The pre-registered next-session conditions test FAILED: top-decile score
  days were not followed by measurably cleaner-trending sessions (see the
  Next-Session Trading Conditions section of the report). The spread ran
  negative — calm, high-score tape was followed by slightly choppier
  sessions than stressed tape.
- The current engagement threshold under test is 55, not 70.
- The forward-VOLATILITY claim passed a preregistered test (QR-010 in the
  quant-research repo, frozen spec, single run 2026-07-15): low scores
  preceded elevated 21-day realized SPY volatility (block Spearman -0.44,
  p < 1e-5; bottom score quintile 24.8% vs top 12.2% annualized forward
  vol; negative in all four subperiods). Preregistered wording gate: the
  result is consistent with known volatility persistence — same-day VIX
  (rho 0.66) and trailing realized vol (0.56) each predicted forward vol
  BETTER than the composite (0.44), so the score demonstrates no added
  forecasting information beyond VIX. The score also separates only the
  worst regime quintile from the rest (quintile means 24.8/16.9/12.2/12.1/
  12.2): it is a "bad tape" detector, not a graded dial at the top.
  Reproduce: `python3 backtest_vol.py`; record in
  quant-research `results/QR-010-mqs-volatility/`.

- The liquidity card's historical figures come from `backtest_liquidity.py`, a
  single exploratory pass that was not preregistered: Tightening weeks preceded
  10%+ SPY drops within 3 months more often than all weeks. It uses today's
  revised FRED data with BAA10Y standing in for the HY spread, and it does not
  validate the panel as a signal. The panel never feeds the score.

- The HYG 50-day rule was audited in `backtest_hyg_audit.py` (P2-021, exploratory,
  2007-2026, overlapping daily samples). 10%+ SPY drops within 3 months followed
  38% of Below days, 13% of Above days and 21% of all days, in both 2007-2015 and
  2016-2026. It adds to SPY's own trend: with SPY above its 50-day average, 36%
  with HYG below vs 12% with HYG above. Wider bands did not clearly improve it, so
  the rule stays unchanged. It is a risk flag, not a credit-stress measure (median
  HY spread 3.19 on Below days vs 2.96 on Above days since Oct 2023) and not a
  return signal (2016-2026 SPY averaged +4.8% over 3 months after Below days).

- The "Risk today" line is `scoring.risk_level`, replayed in `backtest_risk_line.py`
  with its rule and pass criteria committed before the first run. It counts three
  flags: SPY 20-day realized vol at or above 13.2%, SPY below its 50-day average,
  and HYG more than 0.2% below its 50-day average. Over 2007-2026, 10%+ SPY drops
  within 3 months followed 10% of Normal days, 22% of Elevated and 41% of High, and
  the order held in 2007-2015 and 2016-2026. It changed label about 23 times a year
  against about 165 for the score's raw bands. This is not out of sample, since the
  13.2% cutoff came from this history, and daily samples overlap. It describes
  risk; it has shown no return-timing edge.

- The "next session" range comes from `backtest_next_range.py`, with its pass
  criteria and choice rule committed before the first run. It compared two ways to
  state SPY's middle-half high-low range, fit on 2007-2015 and judged on 2016-2026:
  quartiles by risk level, and quartiles of range per VIX point. Both passed. The
  VIX method had 31% less error than one fixed range and the risk level 21% less, so
  the page shows VIX. Its middle half held 46% of 2016-2026 days, and it beat the
  fixed range in 11 of 11 years. Not fully blind: the risk-level quartiles had been
  viewed earlier the same day.
  Looked at after the result, so descriptive only: it runs low when VIX is 35 or more
  (48% of days moved further than the stated range, against an expected 25%), which
  is why the page adds a caution there, and a little high when VIX is under 13. It
  also ran low over the 39 graded days of November-December 2026 (44% moved further).
  It says how far SPY may move, never which way.

- Classic's Execution Window failed `backtest_execution_window.py`, whose rows,
  outcomes and pass criteria were committed before the first run. Its labels don't
  match their calculations (for example, "Breakouts working?" only counts sectors
  up on the day), so each row was tested against an outcome matching its label.
  0 of 5 rows passed over 2006-2026: gaps between on and off were -2.4 to +3.4
  points, and every 95% interval included zero. It added to the risk line in only
  1 of 3 risk levels. It tested sector ETFs and SPY, so it says nothing about
  breakouts in individual stocks. The panel was removed from Classic.

Keep this claim attached to the exact implementation in `backtest.py` and the
current scoring engine. If scoring rules or thresholds change, rerun and update
this document before strengthening any public claim.

## Reproduction Command

```bash
python3 backtest.py
```

Use this when the cached historical data in `.backtest_cache/` is acceptable.
To force a fresh Yahoo download:

```bash
python3 backtest.py --refresh
```

The script writes per-day results to `backtest_results.csv`, which is ignored by
git because it is generated output.

Then generate the committed human-readable evidence report:

```bash
python3 backtest_report.py
```

By default this reads `backtest_results.csv` and writes
`docs/backtest-report.md`. The report generator is offline and deterministic, so
it is safe to run in CI-style environments when the CSV already exists.

## Replay Design

The replay reconstructs each historical trading day after the warmup window:

- Downloads adjusted daily closes for the instruments used by the live engine.
- Aligns symbols to the SPY trading-day calendar.
- Rebuilds the quote/history inputs using only data through day T.
- Calls the real pillar functions in `scoring.py`.
- Applies the live pillar weights and the VIX / below-200d safety overrides.
- Measures SPY forward returns from day T close to T+1, T+5, and T+20.

The score is evaluated as a close-to-forward regime signal. It is not an
intraday execution simulation.

## Neutralized Inputs

Date-deterministic overlays are neutralized in the replay:

- FOMC proximity
- OpEx proximity
- Monthly seasonality

Those overlays use current-date logic and hand-maintained future calendars, so
they are intentionally excluded from the historical hypothesis test. The market
data pillars and safety overrides remain active.

**Model v6.1 (2026-07-12, P1-025..P1-028):** the live engine no longer scores
these overlays either — they are context-only in the UI. This aligns the live
composite exactly with the replayed one, so the published report validates the
live model without a rerun. Before v6.1 the overlays could drag the macro
pillar by up to −25 points (FOMC ≤1d −15, OpEx day −5, seasonal bias ±5),
i.e. at most −2.5 composite points at the 10% macro weight; a typical
FOMC-window day carried −0.3 to −0.8 composite points of drag.

## Metrics To Check

When validating a change, inspect at least:

- Information coefficient between score and 1d/5d/20d forward SPY returns.
- Forward 5-day return by decision band.
- Score decile monotonicity.
- Per-pillar information coefficient.
- Strategy performance versus constant same-exposure SPY.
- Strategy performance versus a no-pillar volatility-targeting baseline.
- Year-by-year strategy returns, exposure, and drawdown, especially weak market
  years.
- Bootstrap confidence intervals for IC, decision-band means, decile means, and
  the decile 1 minus decile 10 spread.
- Cost/slippage sensitivity across realistic bps assumptions.
- Bull versus bear regime split.
- Strategy test versus buy-and-hold, including exposure, Sharpe, and max
  drawdown.

Do not rely only on total return. A de-risking tool earns its keep by reducing
bad exposure, not by forecasting every profitable period.

## Known Limitations

- No trading costs, slippage, borrow costs, taxes, or execution delays.
- Uses SPY daily close-to-close returns, not intraday entries or stops.
- Uses Yahoo historical data and available ETF history; source revisions can
  change results.
- The symbol universe changes over time in the real world; the replay does not
  fully model survivorship or product availability issues.
- Calendar/event overlays are excluded from historical scoring.
- The scoring engine has correlated pillars, so the five bars should not be
  interpreted as five independent votes.
- Strategy results can be sensitive to the chosen rebalance cadence and
  threshold.

## Update Protocol

Update this document when any of these change:

- Pillar formulas or weights.
- Decision thresholds.
- Safety override caps.
- Backtest date range, warmup, horizons, or data source.
- README headline performance claims.

Recommended commit discipline:

1. Run the Python and JS test suites.
2. Run `python3 backtest.py`.
3. Run `python3 backtest_report.py`.
4. Compare headline metrics against the previous run.
5. Update README claims only when the new evidence still supports them.
