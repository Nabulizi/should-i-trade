"""test_scoring.py — Unit tests for the 5-pillar market scoring engine.

Each pillar function (score_volatility, score_trend, score_breadth,
score_momentum, score_macro) is a pure function of mock quotes + closes —
no network access needed.  All data-layer imports are stubbed out before
importing scoring so these tests run fully offline.

Run with:  python3 test_scoring.py
"""

from __future__ import annotations
import os
import sys
import types as _stdlib_types

# ── stub the data module so scoring.py imports cleanly without network calls ──
_data_stub = _stdlib_types.ModuleType("data")
# Keep in sync with scoring.py's `from data import (...)` — CI runs this file
# standalone, so a missing name here fails the import even when discovery
# order masks it locally.
for _fn in [
    "get_quote", "get_history", "get_ohlcv", "history_source", "et_now",
    "btc_quote", "btc_history",
    "market_state", "fomc_proximity", "econ_proximity",
    "fetch_fear_greed_stock", "fetch_fear_greed_crypto",
    "opex_proximity", "seasonality", "earnings_season", "fetch_futures_tape",
    "fetch_liquidity", "fetch_credit", "yf_last_bar_date", "yf_history_dated",
    "next_trading_day",
]:
    setattr(_data_stub, _fn, lambda *a, **kw: None)

# Install the stub ONLY for the duration of the scoring import, then restore
# whatever was there before. Permanently clobbering sys.modules["data"] breaks
# other test modules under `unittest discover` (e.g. test_data.py patches
# attributes like data.yf_quote that the stub doesn't have).
_orig_data_mod = sys.modules.get("data")
sys.modules["data"] = _data_stub

sys.path.insert(0, os.path.dirname(__file__))
import scoring  # noqa: E402  (must come after stub)

if _orig_data_mod is not None:
    sys.modules["data"] = _orig_data_mod
else:
    sys.modules.pop("data", None)  # scoring keeps its own refs to the stub

# ─── helpers ─────────────────────────────────────────────────────────────────

def q(px: float, chg: float = 0.5) -> dict:
    """Minimal mock quote dict mirroring the real yfinance payload keys."""
    return {"price": px, "changePct": chg}


def flat_closes(n: int = 252, val: float = 100.0) -> list[float]:
    """n identical closing prices — MAs == price, RSI ~50."""
    return [float(val)] * n


def trending_closes(n: int = 252, start: float = 100.0,
                    per_day: float = 0.3) -> list[float]:
    """Monotonically rising (per_day > 0) or falling (per_day < 0) closes."""
    return [round(start + per_day * i, 4) for i in range(n)]


_PASS = 0
_FAIL = 0


def ok(label: str, cond: bool) -> None:
    global _PASS, _FAIL
    if cond:
        print(f"  ✓ {label}")
        _PASS += 1
    else:
        print(f"  ✗ {label}")
        _FAIL += 1


def between(val, lo, hi) -> bool:
    return lo <= val <= hi


# ─── pillar 1: score_volatility ───────────────────────────────────────────────

def test_volatility() -> None:
    print("\n[score_volatility]")

    # Low VIX, calm flow → high score
    vix_history = flat_closes(252, 12.0)
    quotes_calm = {
        "^VIX":  q(12.0, -2.0),
        "TQQQ":  q(40.0,  3.0),
        "SQQQ":  q(10.0, -4.0),
        "UVXY":  q(5.0,  -6.0),
    }
    r = scoring.score_volatility(quotes_calm, vix_history)
    ok("Low VIX → score > 60",          r["score"] > 60)
    ok("Low VIX → vix_label == 'Low'",  r["details"]["vix_label"] == "Low")
    ok("reasons list is non-empty",     bool(r["reasons"]))

    # Extreme VIX, spiking → low score
    quotes_fear = {
        "^VIX":  q(38.0,  8.0),
        "TQQQ":  q(40.0, -5.0),
        "SQQQ":  q(10.0,  6.0),
        "UVXY":  q(5.0,  12.0),
    }
    r2 = scoring.score_volatility(quotes_fear, flat_closes(252, 38.0))
    ok("Extreme VIX, spiking → score < 40", r2["score"] < 40)

    # Missing VIX → neutral 50 fallback
    r_empty = scoring.score_volatility({}, [])
    ok("No VIX → score == 50 (neutral)", r_empty["score"] == 50)

    # VIX percentile: VIX=40 vs history of 12s → 100th percentile
    r_pct = scoring.score_volatility({"^VIX": q(40.0, 2.0)}, flat_closes(252, 12.0))
    ok("VIX 40 vs history of 12s → vix_pctile == 100",
       r_pct["details"]["vix_pctile"] == 100)

    # Only the last 252 bars count as "1 year", as in the replay (P1-050)
    r_win = scoring.score_volatility(
        {"^VIX": {"price": 20.0, "changePct": 0.0}}, [10.0] * 80 + [30.0] * 252)
    ok("VIX percentile ignores bars older than 252 days",
       r_win["details"]["vix_pctile"] == 0)

    # Short history (<20 points) → vix_pctile is None (not enough data)
    r_short = scoring.score_volatility({"^VIX": q(20.0)}, flat_closes(10, 20.0))
    ok("< 20 history points → vix_pctile is None",
       r_short["details"]["vix_pctile"] is None)

    # VIX term structure — backwardation (VIX > VIX3M by >5%)
    quotes_bw = {
        "^VIX":   q(28.0, 3.0),
        "^VIX3M": q(24.0, 1.0),
        "TQQQ": q(40, -2), "SQQQ": q(10, 2), "UVXY": q(5, 0),
    }
    r_bw = scoring.score_volatility(quotes_bw, flat_closes(252, 25.0))
    ok("VIX 28 / VIX3M 24 (1.167x) → Backwardation",
       r_bw["details"]["vix_term_label"] == "Backwardation")

    # VIX term structure — steep contango (VIX3M >> VIX)
    quotes_ct = {
        "^VIX":   q(15.0, -1.0),
        "^VIX3M": q(18.0,  0.5),
        "TQQQ": q(40, 2), "SQQQ": q(10, -2), "UVXY": q(5, -3),
    }
    r_ct = scoring.score_volatility(quotes_ct, flat_closes(252, 15.0))
    ok("VIX 15 / VIX3M 18 (0.833x) → Steep Contango",
       r_ct["details"]["vix_term_label"] == "Steep Contango")

    # VIX9D fear spike (VIX9D > VIX)
    quotes_9d = {
        "^VIX":  q(20.0, 0.5),
        "^VIX9D": q(23.0, 2.0),
        "TQQQ": q(40, -1), "SQQQ": q(10, 1), "UVXY": q(5, 3),
    }
    r_9d = scoring.score_volatility(quotes_9d, flat_closes(252, 20.0))
    ok("VIX9D > VIX → vix9d_label == 'Fear Spike'",
       r_9d["details"]["vix9d_label"] == "Fear Spike")

    # VIX9D calm (VIX9D < 90% of VIX)
    quotes_9d_calm = {
        "^VIX":  q(22.0, -0.5),
        "^VIX9D": q(18.0, -1.0),
        "TQQQ": q(40, 1), "SQQQ": q(10, -1), "UVXY": q(5, -2),
    }
    r_9d_c = scoring.score_volatility(quotes_9d_calm, flat_closes(252, 22.0))
    ok("VIX9D 18 / VIX 22 (0.818x) → vix9d_label == 'Calm'",
       r_9d_c["details"]["vix9d_label"] == "Calm")

    # SKEW context-aware interpretation — high SKEW with calm VIX = wall of worry (bullish)
    quotes_skew_calm = {
        "^VIX": q(17.0, 0.0), "^SKEW": q(152.0),  # VIX 17 < 19 = calm
        "TQQQ": q(40, 0.5), "SQQQ": q(10, -0.5), "UVXY": q(5, -1),
    }
    r_skew_calm = scoring.score_volatility(quotes_skew_calm, flat_closes(252, 17.0))
    ok("SKEW 152 + calm VIX → 'Cautious Optimism' (wall of worry, not bearish)",
       r_skew_calm["details"]["skew_label"] == "Cautious Optimism")
    ok("SKEW 152 + calm VIX → score NOT penalised (d >= 0)",
       r_skew_calm["score"] > scoring.score_volatility(
           {"^VIX": q(17.0, 0.0), "TQQQ": q(40, 0.5), "SQQQ": q(10, -0.5), "UVXY": q(5, -1)},
           flat_closes(252, 17.0))["score"] - 1)  # within 1 pt of no-SKEW score

    # SKEW 152 + elevated VIX → compound fear signal (bearish)
    quotes_skew_fear = {
        "^VIX": q(26.0, 2.0), "^SKEW": q(152.0),  # VIX 26 > 19 = elevated
        "TQQQ": q(40, -1), "SQQQ": q(10, 1), "UVXY": q(5, 3),
    }
    r_skew_fear = scoring.score_volatility(quotes_skew_fear, flat_closes(252, 26.0))
    ok("SKEW 152 + elevated VIX → 'Compound Fear'",
       r_skew_fear["details"]["skew_label"] == "Compound Fear")

    # SKEW 145 + calm VIX → cautious bulls (positive)
    quotes_skew_bulls = {
        "^VIX": q(16.0, -0.5), "^SKEW": q(145.0),
        "TQQQ": q(40, 0.5), "SQQQ": q(10, -0.5), "UVXY": q(5, -1),
    }
    r_skew_bulls = scoring.score_volatility(quotes_skew_bulls, flat_closes(252, 16.0))
    ok("SKEW 145 + calm VIX → 'Cautious Bulls'",
       r_skew_bulls["details"]["skew_label"] == "Cautious Bulls")

    # SKEW 145 + elevated VIX → elevated hedging (slight penalty)
    quotes_skew_hedge = {
        "^VIX": q(24.0, 1.5), "^SKEW": q(145.0),
        "TQQQ": q(40, -0.5), "SQQQ": q(10, 0.5), "UVXY": q(5, 2),
    }
    r_skew_hedge = scoring.score_volatility(quotes_skew_hedge, flat_closes(252, 24.0))
    ok("SKEW 145 + elevated VIX → 'Elevated Hedging'",
       r_skew_hedge["details"]["skew_label"] == "Elevated Hedging")

    # SKEW 110 → complacency (slight negative, not the old +4 bonus)
    quotes_skew_comp = {
        "^VIX": q(16.0, -0.5), "^SKEW": q(110.0),
        "TQQQ": q(40, 0.5), "SQQQ": q(10, -0.5), "UVXY": q(5, -1),
    }
    r_skew_comp = scoring.score_volatility(quotes_skew_comp, flat_closes(252, 16.0))
    ok("SKEW 110 → 'Complacent' (complacency risk)",
       r_skew_comp["details"]["skew_label"] == "Complacent")

    # Score-direction assertions — verify exact point deltas, not just labels
    _base17 = scoring.score_volatility(
        {"^VIX": q(17.0, 0.0), "TQQQ": q(40, 0.5), "SQQQ": q(10, -0.5), "UVXY": q(5, -1)},
        flat_closes(252, 17.0))["score"]
    ok("SKEW 152 + calm VIX adds exactly +2 pts", r_skew_calm["score"] == _base17 + 2)

    _base26 = scoring.score_volatility(
        {"^VIX": q(26.0, 2.0), "TQQQ": q(40, -1), "SQQQ": q(10, 1), "UVXY": q(5, 3)},
        flat_closes(252, 26.0))["score"]
    ok("SKEW 152 + elevated VIX deducts exactly -10 pts", r_skew_fear["score"] == _base26 - 10)

    _base16 = scoring.score_volatility(
        {"^VIX": q(16.0, -0.5), "TQQQ": q(40, 0.5), "SQQQ": q(10, -0.5), "UVXY": q(5, -1)},
        flat_closes(252, 16.0))["score"]
    ok("SKEW 145 + calm VIX adds exactly +3 pts", r_skew_bulls["score"] == _base16 + 3)

    _base24 = scoring.score_volatility(
        {"^VIX": q(24.0, 1.5), "TQQQ": q(40, -0.5), "SQQQ": q(10, 0.5), "UVXY": q(5, 2)},
        flat_closes(252, 24.0))["score"]
    ok("SKEW 145 + elevated VIX deducts exactly -5 pts", r_skew_hedge["score"] == _base24 - 5)

    ok("SKEW 110 complacency deducts exactly -3 pts", r_skew_comp["score"] == _base16 - 3)

    # SKEW boundary: VIX 18.9 (< 19 = calm) vs 19.0 (>= 19 = elevated)
    quotes_skew_b_calm = {
        "^VIX": q(18.9, 0.0), "^SKEW": q(155.0),
        "TQQQ": q(40, 0.5), "SQQQ": q(10, -0.5), "UVXY": q(5, -1),
    }
    r_skew_b_calm = scoring.score_volatility(quotes_skew_b_calm, flat_closes(252, 18.9))
    ok("SKEW 155 + VIX 18.9 (< 19) → 'Cautious Optimism' (calm boundary)",
       r_skew_b_calm["details"]["skew_label"] == "Cautious Optimism")

    quotes_skew_b_elev = {
        "^VIX": q(19.0, 0.1), "^SKEW": q(155.0),
        "TQQQ": q(40, -0.5), "SQQQ": q(10, 0.5), "UVXY": q(5, 1),
    }
    r_skew_b_elev = scoring.score_volatility(quotes_skew_b_elev, flat_closes(252, 19.0))
    ok("SKEW 155 + VIX 19.0 (>= 19) → 'Compound Fear' (elevated boundary)",
       r_skew_b_elev["details"]["skew_label"] == "Compound Fear")
    ok("SKEW boundary: calm side (+2) scores higher than elevated side (-10)",
       r_skew_b_calm["score"] > r_skew_b_elev["score"])

    # Score is always clamped 0–100
    ok("score clamped 0-100", between(r["score"], 0, 100))
    ok("score clamped 0-100 (fear case)", between(r2["score"], 0, 100))


# ─── pillar 2: score_trend ────────────────────────────────────────────────────

def test_trend() -> None:
    print("\n[score_trend]")

    # Rising closes → price well above 20d/50d/200d MA → Uptrend
    spy_up = trending_closes(252, start=100.0, per_day=0.5)   # ends ~225
    qqq_up = trending_closes(252, start=200.0, per_day=0.5)
    quotes_up = {"SPY": q(spy_up[-1], 0.8), "QQQ": q(qqq_up[-1], 0.9)}
    r_up = scoring.score_trend(quotes_up, spy_up, qqq_up)
    ok("Rising SPY above all MAs → regime == 'Uptrend'",
       r_up["details"]["regime"] == "Uptrend")
    ok("Uptrend → score > 70", r_up["score"] > 70)

    # Falling closes → price below all MAs → Downtrend
    spy_dn = trending_closes(252, start=300.0, per_day=-0.5)  # ends ~175
    qqq_dn = trending_closes(252, start=300.0, per_day=-0.5)
    quotes_dn = {"SPY": q(spy_dn[-1], -1.2), "QQQ": q(qqq_dn[-1], -1.1)}
    r_dn = scoring.score_trend(quotes_dn, spy_dn, qqq_dn)
    ok("Falling SPY below all MAs → regime == 'Downtrend'",
       r_dn["details"]["regime"] == "Downtrend")
    ok("Downtrend → score < 30", r_dn["score"] < 30)

    # Empty input → no crash, returns valid dict
    r_empty = scoring.score_trend({}, [], [])
    ok("Empty input → no crash", "score" in r_empty)
    ok("Empty input → score is int/float", isinstance(r_empty["score"], (int, float)))

    # Monotonically rising closes → RSI should be elevated (≥70)
    mono = trending_closes(252, 50.0, 1.0)
    quotes_ob = {"SPY": q(mono[-1], 0.5), "QQQ": q(mono[-1], 0.5)}
    r_ob = scoring.score_trend(quotes_ob, mono, mono)
    ok("Monotonically rising → RSI ≥ 70",
       (r_ob["details"]["rsi14"] or 0) >= 70)
    ok("Overbought RSI reduces score below perfect MA score",
       r_ob["score"] < 100)

    # details contains all expected keys
    expected_keys = {"regime", "regime_color", "above_20", "above_50", "above_200", "rsi14"}
    ok("details has all required keys", expected_keys.issubset(r_up["details"].keys()))

    # score always clamped
    ok("score clamped 0-100 (up)", between(r_up["score"], 0, 100))
    ok("score clamped 0-100 (down)", between(r_dn["score"], 0, 100))


# ─── pillar 3: score_breadth ──────────────────────────────────────────────────

def test_breadth() -> None:
    print("\n[score_breadth]")

    # All sectors positive, RSP in uptrend → strong breadth
    rsp_up = trending_closes(252, 80.0, 0.15)
    rsp_px = rsp_up[-1]
    quotes_broad = {"RSP": q(rsp_px, 1.0), "SPY": q(450.0, 0.8)}
    for sym in scoring.SECTOR_SYMBOLS + scoring.INDUSTRY_SYMBOLS:
        quotes_broad[sym] = q(100.0, 1.5)
    r_broad = scoring.score_breadth(quotes_broad, rsp_up)
    ok("All 11 sectors positive → sectors_positive == 11",
       r_broad["details"]["sectors_positive"] == 11)
    ok("Broad breadth → score ≥ 50", r_broad["score"] >= 50)
    ok("RSP above 50d → rsp_above_50 is True",
       r_broad["details"]["rsp_above_50"] is True)

    # All sectors negative, RSP in downtrend → poor breadth
    rsp_dn = trending_closes(252, 120.0, -0.3)
    rsp_px2 = rsp_dn[-1]
    quotes_narrow = {"RSP": q(rsp_px2, -1.0), "SPY": q(450.0, -0.5)}
    for sym in scoring.SECTOR_SYMBOLS + scoring.INDUSTRY_SYMBOLS:
        quotes_narrow[sym] = q(100.0, -1.5)
    r_narrow = scoring.score_breadth(quotes_narrow, rsp_dn)
    ok("All sectors negative → sectors_positive == 0",
       r_narrow["details"]["sectors_positive"] == 0)
    ok("Narrow breadth → score < 20", r_narrow["score"] < 20)

    # sector_histories: all sectors above 200d MA → pct == 100
    sector_hists = {s: trending_closes(252, 100.0, 0.2) for s in scoring.SECTOR_SYMBOLS}
    rsp_up2 = trending_closes(252, 80.0, 0.1)
    rsp_px3 = rsp_up2[-1]
    quotes_hist = {"RSP": q(rsp_px3, 0.5), "SPY": q(450.0, 0.3)}
    for sym in scoring.SECTOR_SYMBOLS + scoring.INDUSTRY_SYMBOLS:
        quotes_hist[sym] = q(100.0, 0.5)
    r_hist = scoring.score_breadth(quotes_hist, rsp_up2, sector_histories=sector_hists)
    ok("All rising sector histories → pct_sectors_above_200 == 100",
       r_hist["details"]["pct_sectors_above_200"] == 100)
    ok("100% above 200d → score > 60", r_hist["score"] > 60)

    # No sector quotes → still returns valid structure
    r_bare = scoring.score_breadth({"RSP": q(100, 0), "SPY": q(450, 0)},
                                   flat_closes(252, 100.0))
    ok("No sector quotes → valid dict", "score" in r_bare)

    # score clamped
    ok("score clamped 0-100", between(r_broad["score"], 0, 100))
    ok("score clamped 0-100 (narrow)", between(r_narrow["score"], 0, 100))


# ─── pillar 4: score_momentum ─────────────────────────────────────────────────

def test_momentum() -> None:
    print("\n[score_momentum]")

    # Risk-on: RSP > SPY, IWM leading, all growth sectors positive
    quotes_on = {
        "SPY": q(450.0,  0.5),
        "RSP": q(160.0,  1.2),   # RSP outperforms → broad rally
        "QQQ": q(400.0,  1.0),
        "IWM": q(200.0,  1.8),   # small caps leading → risk-on
        "HYG": q(80.0,   0.3),
    }
    for sym in scoring.SECTOR_SYMBOLS:
        quotes_on[sym] = q(100.0, 1.2)
    r_on = scoring.score_momentum(quotes_on)
    ok("Risk-on setup → score > 50",            r_on["score"] > 50)
    ok("RSP > SPY → rsp_outperforming is True", r_on["details"]["rsp_outperforming"] is True)

    # Risk-off: RSP < SPY, IWM lagging, growth negative
    quotes_off = {
        "SPY": q(450.0,  0.3),
        "RSP": q(160.0, -0.5),   # RSP lags → narrow market
        "QQQ": q(400.0, -0.2),
        "IWM": q(200.0, -1.5),   # small caps lagging → risk-off
        "HYG": q(80.0,  -0.8),
    }
    for sym in scoring.SECTOR_SYMBOLS:
        quotes_off[sym] = q(100.0, -0.5)
    r_off = scoring.score_momentum(quotes_off)
    ok("Risk-off setup → score < 50",             r_off["score"] < 50)
    ok("RSP < SPY → rsp_outperforming is False",  r_off["details"]["rsp_outperforming"] is False)

    # Returns all required keys
    ok("Returns score/details/reasons",
       all(k in r_on for k in ("score", "details", "reasons")))
    ok("score clamped 0-100", between(r_on["score"], 0, 100))
    ok("score clamped 0-100 (off)", between(r_off["score"], 0, 100))

    # Sector RS with sector_histories (cyclicals leading → +5)
    sector_hists = {s: trending_closes(252, 100.0, 0.2) for s in scoring.SECTOR_SYMBOLS}
    r_rs = scoring.score_momentum(quotes_on, sector_histories=sector_hists)
    ok("sector_histories provided → sector_rs list populated",
       isinstance(r_rs["details"]["sector_rs"], list))


# ─── pillar 5: score_macro ────────────────────────────────────────────────────

def test_macro() -> None:
    print("\n[score_macro]")

    fomc_far = {"days_until": 30, "date": "2026-06-17", "label": "30d to FOMC", "color": "green"}
    fomc_near = {"days_until": 1,  "date": "2026-05-20", "label": "FOMC Tomorrow", "color": "red"}

    # Bullish macro: yields falling, DXY weakening, FOMC far away
    tnx_falling = trending_closes(30, start=4.8, per_day=-0.02)   # trending down
    dxy_falling = trending_closes(30, start=107.0, per_day=-0.1)  # DXY weakening
    quotes_bull = {
        "^TNX":      q(4.2, -2.0),
        "DX-Y.NYB":  q(104.0, -0.5),
        "TLT":       q(95.0, 0.7),
        "HYG":       q(80.0, 0.4),
        "GLD":       q(190.0, 0.2),
        "SPY":       q(455.0, 0.6),
    }
    r_bull = scoring.score_macro(quotes_bull, tnx_falling, dxy_falling,
                                  btc_q=None, btc_closes=[],
                                  fomc=fomc_far)
    ok("Bullish macro → score ≥ 50", r_bull["score"] >= 50)
    ok("Returns score/details/reasons",
       all(k in r_bull for k in ("score", "details", "reasons")))

    # Bearish macro: yields spiking, DXY surging, FOMC tomorrow
    tnx_rising = trending_closes(30, start=4.0, per_day=0.05)
    dxy_rising  = trending_closes(30, start=103.0, per_day=0.1)
    quotes_bear = {
        "^TNX":      q(5.5, 3.0),
        "DX-Y.NYB":  q(110.0, 1.2),
        "TLT":       q(85.0, -0.6),
        "HYG":       q(75.0, -1.2),
        "GLD":       q(195.0, -0.2),
        "SPY":       q(440.0, -0.8),
    }
    r_bear = scoring.score_macro(quotes_bear, tnx_rising, dxy_rising,
                                  btc_q=None, btc_closes=[],
                                  fomc=fomc_near)
    ok("Bearish macro + FOMC tomorrow → score ≤ 55", r_bear["score"] <= 55)
    ok("FOMC in 1d → context-only FOMC reason present",
       any("FOMC" in reason and "context only" in reason for reason in r_bear["reasons"]))

    # v6.1 (P1-025..027): calendar overlays are context-only — identical
    # market inputs must score identically regardless of FOMC/OpEx/season.
    r_far  = scoring.score_macro(quotes_bear, tnx_rising, dxy_rising,
                                 btc_q=None, btc_closes=[], fomc=fomc_far)
    ok("v6.1: FOMC proximity does not move the macro score",
       r_bear["score"] == r_far["score"])
    r_opex = scoring.score_macro(quotes_bear, tnx_rising, dxy_rising,
                                 btc_q=None, btc_closes=[], fomc=fomc_far,
                                 opex={"days_until": 0, "kind": "Monthly OpEx"})
    ok("v6.1: OpEx day does not move the macro score",
       r_opex["score"] == r_far["score"])
    ok("v6.1: OpEx context reason present",
       any("OpEx" in reason and "context only" in reason for reason in r_opex["reasons"]))
    r_seas = scoring.score_macro(quotes_bear, tnx_rising, dxy_rising,
                                 btc_q=None, btc_closes=[], fomc=fomc_far,
                                 season={"score_adj": -5, "label": "September",
                                         "bias": "Historically weak", "color": "red"})
    ok("v6.1: seasonality does not move the macro score",
       r_seas["score"] == r_far["score"])

    # Yield curve: inverted (^IRX > ^TNX)
    quotes_inv = dict(quotes_bull)
    quotes_inv["^IRX"] = q(5.2)   # 3-month > 10-year → inversion
    r_inv = scoring.score_macro(quotes_inv, tnx_falling, dxy_falling,
                                 btc_q=None, btc_closes=[], fomc=fomc_far)
    ok("^IRX > ^TNX → yield curve inverted in reasons",
       any("Inverted" in r or "inversion" in r.lower() for r in r_inv["reasons"]))

    # BTC in full bull adds positive score contribution
    btc_up = trending_closes(252, 30000.0, 100.0)
    btc_q_bull = q(btc_up[-1], 2.5)
    r_btc = scoring.score_macro(quotes_bull, tnx_falling, dxy_falling,
                                 btc_q=btc_q_bull, btc_closes=btc_up,
                                 fomc=fomc_far)
    ok("BTC full bull → score ≥ r_bull without BTC", r_btc["score"] >= r_bull["score"])

    # Empty input → no crash
    r_empty = scoring.score_macro({}, [], [], btc_q=None, btc_closes=[], fomc={})
    ok("Empty input → no crash", "score" in r_empty)
    ok("Empty input → score clamped 0-100", between(r_empty["score"], 0, 100))


# ─── utilities & constants ───────────────────────────────────────────────────

def test_utilities() -> None:
    print("\n[utilities & decision_for_score]")
    ok("clamp(-10) == 0",    scoring.clamp(-10) == 0)
    ok("clamp(110) == 100",  scoring.clamp(110) == 100)
    ok("clamp(55) == 55",    scoring.clamp(55) == 55)
    ok("clamp(0) == 0",      scoring.clamp(0) == 0)
    ok("clamp(100) == 100",  scoring.clamp(100) == 100)

    decision, color, position = scoring.decision_for_score(90)
    ok("score 90 → 'RISK-ON'", decision == "RISK-ON")

    decision, color, position = scoring.decision_for_score(72)
    ok("score 72 → 'CONSTRUCTIVE'", decision == "CONSTRUCTIVE")

    decision, color, position = scoring.decision_for_score(56)
    ok("score 56 → 'SELECTIVE'", decision == "SELECTIVE")

    decision, color, position = scoring.decision_for_score(20)
    ok("score 20 → 'RISK-OFF'", decision == "RISK-OFF")

    ok("decision_for_score returns 3 values",
       len(scoring.decision_for_score(50)) == 3)


def test_constants() -> None:
    print("\n[named constants]")
    required = [
        "VIX_CALM", "VIX_MODERATE", "VIX_ELEVATED", "VIX_HIGH",
        "FLOW_NET_STRONG_BULL", "FLOW_NET_BULL", "FLOW_NET_MILD_BULL",
        "RSI_SEVERELY_OVERBOUGHT", "RSI_OVERBOUGHT", "RSI_OVERSOLD",
        "SKEW_EXTREME", "SKEW_ELEVATED",
    ]
    for name in required:
        ok(f"constant {name!r} exists", hasattr(scoring, name))

    # Sanity-check values are numeric and ordered
    ok("VIX_CALM < VIX_MODERATE < VIX_ELEVATED < VIX_HIGH",
       scoring.VIX_CALM < scoring.VIX_MODERATE
       < scoring.VIX_ELEVATED < scoring.VIX_HIGH)
    ok("RSI_OVERBOUGHT < RSI_SEVERELY_OVERBOUGHT",
       scoring.RSI_OVERBOUGHT < scoring.RSI_SEVERELY_OVERBOUGHT)


# ─── fix/skew-vix-intraday ───────────────────────────────────────────────────

def _make_pillars(vix_level: float = 20.0, above_200: bool = True) -> dict:
    """Build a minimal pillars dict for _apply_overrides testing."""
    return {
        "volatility": {"details": {"vix_level": vix_level}, "score": 70, "reasons": []},
        "trend":      {"details": {"above_200": above_200}, "score": 70, "reasons": []},
        "breadth":    {"score": 70, "details": {}, "reasons": []},
        "momentum":   {"score": 70, "details": {}, "reasons": []},
        "macro":      {"score": 70, "details": {}, "reasons": []},
    }


_DATA_QUALITY_OK = {"valid": True, "message": "OK"}


def test_vix_floor_graduated() -> None:
    print("\n[graduated VIX floor — _apply_overrides]")

    # VIX 37: reduce size, cap at 57 (SELECTIVE / moderate exposure)
    total, _, safety, _, decision, _, _ = scoring._apply_overrides(
        80, _make_pillars(vix_level=37.0), _DATA_QUALITY_OK)
    ok("VIX 37 → score capped at 57", total == 57)
    ok("VIX 37 → decision SELECTIVE (moderate exposure)", decision == "SELECTIVE")

    # VIX 45: defined-risk entries allowed, cap at 47 (DE-RISK not RISK-OFF)
    total, _, safety, reasons, decision, _, _ = scoring._apply_overrides(
        80, _make_pillars(vix_level=45.0), _DATA_QUALITY_OK)
    ok("VIX 45 → score capped at 47 (not 39)", total == 47)
    ok("VIX 45 → decision is DE-RISK (not RISK-OFF)", decision == "DE-RISK")
    ok("VIX 45 → override reason states the stress level",
       any("stress is very high" in r.lower() for r in reasons))

    # VIX 52: extreme crisis, cap at 39 (RISK-OFF)
    total, _, _, reasons, decision, _, _ = scoring._apply_overrides(
        80, _make_pillars(vix_level=52.0), _DATA_QUALITY_OK)
    ok("VIX 52 → score capped at 39", total == 39)
    ok("VIX 52 → decision RISK-OFF", decision == "RISK-OFF")

    # VIX 20: no VIX override triggered
    total, _, safety, reasons, _, _, _ = scoring._apply_overrides(
        75, _make_pillars(vix_level=20.0), _DATA_QUALITY_OK)
    ok("VIX 20 → no VIX override, score unchanged", total == 75)
    ok("VIX 20 → override_reasons empty (no VIX cap)", safety is None)

    # SPY below 200d still caps at 54 regardless of VIX
    total, _, safety, _, decision, _, _ = scoring._apply_overrides(
        80, _make_pillars(vix_level=20.0, above_200=False), _DATA_QUALITY_OK)
    ok("SPY below 200d → score capped at 54", total == 54)

    # Exact floor boundary values
    total, *_ = scoring._apply_overrides(80, _make_pillars(vix_level=35.0), _DATA_QUALITY_OK)
    ok("VIX exactly 35.0 → MODERATE floor triggers (capped at 57)", total == 57)
    total, *_ = scoring._apply_overrides(80, _make_pillars(vix_level=34.9), _DATA_QUALITY_OK)
    ok("VIX 34.9 → below MODERATE floor, no cap", total == 80)
    total, *_ = scoring._apply_overrides(80, _make_pillars(vix_level=40.0), _DATA_QUALITY_OK)
    ok("VIX exactly 40.0 → HIGH floor triggers (capped at 47)", total == 47)
    total, *_ = scoring._apply_overrides(80, _make_pillars(vix_level=39.9), _DATA_QUALITY_OK)
    ok("VIX 39.9 → still in MODERATE range (capped at 57)", total == 57)
    total, *_ = scoring._apply_overrides(80, _make_pillars(vix_level=50.0), _DATA_QUALITY_OK)
    ok("VIX exactly 50.0 → CRISIS floor triggers (capped at 39)", total == 39)
    total, *_ = scoring._apply_overrides(80, _make_pillars(vix_level=49.9), _DATA_QUALITY_OK)
    ok("VIX 49.9 → still in HIGH range (capped at 47)", total == 47)


def test_pillars_keep_yesterday_when_todays_bar_is_dropped() -> None:
    print("\n[_run_pillars — SPY bar dropped after the close]")
    from datetime import date
    from unittest.mock import patch
    hist = [100.0] * 200 + [90.0]                       # last bar: yesterday
    instruments = {"quotes": {"SPY": {"price": 80.0, "changePct": -11.0,
                                      "trade_date": date(2026, 12, 31)}},
                   "histories": {"SPY": hist}, "btc_closes": [], "btc_q": None,
                   "spy_ohlcv": None, "fomc": {}, "opex": None, "season": None,
                   "spy_last_bar_date": date(2026, 12, 30)}
    with patch.object(scoring, "score_trend", wraps=scoring.score_trend) as spy:
        scoring._run_pillars(instruments)
    ok("yesterday's close kept, today's appended", spy.call_args[0][1][-2:] == [90.0, 80.0])


def test_cap_message_is_true_below_the_cap() -> None:
    print("\n[_apply_overrides — cap wording]")
    pillars = {"volatility": {"details": {"vix_level": 17}},
               "trend": {"details": {"above_200": False}}}
    total, _, cap, reasons, *_ = scoring._apply_overrides(24, pillars, {"valid": True})
    ok("a score of 24 is untouched", total == 24 and cap == 54)
    ok("message doesn't claim the score was capped", "capped" not in reasons[0])


def test_splice_live() -> None:
    print("\n[_splice_live — intraday bar splice]")

    closes = [100.0, 101.0, 102.0, 103.0]

    # Normal splice: last bar replaced
    result = scoring._splice_live(closes, 105.5)
    ok("_splice_live replaces last bar with live price", result[-1] == 105.5)
    ok("_splice_live keeps earlier bars unchanged", result[:-1] == closes[:-1])
    ok("_splice_live returns new list (original not mutated)", result is not closes)
    ok("_splice_live length unchanged", len(result) == len(closes))

    # None live price: returns original list unchanged
    result_none = scoring._splice_live(closes, None)
    ok("_splice_live with None live price → original list returned", result_none is closes)

    # Empty history: returns empty list unchanged
    result_empty = scoring._splice_live([], 105.5)
    ok("_splice_live with empty history → returns empty list", result_empty == [])

    # Single-element list
    result_one = scoring._splice_live([99.0], 100.5)
    ok("_splice_live single-element list → [live_price]", result_one == [100.5])


def _make_instruments(spy_live: float | None = None) -> dict:
    """Minimal instruments dict for _run_pillars() integration tests.

    Uses a trending SPY history (200→401) so the default live price is above
    all MAs (strict >), making trend scoring non-trivial.
    """
    spy_hist = trending_closes(252, start=200.0, per_day=0.8)  # ends near 401
    live_price = spy_live if spy_live is not None else spy_hist[-1]
    spy_chg_pct = (live_price / spy_hist[-1] - 1) * 100
    sector_quotes = {s: q(50.0, 0.0) for s in scoring.SECTOR_SYMBOLS}
    sector_hist   = {s: flat_closes(252, 50.0) for s in scoring.SECTOR_SYMBOLS}
    return {
        "quotes": {
            "SPY":       q(live_price, spy_chg_pct),
            "QQQ":       q(320.0, 0.0),
            "^VIX":      q(18.0, 0.0),
            "RSP":       q(150.0, 0.0),
            "^TNX":      q(4.3, 0.0),
            "DX-Y.NYB":  q(104.0, 0.0),
            "HYG":       q(79.0, 0.0),
            **sector_quotes,
        },
        "histories": {
            "SPY":       spy_hist,
            "QQQ":       flat_closes(252, 320.0),
            "^VIX":      flat_closes(252, 18.0),
            "RSP":       flat_closes(252, 150.0),
            "^TNX":      flat_closes(252, 4.3),
            "DX-Y.NYB":  flat_closes(252, 104.0),
            "HYG":       flat_closes(252, 79.0),
            **sector_hist,
        },
        "spy_ohlcv": None,
        "btc_q":     None,
        "btc_closes": [],
        "fomc":      {},
        "opex":      {},
        "season":    {},
    }


def test_run_pillars_splice_wiring() -> None:
    print("\n[_run_pillars — live splice wiring]")

    # Baseline: live SPY at end of trending history (above all MAs)
    r_matched = scoring._run_pillars(_make_instruments())
    ok("_run_pillars returns all 5 pillars",
       set(r_matched) == {"volatility", "trend", "breadth", "momentum", "macro"})

    # Live SPY crashes 40% below history → splice makes MA200 aware of drop
    # spy_px (240) << ma200 (~399 with spliced close) → above_200 = False → lower trend
    r_dropped = scoring._run_pillars(_make_instruments(spy_live=240.0))
    ok("_run_pillars: live SPY crash spliced into history lowers trend score",
       r_dropped["trend"]["score"] < r_matched["trend"]["score"])

    # BTC wiring: btc_q flows through btc_hist into score_macro reasons
    instr_btc_bull = {**_make_instruments(),
                      "btc_q": q(95_000.0, 3.0),
                      "btc_closes": flat_closes(252, 80_000.0)}
    r_btc_bull = scoring._run_pillars(instr_btc_bull)
    ok("_run_pillars: btc_q wired to macro — BTC label appears in macro reasons",
       any("BTC" in reason for reason in r_btc_bull["macro"]["reasons"]))

    # BTC crash (live far below history) scores macro lower than BTC bull
    instr_btc_crash = {**_make_instruments(),
                       "btc_q": q(30_000.0, -20.0),
                       "btc_closes": flat_closes(252, 80_000.0)}
    r_btc_crash = scoring._run_pillars(instr_btc_crash)
    ok("_run_pillars: BTC crash macro score < BTC bull macro score",
       r_btc_crash["macro"]["score"] < r_btc_bull["macro"]["score"])


def test_hyg_50d_wording() -> None:
    """The label states the observation (price vs 50d); the points are unchanged."""
    print("\n[HYG vs 50d — wording and points]")

    def _macro(px):
        return scoring.score_macro({"HYG": q(px, 0.0)}, [], [], None, [], {},
                                   hyg_closes=flat_closes(60, 100.0))

    above, near, below = _macro(101.0), _macro(100.0), _macro(99.0)
    ok("Above 50d label", above["details"]["hyg_label"] == "Above 50d")
    ok("Near 50d keeps its label", near["details"]["hyg_label"] == "Neutral")
    ok("Below 50d label", below["details"]["hyg_label"] == "Below 50d")
    ok("Above 50d still adds 8 points", above["score"] - near["score"] == 8)
    ok("Below 50d still removes 10 points", below["score"] - near["score"] == -10)
    ok("Below 50d reason does not claim credit stress",
       not any("stress" in r.lower() or "risk-off" in r.lower() for r in below["reasons"]))
    ok("Above 50d reason does not claim healthy credit",
       not any("healthy" in r.lower() for r in above["reasons"]))
    ok("Reason still names HYG vs 50d", any("HYG below 50d" in r for r in below["reasons"]))


def test_hyg_lqd_spread() -> None:
    print("\n[HYG-LQD spread — score_macro]")

    def _macro_with_credit(hyg_closes, lqd_closes, hyg_chg=0.0, lqd_chg=0.0):
        quotes = {
            "^TNX": q(4.3, 0.0), "DX-Y.NYB": q(103.0, 0.0),
            "HYG": q(76.0, hyg_chg), "LQD": q(110.0, lqd_chg),
        }
        return scoring.score_macro(quotes, flat_closes(60, 4.3), flat_closes(60, 103.0),
                                   btc_q=None, btc_closes=[], fomc={},
                                   hyg_closes=hyg_closes, lqd_closes=lqd_closes)

    # No credit data → N/A label, no crash (no HYG/LQD quotes present)
    r_no = scoring.score_macro({}, flat_closes(60, 4.3), flat_closes(60, 103.0),
                                btc_q=None, btc_closes=[], fomc={})
    ok("No HYG/LQD quotes → hyg_lqd_label == 'N/A'",
       r_no["details"]["hyg_lqd_label"] == "N/A")

    # Structural stress: HYG 20d return trails LQD by >2% + HYG down more today
    # closes[-21] is the "20 days ago" price — index 1 in a 22-item list
    hyg_stress = flat_closes(22, 76.0)
    hyg_stress[1] = 80.0        # 20d ago: 80 → today: 76 = -5%
    lqd_stable = flat_closes(22, 110.0)  # LQD flat
    r_stress = _macro_with_credit(hyg_stress, lqd_stable, hyg_chg=-0.5, lqd_chg=0.0)
    ok("Structural + intraday stress → 'Credit Stress' (-12)",
       r_stress["details"]["hyg_lqd_label"] == "Credit Stress")
    ok("Credit stress adds negative reasons",
       any("HYG-LQD" in r for r in r_stress["reasons"]))

    # Intraday stress only (today HYG -0.4% vs LQD +0.1%)
    r_intra = _macro_with_credit(flat_closes(22, 76.0), flat_closes(22, 110.0),
                                  hyg_chg=-0.4, lqd_chg=0.1)
    ok("Intraday spread widening → 'Spread Widening' (-5)",
       r_intra["details"]["hyg_lqd_label"] == "Spread Widening")

    # Intraday risk-on only (no structural data, HYG +0.4% vs LQD +0.0%)
    r_intra_riskon = _macro_with_credit(flat_closes(22, 76.0), flat_closes(22, 110.0),
                                         hyg_chg=0.4, lqd_chg=0.0)
    ok("Intraday risk-on spread → 'Intraday Risk-On' (+3)",
       r_intra_riskon["details"]["hyg_lqd_label"] == "Intraday Risk-On")

    # Zero price in 20d lookback → no ZeroDivisionError, graceful None
    hyg_zero = flat_closes(22, 76.0)
    hyg_zero[1] = 0.0   # closes[-21] = 0 → should not crash
    lqd_zero = flat_closes(22, 110.0)
    r_zero = _macro_with_credit(hyg_zero, lqd_zero, hyg_chg=0.1, lqd_chg=0.0)
    ok("Zero price in 20d lookback → no crash, 20d_spread is None",
       r_zero["details"]["hyg_lqd_20d_spread"] is None)
    hyg_bull = flat_closes(22, 76.0)
    hyg_bull[1] = 72.0         # 20d ago: 72 → today: 76 = +5.6%
    lqd_flat2 = flat_closes(22, 110.0)
    r_riskon = _macro_with_credit(hyg_bull, lqd_flat2, hyg_chg=0.1, lqd_chg=0.0)
    ok("Structural risk-on → 'Credit Risk-On' (+5)",
       r_riskon["details"]["hyg_lqd_label"] == "Credit Risk-On")


def test_day_streak() -> None:
    print("\n[_day_streak — SPY consecutive day streak]")

    # 4 consecutive up days
    ok("4 up days → days=4, direction='up'",
       scoring._day_streak([100, 101, 102, 103, 104]) == {"days": 4, "direction": "up"})

    # 3 consecutive down days
    ok("3 down days → days=3, direction='down'",
       scoring._day_streak([105, 104, 103, 102]) == {"days": 3, "direction": "down"})

    # Streak broken — only last 2 up after a down
    ok("streak broken → only tail counted",
       scoring._day_streak([100, 99, 100, 101]) == {"days": 2, "direction": "up"})

    # Single up day
    ok("1 up day → days=1, direction='up'",
       scoring._day_streak([99, 100]) == {"days": 1, "direction": "up"})

    # Flat (equal close) → flat
    ok("flat close → direction='flat'",
       scoring._day_streak([100, 100])["direction"] == "flat")

    # Too short
    ok("single element → days=0",
       scoring._day_streak([100])["days"] == 0)

    # Empty
    ok("empty → days=0",
       scoring._day_streak([])["days"] == 0)


def test_claim_hygiene() -> None:
    """Bans performance claims that docs/backtest-report.md falsified."""
    print("\nClaim hygiene:")
    banned = [
        "low-drawdown regime",
        "drawdown timer",
        "drawdown/exposure timer",
        "drawdown risk elevated",
        "validated engagement line",
        "STRONG YES",
    ]
    root = os.path.dirname(os.path.abspath(__file__))
    surfaces = [
        "scoring.py",
        "README.md",
        os.path.join("docs", "backtest-methodology.md"),
        "CLAUDE.md",
        os.path.join("static", "app.js"),
        "should-i-trade-v6.html",
    ]
    for rel in surfaces:
        with open(os.path.join(root, rel), encoding="utf-8") as f:
            text = f.read()
        for phrase in banned:
            ok(f"{rel}: no {phrase!r}", phrase not in text)
    for band in scoring.DECISION_BANDS:
        ok(f"{band['decision']} action non-empty", bool(band["action"]))
        ok(f"{band['decision']} action fits badge (<90 chars)",
           len(band["action"]) < 90)


def test_partial_day_volume() -> None:
    """During the session today's bar holds only part of a day's volume, so it
    is shown but not scored until the close."""
    print("\n[score_trend — partial-day volume]")
    closes = trending_closes(252, start=100.0, per_day=0.1)
    quotes_dn = {"SPY": q(closes[-1], -0.6), "QQQ": q(300.0, -2.0)}
    quotes_up = {"SPY": q(closes[-1], 0.8), "QQQ": q(300.0, 1.0)}

    def ohlcv(today_vol: float) -> dict:
        return {"closes": closes, "volumes": [100.0] * 20 + [today_vol],
                "highs": [], "lows": []}

    low_full = scoring.score_trend(quotes_dn, closes, closes, ohlcv(50.0))
    low_part = scoring.score_trend(quotes_dn, closes, closes, ohlcv(50.0), True)
    ok("Complete day: 0.5x volume still scores low conviction",
       any("low conviction" in r for r in low_full["reasons"]))
    ok("Partial day: 0.5x volume is not called low conviction",
       not any("low conviction" in r for r in low_part["reasons"]))
    ok("Partial day: label says the day is in progress",
       low_part["details"]["vol_label"] == "Day in progress")
    ok("Partial day: the -3 low-volume points are not applied",
       low_part["score"] - low_full["score"] == 3)

    high_full = scoring.score_trend(quotes_up, closes, closes, ohlcv(200.0))
    high_part = scoring.score_trend(quotes_up, closes, closes, ohlcv(200.0), True)
    ok("Partial day: the +8 high-volume points are not applied either",
       high_full["score"] - high_part["score"] == 8)
    ok("Partial day: the ratio is still shown",
       high_part["details"]["vol_ratio"] == 2.0)

    def run(state: str) -> dict:
        instr = {**_make_instruments(), "spy_ohlcv": ohlcv(50.0),
                 "mstate": {"state": state}}
        return scoring._run_pillars(instr)["trend"]
    ok("_run_pillars: open session treats volume as a partial day",
       run("open")["details"]["vol_label"] == "Day in progress")
    ok("_run_pillars: after the close volume is scored as before",
       run("afterhours")["details"]["vol_label"] != "Day in progress")


def test_vix_term_mild_backwardation() -> None:
    """VIX above VIX3M is never called contango; the points stay unchanged."""
    print("\n[VIX term structure — mild backwardation wording]")
    base = {"TQQQ": q(40, 0), "SQQQ": q(10, 0), "UVXY": q(5, 0)}
    hist = flat_closes(252, 26.0)
    mild = scoring.score_volatility(
        {**base, "^VIX": q(26.0, 0.0), "^VIX3M": q(25.1, 0.0)}, hist)
    cont = scoring.score_volatility(
        {**base, "^VIX": q(26.0, 0.0), "^VIX3M": q(27.4, 0.0)}, hist)
    ok("VIX/VIX3M 1.04x → Mild Backwardation",
       mild["details"]["vix_term_label"] == "Mild Backwardation")
    ok("VIX/VIX3M 1.04x reason does not say contango",
       not any("contango" in r.lower() for r in mild["reasons"]))
    ok("VIX/VIX3M 0.95x stays Contango",
       cont["details"]["vix_term_label"] == "Contango")
    ok("Mild backwardation scores the same as contango (points unchanged)",
       mild["score"] == cont["score"])


def test_vol_target_exposure() -> None:
    """Evidence-backed vol-target dial: clamp(k / realized vol, 0..100%)."""
    print("\nVol-target exposure dial:")
    import statistics

    # 21 closes producing exactly alternating +1% / -1% daily returns.
    closes = [100.0]
    for i in range(20):
        closes.append(closes[-1] * (1.01 if i % 2 == 0 else 0.99))
    rets = [(closes[i] / closes[i - 1] - 1) * 100 for i in range(1, 21)]
    expected_vol = statistics.stdev(rets)
    out = scoring.vol_target_exposure(closes)
    ok("returns dict for 21 closes", out is not None)
    expected_exp = min(100.0, max(0.0, 100.0 * scoring.VOL_TARGET_K / expected_vol))
    ok("exposure matches hand computation",
       abs(out["exposure_pct"] - round(expected_exp, 1)) < 1e-9)
    ok("realized vol matches hand computation",
       abs(out["realized_vol_pct"] - round(expected_vol, 2)) < 1e-9)

    # Calm-but-nonzero vol clamps at 100%.
    calm = [100.0]
    for i in range(20):
        calm.append(calm[-1] * (1.0003 if i % 2 == 0 else 0.9999))
    calm_out = scoring.vol_target_exposure(calm)
    ok("calm tape clamps at 100%", calm_out is not None and calm_out["exposure_pct"] == 100.0)

    ok("insufficient history -> None", scoring.vol_target_exposure([100.0] * 20) is None)
    ok("zero vol (constant closes) -> None", scoring.vol_target_exposure([100.0] * 21) is None)
    ok("empty input -> None", scoring.vol_target_exposure([]) is None)


# ─── runner ──────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    test_volatility()
    test_trend()
    test_breadth()
    test_momentum()
    test_macro()
    test_utilities()
    test_constants()
    test_vix_floor_graduated()
    test_pillars_keep_yesterday_when_todays_bar_is_dropped()
    test_cap_message_is_true_below_the_cap()
    test_splice_live()
    test_run_pillars_splice_wiring()
    test_hyg_50d_wording()
    test_hyg_lqd_spread()
    test_day_streak()
    test_claim_hygiene()
    test_vol_target_exposure()
    test_partial_day_volume()
    test_vix_term_mild_backwardation()

    total = _PASS + _FAIL
    print(f"\n{'=' * 55}")
    print(f"Results: {_PASS}/{total} passed", end="")
    if _FAIL:
        print(f",  {_FAIL} FAILED  ←  see ✗ above")
    else:
        print("  ✓  ALL PASS")
    sys.exit(0 if _FAIL == 0 else 1)
