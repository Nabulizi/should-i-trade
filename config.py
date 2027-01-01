"""
config.py — User-tunable settings for Before You Trade

Edit this file to adjust port, cache refresh rates, pillar weights, or
rate-limiting without touching any logic files.  All values here are
imported by server.py and scoring.py at startup.
"""

from __future__ import annotations

# ── Server ────────────────────────────────────────────────────────────────────

PORT: int = 8765
"""TCP port the HTTP server listens on.  Change here if 8765 is taken."""

HOST: str = "127.0.0.1"
"""Address a local server listens on: this computer only. To open the page from
   a phone on the same network, set HOST = "0.0.0.0" in config_local.py.
   Ignored in production, which always listens on every interface."""

DATA_DIR: str = ""
"""Folder for daily_history.json and the forecast log. Empty means next to the
   code. Point two checkouts at one folder (in config_local.py) so the server
   and the scheduled EOD job share a single log instead of keeping two."""

# ── Cache TTLs ────────────────────────────────────────────────────────────────

DASHBOARD_TTL: int = 60
"""Seconds between full market-data refreshes (one complete scoring cycle)."""

WATCHLIST_TTL: int = 300
"""Seconds between watchlist health recomputes."""

HISTORY_MAXLEN: int = 144
"""Maximum score snapshots kept in memory / history.json (~12 h at 5-min intervals)."""

# ── Rate Limiting (sliding-window, per-IP) ────────────────────────────────────

RATE_LIMIT_MAX: int = 30
"""Maximum API requests allowed per IP within RATE_LIMIT_WINDOW seconds."""

RATE_LIMIT_WINDOW: int = 60
"""Sliding-window duration in seconds for the rate limiter."""

# ── Pillar Weights ────────────────────────────────────────────────────────────
# Must sum to 1.0.  Adjusting weights shifts how much each market dimension
# influences the composite Market Quality Score.

PILLAR_WEIGHTS: dict[str, float] = {
    "volatility": 0.15,
    "trend":      0.30,
    "breadth":    0.25,
    "momentum":   0.20,
    "macro":      0.10,
}

# ── AI Synthesis (optional) ──────────────────────────────────────────────────

GEMINI_API_KEY: str = ""
"""Google Gemini API key for AI-powered Desk Head synthesis (free tier).
   Get a free key at https://aistudio.google.com  (1 500 req/day, no credit card).
   Leave empty to use the rule-based fallback — everything still works.

   ⚠ Do NOT paste your key here — this file is tracked by git.
   Set it via the GEMINI_API_KEY environment variable (takes priority),
   or create a git-ignored config_local.py next to this file containing:
       GEMINI_API_KEY = "your-key-here"
"""

# ── Circuit Breaker (data.py) ─────────────────────────────────────────────────

CB_FAILURE_THRESHOLD: int = 3
"""Consecutive fetch failures before a symbol's circuit opens."""

CB_RESET_SECS: int = 60
"""Seconds a circuit stays OPEN before transitioning to HALF-OPEN for a probe."""

# ── SSE ───────────────────────────────────────────────────────────────────────

SSE_KEEPALIVE_SECS: int = 30
"""How often the SSE stream sends a keepalive comment to prevent proxy timeouts."""

SSE_MAX_CLIENTS: int = 32
"""Maximum concurrent SSE connections; extra clients get HTTP 503. Each open
stream pins one server thread, so keep this bounded on small deployments."""

SSE_MAX_LIFETIME_SECS: int = 3600
"""Maximum lifetime of a single SSE connection. After this the stream closes
cleanly and the browser's EventSource reconnects, so threads stuck on dead
peers cannot accumulate."""

# ── Watchlist Scoring Thresholds ─────────────────────────────────────────────
# Used by watchlist.py to classify symbols as "near MA" or "extended".

WL_MA20_NEAR_PCT: float = 3.5
"""Symbol counts as 'near' its 20d MA when within this % distance."""

WL_MA50_NEAR_PCT: float = 4.0
"""Symbol counts as 'near' its 50d MA when within this % distance."""

WL_EXTENDED_RSI: float = 72
"""RSI(14) above this marks a symbol as extended."""

WL_EXTENDED_DIST: float = 0.08
"""Price more than this fraction above the 20d MA marks a symbol as extended."""

WL_MIN_HISTORY_BARS: int = 60
"""Minimum daily bars required before a watchlist symbol is trend-classified.
Below this it reads 'No Data' — with too few bars every MA is None, which
would misclassify a healthy new listing as 'below 20/50/200d'."""

# ── Vol-Target Exposure Dial ──────────────────────────────────────────────────
# See docs/backtest-report.md, Strategy Comparison: the no-pillar baseline that
# beat the Score>=55 rule on return, Sharpe, and max drawdown. VOL_TARGET_K was
# derived 2026-06-12 by re-running the full-sample bisection from
# backtest_stats.calibrate_vol_exposures against backtest_results.csv
# (2005-2026, matched to the rule's 62.6% average exposure). Units: PERCENT
# daily-return volatility (1.2 means 1.2%). Derivation snippet:
# docs/superpowers/plans/2026-06-12-vol-target-display.md
VOL_TARGET_K = 0.489724
VOL_TARGET_WINDOW = 20   # trading days of realized vol

# ── Daily Push Report & Day-over-Day Delta ───────────────────────────────────

DAILY_HISTORY_MAXLEN: int = 90
"""Trading-day close snapshots kept in daily_history.json (~4.5 months)."""

EOD_SNAPSHOT_TIME_ET: str = "17:30"
"""ET wall-clock time the end-of-day snapshot job runs (trading days only).
SPY's volume keeps filling in after the close: 2 of 13 records taken at 16:30
differed from the final trend score, 0 of 23 taken from 17:30 on (P3-022)."""

PUSH_TIME_ET: str = "09:00"
"""ET wall-clock time the morning push report is sent (trading days only)."""

PUSH_ONLY_ON_BAND_CHANGE: bool = True
"""When True (default since P1-029), the morning push is sent only if the
   posture band changed vs the previous close. Integer score wiggles are
   mostly noise (see SCORE_NOISE_DELTA_1D); a daily push on every wiggle
   trains reaction to noise. Set False for a push every trading morning."""

# ── Band Hysteresis & Noise Thresholds (P1-030/P1-031) ───────────────────────

BAND_HYSTERESIS_PTS: int = 3
"""A displayed band change only takes effect once the score clears the shared
   band boundary by this many points — prevents 54↔55 label churn between
   refreshes. Display-level stickiness only: the score itself is never
   modified, the payload reports the natural band alongside, and safety caps
   (VIX floors, SPY<200d) bypass hysteresis entirely."""

SCORE_NOISE_DELTA_1D: int = 14
"""Median absolute day-over-day change of the EOD composite in the 2005-2026
   replay (backtest_results.csv, 5,374 diffs; mean 15.9, p75 24). Derived
   2026-07-12. Day-over-day score deltas at or below this are typical noise;
   the push report labels them as such instead of presenting them as signal."""

DASHBOARD_URL: str = "http://localhost:8765"
"""Link shown in the push message footer."""

TELEGRAM_BOT_TOKEN: str = ""
"""Telegram bot token from @BotFather for the morning push report.
   ⚠ Do NOT paste it here — set it in config_local.py or the env var."""

TELEGRAM_CHAT_ID: str = ""
"""Telegram chat ID the report is sent to. Set in config_local.py or env."""

DISCORD_WEBHOOK_URL: str = ""
"""Discord channel webhook URL for the morning push report.
   ⚠ Do NOT paste it here — set it in config_local.py or the env var."""

# ── Local Overrides (git-ignored) ─────────────────────────────────────────────
# Put machine-specific secrets/settings (e.g. GEMINI_API_KEY) in a
# config_local.py next to this file. It is listed in .gitignore so a pasted
# API key can never be committed by accident.
try:
    from config_local import *  # type: ignore[import-not-found]  # noqa: F401,F403,E402
except ImportError:
    pass
