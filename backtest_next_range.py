#!/usr/bin/env python3
"""Which past range best describes SPY's next session? Frozen before the first run.

Question: the page wants to say "SPY usually moves between X% and Y% from high to
low next session", where half of past sessions fell inside. Two ways to pick X, Y:

  Level: the quartiles after past days at today's risk level (scoring.risk_level).
  VIX:   the quartiles of range divided by VIX, times today's VIX.

Outcome: (next high - next low) / today's close, in %. The same formula the
forecast log grades (range_size_pct).
Fit on 2007-2015, judged only on 2016 onward, against one fixed range for all days.
Error is quantile (pinball) loss averaged over the 25th, 50th and 75th percentiles.

A method passes only if all three hold on 2016 onward:
  1. Useful: error at least 5% below the fixed range's.
  2. Honest: its middle half holds 45-55% of all days, and 40-60% of the days at
     each risk level.
  3. Steady: error below the fixed range's in at least 9 of the 11 years.

Which to show: Level if it passes and its error is no more than 2% above VIX's.
Otherwise VIX if it passes. Otherwise neither, and the page shows no range.
The shown numbers are then refit on all days.

Known before freezing: on 2026-12-31 the level quartiles were viewed for the full
sample and both halves, so Level's result is partly expected. The VIX method, the
errors, the coverage and the yearly results had not been looked at.

  python3 backtest_next_range.py

Stdlib only. Network on first run (Yahoo, cached by backtest.py).
"""

import statistics as st

import backtest as b
import scoring

LEVELS = ("Normal", "Elevated", "High")
QUANTILES = (0.25, 0.5, 0.75)
SPLIT = "2016"


def quartiles(values):
    return st.quantiles(values, n=4)


def loss(actual, predicted):
    return st.mean(max(q * (actual - p), (q - 1) * (actual - p))
                   for q, p in zip(QUANTILES, predicted))


def load_rows():
    dates, al = b.align(b.load_all())
    spy, hyg, vix = al["SPY"], al["HYG"], al["^VIX"]
    high, low, close = al["__SPY_HIGH"], al["__SPY_LOW"], al["__SPY_CLOSE_RAW"]
    rows = []
    for i in range(b.WARMUP, len(dates) - 1):
        if not (hyg[i - 49] and vix[i] and close[i] and high[i + 1] and low[i + 1]):
            continue
        level = scoring.risk_level_from_closes(spy[i - 49:i + 1], hyg[i - 49:i + 1])["level"]
        if level:
            rows.append((dates[i], level, vix[i], (high[i + 1] - low[i + 1]) / close[i] * 100))
    return rows


def fit(rows):
    fixed = quartiles([r[3] for r in rows])
    by_level = {lv: quartiles([r[3] for r in rows if r[1] == lv]) for lv in LEVELS}
    per_vix = quartiles([r[3] / r[2] for r in rows])
    return {
        "Fixed": lambda r: fixed,
        "Level": lambda r: by_level[r[1]],
        "VIX": lambda r: [k * r[2] for k in per_vix],
    }, by_level, per_vix


def main():
    rows = load_rows()
    train = [r for r in rows if r[0] < SPLIT]
    test = [r for r in rows if r[0] >= SPLIT]
    print(f"Fit {len(train)} days from {train[0][0]}; judged on {len(test)} days, "
          f"{test[0][0]} to {test[-1][0]}\n")
    methods, _, _ = fit(train)
    years = sorted({r[0][:4] for r in test})

    def error(name, group):
        return st.mean(loss(r[3], methods[name](r)) for r in group)

    def inside(name, group):
        return st.mean(methods[name](r)[0] <= r[3] <= methods[name](r)[2] for r in group)

    passed, errors = {}, {name: error(name, test) for name in methods}
    for name in ("Fixed", "Level", "VIX"):
        cover = {lv: inside(name, [r for r in test if r[1] == lv]) for lv in LEVELS}
        overall = inside(name, test)
        better = sum(error(name, g) < error("Fixed", g)
                     for g in ([r for r in test if r[0][:4] == y] for y in years))
        print(f"{name:6} error {errors[name]:.4f} ({errors[name] / errors['Fixed'] - 1:+.1%} vs fixed), "
              f"inside {overall:.0%} (" + ", ".join(f"{lv} {cover[lv]:.0%}" for lv in LEVELS)
              + f"), better in {better} of {len(years)} years")
        if name == "Fixed":
            continue
        checks = (errors[name] <= 0.95 * errors["Fixed"],
                  0.45 <= overall <= 0.55 and all(0.40 <= c <= 0.60 for c in cover.values()),
                  better >= 9)
        passed[name] = all(checks)
        print("       " + ", ".join(f"{label} {'PASS' if ok else 'FAIL'}"
                                    for label, ok in zip(("useful", "honest", "steady"), checks)))

    show = ("Level" if passed["Level"] and errors["Level"] <= 1.02 * errors["VIX"]
            else "VIX" if passed["VIX"] else None)
    print(f"\nVERDICT: show {show or 'neither'}")

    _, by_level, per_vix = fit(rows)
    print(f"\nRefit on all {len(rows)} days:")
    for lv in LEVELS:
        print(f"  {lv:9}" + " / ".join(f"{x:.2f}%" for x in by_level[lv]))
    print("  Range per VIX point: " + " / ".join(f"{x:.4f}" for x in per_vix))


if __name__ == "__main__":
    main()
