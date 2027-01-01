"""
data.py — Market data fetchers with fallbacks.

Sources (in order of preference per symbol):
  ^VIX:              CBOE official CSV            →  Yahoo  →  Stooq
  ^TNX:              US Treasury official CSV      →  Yahoo  →  Stooq
  Equity/ETF/Index:  Yahoo Finance v8              →  Stooq CSV
  Bitcoin:           Yahoo Finance  →  CoinGecko   →  Binance public
  Liquidity context: FRED public CSV (St. Louis Fed)

^VIX and ^TNX history comes from their canonical publishers (CBOE and
US Treasury). Quotes remain Yahoo → Stooq for intraday freshness.
No API key required for any source. Thread-safe cache.
"""

from __future__ import annotations
import csv, io, json, logging, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeoutError
from datetime import date, datetime, timedelta, timezone
from urllib.request import Request, urlopen

from config import CB_FAILURE_THRESHOLD, CB_RESET_SECS

logger = logging.getLogger(__name__)

# Maximum seconds to wait for all parallel fetch futures before giving up.
_PARALLEL_TIMEOUT = 30

# ─── cache ────────────────────────────────────────────────────────────────
_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_LOCK = threading.Lock()
_UA = "Mozilla/5.0 (compatible; ShouldITrade/6.0)"

# ─── circuit breaker ──────────────────────────────────────────────────────
# Per-symbol failure tracking. Opens after CB_FAILURE_THRESHOLD consecutive
# failures and half-opens after CB_RESET_SECS to allow a single probe.
_CB: dict[str, dict] = {}  # {symbol: {"failures": int, "opened_at": float|None}}
_CB_LOCK = threading.Lock()


def _cb_allow(symbol: str) -> bool:
    """Return True if the circuit is CLOSED or HALF-OPEN (probe allowed)."""
    with _CB_LOCK:
        state = _CB.get(symbol)
        if not state or state["opened_at"] is None:
            return True  # CLOSED
        # OPEN — check whether reset period has elapsed
        if time.time() - state["opened_at"] >= CB_RESET_SECS:
            # Transition to HALF-OPEN: clear opened_at so next failure re-opens
            state["opened_at"] = None
            return True
        return False  # still OPEN


def _cb_success(symbol: str) -> None:
    with _CB_LOCK:
        _CB[symbol] = {"failures": 0, "opened_at": None}


def _cb_failure(symbol: str) -> None:
    with _CB_LOCK:
        state = _CB.setdefault(symbol, {"failures": 0, "opened_at": None})
        state["failures"] += 1
        if state["failures"] >= CB_FAILURE_THRESHOLD and state["opened_at"] is None:
            state["opened_at"] = time.time()
            logger.warning("Circuit breaker OPENED for %s after %d failures",
                           symbol, state["failures"])


def fetch_url(url: str, timeout: int = 15, cache_secs: int = 30,
              headers: dict | None = None) -> str:
    """GET a URL with a thread-safe in-memory cache."""
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(url)
        if hit and now - hit[0] < cache_secs:
            return hit[1]

    req = Request(url, headers=headers or {})
    if not req.has_header("User-agent"):
        req.add_header("User-Agent", _UA)
    req.add_header("Accept", "application/json, text/csv, */*")
    with urlopen(req, timeout=timeout) as r:
        body = r.read().decode("utf-8", errors="replace")

    with _CACHE_LOCK:
        _CACHE[url] = (now, body)
    return body


# ─── yahoo finance ─────────────────────────────────────────────────────────
def _yf_sym(symbol: str) -> str:
    if symbol == "VIX":
        return "%5EVIX"
    return symbol.replace("^", "%5E")


def yf_quote(symbol: str) -> dict | None:
    """Fetch latest quote from Yahoo v8 chart. Returns None on failure."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{_yf_sym(symbol)}"
           f"?interval=1d&range=1d&includePrePost=false")
    try:
        data = json.loads(fetch_url(url, cache_secs=60))
        meta = data["chart"]["result"][0]["meta"]
        price = meta.get("regularMarketPrice") or meta.get("previousClose")
        prev = meta.get("chartPreviousClose") or meta.get("previousClose") or price
        if price is None or prev is None:
            return None
        change = price - prev
        trade_ts = meta.get("regularMarketTime")
        trade_date = (datetime.fromtimestamp(trade_ts, tz=timezone.utc).date()
                      if trade_ts else None)
        return {
            "price":      round(price, 4),
            "prevClose":  round(prev, 4),
            "change1d":   round(change, 4),
            "changePct":  round(change / prev * 100, 4) if prev else 0.0,
            "source":     "yahoo",
            "trade_date": trade_date,
        }
    except Exception:
        return None


def yf_last_bar_date(symbol: str, days: int = 220) -> date | None:
    """Return the date of the most recent bar in Yahoo daily history.

    Uses the same URL and cache as yf_history — no extra network request.
    Returns None if timestamps are unavailable.
    """
    period = "1y" if days <= 252 else "2y"
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{_yf_sym(symbol)}"
           f"?interval=1d&range={period}&includePrePost=false")
    try:
        data = json.loads(fetch_url(url, cache_secs=300))
        timestamps = data["chart"]["result"][0].get("timestamp", [])
        if timestamps:
            return datetime.fromtimestamp(timestamps[-1], tz=timezone.utc).date()
    except Exception:
        pass
    return None


def yf_history(symbol: str, days: int = 220) -> list[float]:
    """Fetch daily *adjusted* closes from Yahoo. Returns [] on failure.

    Adjusted close back-corrects for splits and dividends, so MA stacks, RSI,
    MACD and the 200d line aren't distorted by ex-dividend gaps (this matches
    the methodology validated in the walk-forward backtest). Falls back to the
    raw close per-bar when adjclose is missing for a given day.
    """
    period = "1y" if days <= 252 else "2y"
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{_yf_sym(symbol)}"
           f"?interval=1d&range={period}&includePrePost=false")
    try:
        result = json.loads(fetch_url(url, cache_secs=300))["chart"]["result"][0]
        closes = result["indicators"]["quote"][0].get("close", [])
        adj = (result["indicators"].get("adjclose") or [{}])[0].get("adjclose", [])
        merged = []
        for i, raw in enumerate(closes):
            a = adj[i] if i < len(adj) else None
            v = a if a is not None else raw
            if v is not None:
                merged.append(v)
        return merged
    except Exception:
        return []


def yf_history_dated(symbol: str, days: int = 220) -> list[tuple[date, float]]:
    """yf_history with each close's date (same URL — cache hit). [] on failure."""
    period = "1y" if days <= 252 else "2y"
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{_yf_sym(symbol)}"
           f"?interval=1d&range={period}&includePrePost=false")
    try:
        result = json.loads(fetch_url(url, cache_secs=300))["chart"]["result"][0]
        raw = result["indicators"]["quote"][0]["close"]
        adj = (result["indicators"].get("adjclose") or [{}])[0].get("adjclose") or raw
        return [(datetime.fromtimestamp(t, tz=timezone.utc).date(), r if a is None else a)
                for t, r, a in zip(result["timestamp"], raw, adj)
                if a is not None or r is not None]
    except Exception:
        return []


def yf_ohlcv(symbol: str, days: int = 220) -> dict:
    """Fetch daily OHLCV from Yahoo (same URL as yf_history — cache hit).
    Returns {closes, volumes, highs, lows} as aligned lists, empty on failure."""
    period = "1y" if days <= 252 else "2y"
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{_yf_sym(symbol)}"
           f"?interval=1d&range={period}&includePrePost=false")
    empty = {"closes": [], "volumes": [], "highs": [], "lows": []}
    try:
        q = json.loads(fetch_url(url, cache_secs=300))["chart"]["result"][0]["indicators"]["quote"][0]
        rows = [
            (c, v, h, l)
            for c, v, h, l in zip(
                q.get("close",  []), q.get("volume", []),
                q.get("high",   []), q.get("low",    []))
            if all(x is not None for x in (c, v, h, l))
        ]
        if not rows:
            return empty
        closes, volumes, highs, lows = zip(*rows)
        return {"closes": list(closes), "volumes": list(volumes),
                "highs":  list(highs),  "lows":    list(lows)}
    except Exception:
        return empty


def yf_ohlc_dated(symbol: str, days: int = 220) -> list[dict]:
    """Daily OHLC bars with ISO dates (oldest-first). Used by the prospective
    forecast log to grade next-session outcomes against predeclared formulas
    (docs/prospective-log.md). Raw unadjusted O/H/L/C — matching how the
    outcome definitions are declared. Returns [] on failure."""
    period = "1y" if days <= 252 else "2y"
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{_yf_sym(symbol)}"
           f"?interval=1d&range={period}&includePrePost=false")
    try:
        result = json.loads(fetch_url(url, cache_secs=300))["chart"]["result"][0]
        ts = result.get("timestamp", [])
        q = result["indicators"]["quote"][0]
        bars = []
        for t, o, h, l, c in zip(ts, q.get("open", []), q.get("high", []),
                                 q.get("low", []), q.get("close", [])):
            if all(x is not None for x in (t, o, h, l, c)):
                bars.append({
                    "date": datetime.fromtimestamp(t, tz=timezone.utc).date().isoformat(),
                    "open": o, "high": h, "low": l, "close": c,
                })
        return bars
    except Exception:
        return []


def get_ohlcv(symbol: str, days: int = 220) -> dict:
    """OHLCV with closes-only fallback if high/low/volume are unavailable."""
    d = yf_ohlcv(symbol, days)
    if d["closes"]:
        return d
    closes = get_history(symbol, days)
    return {"closes": closes, "volumes": [], "highs": [], "lows": []}


# ─── stooq fallback ────────────────────────────────────────────────────────
# Stooq uses lowercase tickers with .us suffix for US listings and ^prefix
# for indices. Free, no key, reliable. CSV format.
_STOOQ_MAP = {
    "^VIX": "^vix", "^VIX3M": "^vix3m", "^TNX": "^tnx", "DX-Y.NYB": "^dxy",
}


def _stooq_sym(symbol: str) -> str:
    if symbol in _STOOQ_MAP:
        return _STOOQ_MAP[symbol]
    if symbol.startswith("^"):
        return symbol.lower()
    return f"{symbol.lower()}.us"


def stooq_history(symbol: str) -> list[float]:
    """Fetch daily closes from Stooq CSV."""
    url = f"https://stooq.com/q/d/l/?s={_stooq_sym(symbol)}&i=d"
    try:
        body = fetch_url(url, cache_secs=600)
        reader = csv.DictReader(io.StringIO(body))
        closes = []
        for row in reader:
            c = row.get("Close")
            if c and c not in ("N/A", "-"):
                try:
                    closes.append(float(c))
                except ValueError:
                    pass
        return closes
    except Exception:
        return []


def stooq_quote(symbol: str) -> dict | None:
    """Build a quote from Stooq daily history (last two closes)."""
    closes = stooq_history(symbol)
    if len(closes) < 2:
        return None
    price, prev = closes[-1], closes[-2]
    return {
        "price":     round(price, 4),
        "prevClose": round(prev, 4),
        "change1d":  round(price - prev, 4),
        "changePct": round((price - prev) / prev * 100, 4) if prev else 0.0,
        "source":    "stooq",
    }


# ─── Official primary sources (CBOE + US Treasury) ─────────────────────────
# Both are canonical publishers of the data, free, no API key, no UA blocking.
# Used for history only — quotes stay Yahoo→Stooq for intraday freshness.

def cboe_vix_history(limit: int = 300) -> list[float]:
    """CBOE official VIX daily closes (oldest-first). Returns [] on failure."""
    url = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
    try:
        body = fetch_url(url, cache_secs=3600)
        reader = csv.DictReader(io.StringIO(body))
        closes = []
        for row in reader:
            v = row.get("CLOSE", "").strip()
            if v:
                try:
                    closes.append(float(v))
                except ValueError:
                    pass
        return closes[-limit:] if closes else []
    except Exception:
        return []


def treasury_10y_history(limit: int = 300) -> list[float]:
    """US Treasury 10-Year yield daily (current + prior year). Returns [] on failure.
    Treasury CSV is newest-first; this reverses each batch before combining."""
    year = datetime.now(timezone.utc).year
    all_closes: list[float] = []
    for y in (year - 1, year):
        url = (
            f"https://home.treasury.gov/resource-center/data-chart-center/"
            f"interest-rates/daily-treasury-rates.csv/{y}/all"
            f"?type=daily_treasury_yield_curve&field_tdr_date_value={y}&page&_format=csv"
        )
        try:
            body = fetch_url(url, cache_secs=3600)
            reader = csv.DictReader(io.StringIO(body))
            batch = []
            for row in reader:
                v = row.get("10 Yr", "").strip()
                if v:
                    try:
                        batch.append(float(v))
                    except ValueError:
                        pass
            all_closes.extend(reversed(batch))  # newest-first → oldest-first
        except Exception:
            pass
    return all_closes[-limit:] if all_closes else []


_OFFICIAL_SOURCES: dict[str, callable] = {
    "^VIX": cboe_vix_history,
    "^TNX": treasury_10y_history,
}
_OFFICIAL_SOURCE_NAMES = {"^VIX": "cboe", "^TNX": "treasury"}

# Last-used history source per symbol ("cboe", "treasury", "yahoo", "stooq",
# "binance") so the dashboard can label quote and history provenance
# separately. Single-key str assignments are atomic under the GIL; no lock.
_HISTORY_SOURCE: dict[str, str] = {}


def history_source(symbol: str) -> str | None:
    """Source of the most recent successful history fetch for symbol."""
    return _HISTORY_SOURCE.get(symbol)


# ─── unified getters (with fallback + circuit breaker) ───────────────────
def get_quote(symbol: str) -> dict | None:
    if not _cb_allow(symbol):
        logger.debug("Circuit OPEN: skipping quote fetch for %s", symbol)
        return None
    try:
        q = yf_quote(symbol)
        if q and q.get("price") is not None:
            _cb_success(symbol)
            return q
        q2 = stooq_quote(symbol)
        if q2:
            _cb_success(symbol)
        else:
            _cb_failure(symbol)
        return q2
    except Exception:
        _cb_failure(symbol)
        return None


def get_history(symbol: str, days: int = 220) -> list[float]:
    if not _cb_allow(symbol):
        logger.debug("Circuit OPEN: skipping history fetch for %s", symbol)
        return []
    try:
        # Use canonical publishers for VIX and 10Y yield — more reliable than Yahoo.
        if symbol in _OFFICIAL_SOURCES:
            h = _OFFICIAL_SOURCES[symbol](limit=max(days + 80, 300))
            if len(h) >= 20:
                _cb_success(symbol)
                _HISTORY_SOURCE[symbol] = _OFFICIAL_SOURCE_NAMES[symbol]
                return h
        h = yf_history(symbol, days)
        if len(h) >= 20:
            _cb_success(symbol)
            _HISTORY_SOURCE[symbol] = "yahoo"
            return h
        h_stooq = stooq_history(symbol)
        h2 = h_stooq or h
        if h2:
            _cb_success(symbol)
            _HISTORY_SOURCE[symbol] = "stooq" if h_stooq else "yahoo"
        else:
            _cb_failure(symbol)
        return h2
    except Exception:
        _cb_failure(symbol)
        return []


# ─── liquidity context (FRED) ──────────────────────────────────────────────
# (key, label, FRED id, deadband, higher reads as loosening, level hint).
# ponytail: deadbands are judgment calls, not validated thresholds; revisit if
# this panel ever feeds a model (D-006).
_LIQUIDITY_SERIES = [
    ("real_yield", "Real 10Y yield %", "DFII10", 0.10, False,
     "Rising real yields tighten conditions, especially for long-duration assets."),
    ("two_year", "2Y yield %", "DGS2", 0.10, False,
     "Tracks expected Fed policy. Falling means easier money is being priced."),
    ("dollar", "US dollar index", "DTWEXBGS", 1.0, False,
     "A rising dollar tightens money worldwide."),
    ("hy_spread", "Junk bond spread %", "BAMLH0A0HYM2", 0.25, False,
     "Below about 4 is calm. A fast rise toward 5-6 or more signals stress."),
    ("nfci", "Financial conditions", "NFCI", 0.05, False,
     "Chicago Fed index. Below 0 means conditions are looser than average; above 0, tighter."),
]
_NET_LIQUIDITY_IDS = ("WALCL", "WTREGEN", "RRPONTSYD")
_NET_LIQUIDITY_DEADBAND = 0.05  # $50B
_FED_PATH_BAND = 0.25           # one standard Fed move
_LIQUIDITY_LOOKBACK_DAYS = 28
_LIQUIDITY_LONGER_DAYS = 91
_LIQUIDITY_STALE_DAYS = 21      # weekly series can lag ~2 weeks; longer is a halted feed
_LIQUIDITY_MIN_VALID = 4
_FRED_UA = "Python-urllib/3"    # FRED hangs on Mozilla-style agents (_UA) until timeout
# Real and 2Y yields agreed in 70 of 72 replayed weeks, so they share one vote.
_SHARED_VOTE_KEYS = {"real_yield", "two_year"}
_LIQUIDITY_HEADLINE_VOTES = 2
# Figures from backtest_liquidity.py (exploratory replay, docs/backtest-methodology.md).
_LIQUIDITY_CONTEXT = {
    "Tightening": ("When borrowing got harder in the past, SPY fell 10% or more within 3 months "
                   "32% of the time, vs 19% for all weeks. Based on past data, not a forecast."),
    "Loosening": ("Even when borrowing got easier, SPY still fell 10% or more within 3 months "
                  "14% of the time. Based on past data, not a forecast."),
    "Neutral": "Most weeks show little change, so this says little either way.",
}
_LIQUIDITY_READ_NOTE = ("The dollar here is the Fed's broad dollar index. The junk bond spread is the extra yield "
                        "on risky company bonds; HYG's label compares its price with its 50-day average. "
                        "These measures move slowly, so this shows direction, not when to buy or sell.")
_FRED_RETRY_SECS = 900
_FRED_LAST_GOOD: dict[str, list] = {}
_FRED_RETRY_AT: dict[str, float] = {}


def fred_series(series_id: str, days: int = 120) -> list[tuple[date, float]]:
    """Recent FRED observations (oldest-first, no API key). On failure, returns
    the last good observations ([] if none) and pauses retries, so an outage
    can't stall every dashboard refresh. Raw dated observations, not a computed
    result: callers still apply the staleness check to a long outage."""
    key = (series_id, days)
    if time.time() < _FRED_RETRY_AT.get(key, 0):
        return _FRED_LAST_GOOD.get(key, [])
    # Month-aligned start so the cache key (the URL) only changes monthly.
    start = (date.today() - timedelta(days=days)).replace(day=1)
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}"
    try:
        rows = list(csv.reader(io.StringIO(fetch_url(
            url, timeout=10, cache_secs=3600, headers={"User-Agent": _FRED_UA}))))[1:]
        # FRED leaves holidays blank; anything else malformed fails the fetch.
        obs = [(date.fromisoformat(day), float(value))
               for day, value in rows if value not in ("", ".")]
        if not obs:
            raise ValueError(f"no observations for {series_id}")
    except Exception as e:
        logger.debug("FRED fetch failed for %s: %s", series_id, e)
        _FRED_RETRY_AT[key] = time.time() + _FRED_RETRY_SECS
        return _FRED_LAST_GOOD.get(key, [])
    _FRED_LAST_GOOD[key] = obs
    return obs


def _as_of(series: list[tuple[date, float]], day: date) -> float | None:
    """Latest observation on or before day."""
    values = [v for d, v in series if d <= day]
    return values[-1] if values else None


def _net_liquidity(walcl: list, tga: list, rrp: list) -> list[tuple[date, float]]:
    """WALCL - WTREGEN - RRP in $ trillions, on balance-sheet dates. RRP is
    published in billions; the other two in millions."""
    out = []
    for day, assets in walcl:
        cash, repo = _as_of(tga, day), _as_of(rrp, day)
        if cash is not None and repo is not None:
            out.append((day, (assets - cash - repo * 1000) / 1_000_000))
    return out


def _liquidity_change(series: list, lookback_days: int) -> float | None:
    """Change over lookback_days, or None when missing or stale. Rounded so float
    noise can't flip a move that sits on the deadband."""
    if not series:
        return None
    last_day, last = series[-1]
    prior = _as_of(series, last_day - timedelta(days=lookback_days))
    if prior is None or (date.today() - last_day).days > _LIQUIDITY_STALE_DAYS:
        return None
    return round(last - prior, 4)


def _liquidity_direction(change: float, deadband: float, higher_loosens: bool) -> str:
    if abs(change) < deadband:
        return "flat"
    return "loosening" if (change > 0) == higher_loosens else "tightening"


def _liquidity_item(key: str, label: str, source: str, deadband: float,
                    higher_loosens: bool, hint: str, series: list) -> dict:
    item = {"key": key, "label": label, "source": f"FRED {source}", "hint": hint,
            "value": None, "change": None, "direction": None, "level": None,
            "as_of": None, "available": False}
    if not series:
        return item
    last_day, last = series[-1]
    item["as_of"] = last_day.isoformat()
    change = _liquidity_change(series, _LIQUIDITY_LOOKBACK_DAYS)
    if change is None:
        return item
    item.update(value=round(last, 2), change=round(change, 2),
                direction=_liquidity_direction(change, deadband, higher_loosens),
                available=True)
    return item


def _hy_level(spread: float) -> str:
    # ponytail: cutoffs untested in stress; the spread FRED serves (since Oct 2023)
    # peaked at 4.61. 6, not 5, because 5 is near the long-run average.
    return "Calm" if spread < 4 else "Elevated" if spread < 6 else "Stress"


def _liquidity_votes(items: list[dict], direction: str) -> float:
    return sum(0.5 if i["key"] in _SHARED_VOTE_KEYS else 1
               for i in items if i["direction"] == direction)


def _fed_path(two_year: list, fed_funds: list) -> dict | None:
    """2Y yield minus effective Fed funds: a rough read of where markets expect
    policy to go. A level, so it stays out of the votes, which count changes.
    The 2Y also carries term premium, so this is a lean, not an expected path."""
    for series in (two_year, fed_funds):
        if not series or (date.today() - series[-1][0]).days > _LIQUIDITY_STALE_DAYS:
            return None
    spread = round(two_year[-1][1] - fed_funds[-1][1], 2)
    lean = "leans toward hikes" if spread >= _FED_PATH_BAND else "leans toward cuts" if spread <= -_FED_PATH_BAND else "about flat"
    return {"spread": spread, "lean": lean, "as_of": min(two_year[-1][0], fed_funds[-1][0]).isoformat(),
            "source": "FRED DGS2 - DFF"}


def _liquidity_summary(tone: str, longer_tone: str) -> str | None:
    """Both windows as one plain sentence, or None without a 4-week reading."""
    short = {"Tightening": "Borrowing is harder than 4 weeks ago", "Loosening": "Borrowing is easier than 4 weeks ago",
             "Neutral": "Borrowing is about as easy as 4 weeks ago"}.get(tone)
    longer = {"Tightening": "harder than 3 months ago", "Loosening": "easier than 3 months ago",
              "Neutral": "about the same as 3 months ago"}.get(longer_tone)
    if short is None:
        return None
    if longer is None:
        return f"{short}."
    agree = tone == longer_tone or longer_tone == "Neutral"
    return f"{short}, {'and' if agree else 'but'} {longer}."


def _liquidity_tone(items: list[dict]) -> tuple[str, str, float, float]:
    """(tone, color, loosening votes, tightening votes). Only Tightening gets a
    color: the replay's evidence is about risk, so Loosening isn't shown as positive."""
    loosening = _liquidity_votes(items, "loosening")
    tightening = _liquidity_votes(items, "tightening")
    if loosening - tightening >= _LIQUIDITY_HEADLINE_VOTES:
        return "Loosening", "gray", loosening, tightening
    if tightening - loosening >= _LIQUIDITY_HEADLINE_VOTES:
        return "Tightening", "orange", loosening, tightening
    return "Neutral", "gray", loosening, tightening


def fetch_liquidity() -> dict:
    """Which way is liquidity moving vs 4 and 13 weeks ago? Informational only; not scored."""
    ids = list(_NET_LIQUIDITY_IDS) + [r[2] for r in _LIQUIDITY_SERIES] + ["DFF"]
    with ThreadPoolExecutor(max_workers=len(ids)) as ex:
        series = dict(zip(ids, ex.map(fred_series, ids)))

    specs = [("net_liquidity", "Net liquidity $T", "WALCL - WTREGEN - RRPONTSYD",
              _NET_LIQUIDITY_DEADBAND, True,
              "Fed balance sheet minus Treasury cash and reverse repo. A popular proxy; its fit to stocks has broken down before.",
              _net_liquidity(*(series[i] for i in _NET_LIQUIDITY_IDS)))]
    specs += [(key, label, sid, deadband, higher_loosens, hint, series[sid])
              for key, label, sid, deadband, higher_loosens, hint in _LIQUIDITY_SERIES]
    items = [_liquidity_item(*spec) for spec in specs]
    for item in items:
        if item["key"] == "hy_spread" and item["available"]:
            item["level"] = _hy_level(item["value"])

    # Same rule and deadbands over a longer window: shows a trend the 4-week change has passed.
    longer_items = []
    for key, _, _, deadband, higher_loosens, _, obs in specs:
        change = _liquidity_change(obs, _LIQUIDITY_LONGER_DAYS)
        if change is not None:
            longer_items.append({"key": key, "direction":
                                 _liquidity_direction(change, deadband, higher_loosens)})
    longer = {"lookback_weeks": _LIQUIDITY_LONGER_DAYS // 7, "tone": "Unavailable",
              "loosening_votes": 0, "tightening_votes": 0}
    if len(longer_items) >= _LIQUIDITY_MIN_VALID:
        tone, _, loosening_votes, tightening_votes = _liquidity_tone(longer_items)
        longer.update(tone=tone, loosening_votes=loosening_votes,
                      tightening_votes=tightening_votes)

    valid = [i for i in items if i["available"]]
    base = {"items": items, "source": "FRED", "lookback_days": _LIQUIDITY_LOOKBACK_DAYS,
            "longer": longer, "fed_path": _fed_path(series["DGS2"], series["DFF"]),
            "context_only": True}
    if len(valid) < _LIQUIDITY_MIN_VALID:
        return {**base, "valid": False, "tone": "Unavailable", "tone_color": "gray",
                "loosening": 0, "tightening": 0, "flat": 0,
                "loosening_votes": 0, "tightening_votes": 0,
                "summary": None,
                "read": f"Only {len(valid)} of {len(items)} liquidity series are current, so no overall direction is shown."}

    loosening = sum(i["direction"] == "loosening" for i in valid)
    tightening = sum(i["direction"] == "tightening" for i in valid)
    flat = len(valid) - loosening - tightening
    tone, color, loosening_votes, tightening_votes = _liquidity_tone(valid)
    return {**base, "valid": True, "tone": tone, "tone_color": color,
            "loosening": loosening, "tightening": tightening, "flat": flat,
            "loosening_votes": loosening_votes, "tightening_votes": tightening_votes,
            "summary": _liquidity_summary(tone, longer["tone"]),
            "read": (f"Over 4 weeks: {loosening} easier, {tightening} harder, {flat} little changed "
                     f"(real and 2-year yields count as one vote). {_LIQUIDITY_CONTEXT[tone]} {_LIQUIDITY_READ_NOTE}")}


# ICE BofA option-adjusted spreads by rating. FRED serves only about the last
# 3 years of these, so "vs its history" means vs those years, not past crises.
_CREDIT_SERIES = [
    ("ig", "Top-rated", "BAMLC0A0CM"),
    ("bbb", "Lowest top-rated", "BAMLC0A4CBBB"),
    ("hy", "All junk", "BAMLH0A0HYM2"),
    ("bb", "Strong junk (BB)", "BAMLH0A1HYBB"),
    ("b", "Middle junk (B)", "BAMLH0A2HYB"),
    ("ccc", "Weakest junk (CCC)", "BAMLH0A3HYC"),
]
_CREDIT_HISTORY_DAYS = 1200


def _credit_item(key: str, label: str, source: str, series: list) -> dict:
    item = {"key": key, "label": label, "source": f"FRED {source}", "value": None, "change": None,
            "pct": None, "since": None, "as_of": None, "available": False}
    change = _liquidity_change(series, _LIQUIDITY_LOOKBACK_DAYS)
    if change is None:
        return item
    last = series[-1][1]
    earlier = [v for _, v in series[:-1]]
    item.update(value=round(last, 2), change=round(change, 2),
                pct=round(100 * sum(v < last for v in earlier) / len(earlier)),
                since=series[0][0].isoformat(), as_of=series[-1][0].isoformat(), available=True)
    return item


def _private_credit_item() -> dict:
    """BIZD (business development companies) as a stand-in for private credit,
    where much data-center lending sits outside the bond indexes."""
    closes = get_history("BIZD", 220)
    item = {"key": "bizd", "label": "Private credit (BIZD)", "source": "Yahoo BIZD",
            "change_pct": None, "above_50d": None, "available": False}
    if len(closes) >= 50:
        item.update(change_pct=round((closes[-1] / closes[-21] - 1) * 100, 1),
                    above_50d=closes[-1] > sum(closes[-50:]) / 50, available=True)
    return item


def fetch_credit() -> dict:
    """Where credit stress sits, by rating. Informational only; not scored."""
    ids = [sid for _, _, sid in _CREDIT_SERIES]
    with ThreadPoolExecutor(max_workers=len(ids)) as ex:
        series = dict(zip(ids, ex.map(lambda sid: fred_series(sid, _CREDIT_HISTORY_DAYS), ids)))
    items = [_credit_item(key, label, sid, series[sid]) for key, label, sid in _CREDIT_SERIES]
    bb = dict(series["BAMLH0A1HYBB"])
    gap = [(day, v - bb[day]) for day, v in series["BAMLH0A3HYC"] if day in bb]
    items.append(_credit_item("ccc_bb", "Weak vs strong junk",
                              "BAMLH0A3HYC - BAMLH0A1HYBB", gap))
    items.append(_private_credit_item())
    by_key = {i["key"]: i for i in items}
    ig, ccc = by_key["ig"], by_key["ccc"]
    summary = None
    if ig["available"] and ccc["available"]:
        since = date.fromisoformat(ccc["since"]).strftime("%b %Y")
        weakest = (f"at its widest since {since}" if ccc["pct"] == 100
                   else f"wider than {ccc['pct']}% of days since {since}")
        summary = f"Weakest junk is {weakest}; top-rated companies are wider than {ig['pct']}% of days."
    return {"valid": any(i["available"] for i in items[:len(_CREDIT_SERIES)]),
            "items": items, "summary": summary, "source": "FRED (ICE BofA), Yahoo",
            "context_only": True}


# ─── equity index futures tape ─────────────────────────────────────────────
FUTURES_CONTRACTS = [
    {"symbol": "ES=F",  "label": "ES",  "name": "S&P 500",   "weight": 0.38},
    {"symbol": "NQ=F",  "label": "NQ",  "name": "Nasdaq 100", "weight": 0.34},
    {"symbol": "RTY=F", "label": "RTY", "name": "Russell",   "weight": 0.16},
    {"symbol": "YM=F",  "label": "YM",  "name": "Dow",       "weight": 0.12},
]


def _futures_item(contract: dict, q: dict | None) -> dict:
    return {
        "symbol": contract["label"],
        "name": contract["name"],
        "price": round(q.get("price"), 2) if q and q.get("price") is not None else None,
        "change_pct": round(q.get("changePct"), 2) if q and q.get("changePct") is not None else None,
        "source": q.get("source") if q else None,
        "available": bool(q and q.get("price") is not None and q.get("changePct") is not None),
    }


def fetch_futures_tape() -> dict:
    """Near-live equity-index futures context. Informational only; not scored."""
    quotes = fetch_quotes_parallel([c["symbol"] for c in FUTURES_CONTRACTS], max_workers=4)
    items = [_futures_item(c, quotes.get(c["symbol"])) for c in FUTURES_CONTRACTS]
    valid = [item for item in items if item["available"]]
    valid_labels = {item["symbol"] for item in valid}

    if len(valid) < 2:
        return {
            "valid": False,
            "tone": "Unavailable",
            "tone_color": "gray",
            "read": "Futures tape unavailable.",
            "items": items,
            "source": "Yahoo futures",
            "context_only": True,
        }

    weighted = 0.0
    weights = 0.0
    for contract, item in zip(FUTURES_CONTRACTS, items):
        if item["available"]:
            weighted += item["change_pct"] * contract["weight"]
            weights += contract["weight"]
    avg = weighted / weights if weights else 0.0

    up = sum(1 for item in valid if item["change_pct"] > 0.10)
    down = sum(1 for item in valid if item["change_pct"] < -0.10)
    es = next((i for i in items if i["symbol"] == "ES"), {})
    nq = next((i for i in items if i["symbol"] == "NQ"), {})
    rty = next((i for i in items if i["symbol"] == "RTY"), {})

    if avg >= 0.65 and up >= 3:
        tone, color = "Risk-On", "green"
    elif avg >= 0.20:
        tone, color = "Mild Risk-On", "green"
    elif avg <= -0.65 and down >= 3:
        tone, color = "Risk-Off", "red"
    elif avg <= -0.20:
        tone, color = "Mild Risk-Off", "orange"
    else:
        tone, color = "Mixed", "yellow"

    flags: list[str] = []
    if {"ES", "NQ"} <= valid_labels and es.get("change_pct", 0) > 0.15 and nq.get("change_pct", 0) > 0.15:
        if rty.get("available") and rty.get("change_pct", 0) < -0.10:
            flags.append("Mega-cap bid, small caps lagging")
    # While stocks trade, futures mirror the session, so pre-open framing is wrong.
    cash_open = market_state().get("state") == "open"
    pending = "" if cash_open else ", before the cash session has confirmed"
    if not cash_open and any(abs(item["change_pct"]) >= 1.0 for item in valid):
        flags.append("Gap risk elevated")

    if tone in {"Risk-On", "Mild Risk-On"}:
        read = f"Futures lean positive{pending}."
    elif tone in {"Risk-Off", "Mild Risk-Off"}:
        read = f"Futures lean defensive{pending}."
    else:
        read = "Futures are mixed."
    if flags:
        read = f"{read} {'; '.join(flags)}."

    return {
        "valid": True,
        "tone": tone,
        "tone_color": color,
        "weighted_change_pct": round(avg, 2),
        "read": read,
        "items": items,
        "source": "Yahoo futures",
        "context_only": True,
    }


# ─── bitcoin (special cascade) ──────────────────────────────────────────────
def btc_quote() -> dict | None:
    # 1. Yahoo
    q = yf_quote("BTC-USD")
    if q:
        return q
    # 2. CoinGecko
    try:
        body = fetch_url(
            "https://api.coingecko.com/api/v3/simple/price"
            "?ids=bitcoin&vs_currencies=usd&include_24hr_change=true",
            cache_secs=60)
        d = json.loads(body)["bitcoin"]
        return {"price": round(d["usd"], 2),
                "changePct": round(d.get("usd_24h_change", 0), 2),
                "source": "coingecko"}
    except Exception:
        pass
    # 3. Binance
    try:
        body = fetch_url(
            "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT",
            cache_secs=60)
        d = json.loads(body)
        return {"price": round(float(d["lastPrice"]), 2),
                "changePct": round(float(d["priceChangePercent"]), 2),
                "source": "binance"}
    except Exception:
        return None


def btc_history() -> list[float]:
    h = yf_history("BTC-USD", 220)
    if len(h) >= 20:
        _HISTORY_SOURCE["BTC-USD"] = "yahoo"
        return h
    # Binance klines fallback
    try:
        body = fetch_url(
            "https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1d&limit=220",
            cache_secs=600)
        closes = [float(k[4]) for k in json.loads(body)]
        if closes:
            _HISTORY_SOURCE["BTC-USD"] = "binance"
        return closes
    except Exception:
        return []


# ─── fear & greed indexes ──────────────────────────────────────────────────
def _fng_rating(score: float) -> str:
    if score <= 25:  return "Extreme Fear"
    if score <= 45:  return "Fear"
    if score <= 55:  return "Neutral"
    if score <= 75:  return "Greed"
    return "Extreme Greed"


def fetch_fear_greed_stock() -> dict:
    """CNN Fear & Greed Index — US stock market sentiment (7 equity indicators)."""
    try:
        body = fetch_url(
            "https://production.dataviz.cnn.io/index/fearandgreed/graphdata/",
            cache_secs=300,
            headers={"Referer": "https://edition.cnn.com/markets/fear-and-greed"})
        d = json.loads(body)
        fg = d.get("fear_and_greed") or {}
        score = fg.get("score")
        if score is not None:
            score = float(score)
            return {
                "score":      round(score, 1),
                "rating":     str(fg.get("rating") or _fng_rating(score)),
                "prev_close": round(float(fg.get("previous_close") or score), 1),
                "prev_week":  round(float(fg.get("previous_1_week") or score), 1),
                "prev_month": round(float(fg.get("previous_1_month") or score), 1),
                "source":     "CNN",
                "available":  True,
            }
    except Exception:
        pass
    return {"available": False}


def fetch_fear_greed_crypto() -> dict:
    """alternative.me Crypto Fear & Greed Index — Bitcoin/crypto market sentiment."""
    try:
        body = fetch_url(
            "https://api.alternative.me/fng/?limit=7&format=json",
            cache_secs=300)
        entries = json.loads(body).get("data") or []
        if entries:
            cur   = entries[0]
            score = float(cur["value"])
            p1    = float(entries[1]["value"]) if len(entries) > 1 else score
            p7    = float(entries[6]["value"]) if len(entries) > 6 else score
            return {
                "score":      score,
                "rating":     cur.get("value_classification") or _fng_rating(score),
                "prev_close": p1,
                "prev_week":  p7,
                "prev_month": score,
                "source":     "alternative.me",
                "available":  True,
            }
    except Exception:
        pass
    return {"available": False}


# ─── parallel fetch helpers ─────────────────────────────────────────────────
def fetch_quotes_parallel(symbols: list[str], max_workers: int = 8) -> dict[str, dict | None]:
    """Fetch many quotes concurrently. Returns {symbol: quote_dict_or_None}."""
    out: dict[str, dict | None] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(get_quote, s): s for s in symbols}
        try:
            for f in as_completed(futs, timeout=_PARALLEL_TIMEOUT):
                sym = futs[f]
                try:
                    out[sym] = f.result()
                except Exception:
                    logger.debug("Quote fetch failed for %s", sym, exc_info=True)
                    out[sym] = None
        except FutureTimeoutError:
            logger.warning("fetch_quotes_parallel timed out after %ds; %d/%d symbols fetched.",
                           _PARALLEL_TIMEOUT, len(out), len(symbols))
            for sym in set(symbols) - set(out):
                out[sym] = None
    return out


def fetch_histories_parallel(pairs: list[tuple[str, int]],
                             max_workers: int = 4) -> dict[str, list[float]]:
    """Fetch many histories concurrently. pairs=[(symbol, days), ...]."""
    out: dict[str, list[float]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(get_history, s, d): s for s, d in pairs}
        try:
            for f in as_completed(futs, timeout=_PARALLEL_TIMEOUT):
                sym = futs[f]
                try:
                    out[sym] = f.result()
                except Exception:
                    logger.debug("History fetch failed for %s", sym, exc_info=True)
                    out[sym] = []
        except FutureTimeoutError:
            logger.warning("fetch_histories_parallel timed out after %ds; %d/%d symbols fetched.",
                           _PARALLEL_TIMEOUT, len(out), len(pairs))
            for _, sym in ((s, s) for s, _ in pairs):
                out.setdefault(sym, [])
    return out


# ─── market state (NYSE hours, US/Eastern) ─────────────────────────────────
# Simple approximation. ET = UTC-5 (EST) or UTC-4 (EDT). We use a rough
# DST window: 2nd Sunday of March to 1st Sunday of November. Good enough
# for open/closed labels; the dashboard does not trade off this.
def _is_dst_et(d: datetime) -> bool:
    y = d.year
    # 2nd Sunday of March
    mar1 = datetime(y, 3, 1)
    dst_start = mar1 + timedelta(days=(6 - mar1.weekday()) % 7 + 7)
    # 1st Sunday of November
    nov1 = datetime(y, 11, 1)
    dst_end = nov1 + timedelta(days=(6 - nov1.weekday()) % 7)
    return dst_start <= d < dst_end


def _easter(y: int) -> date:
    """Compute Easter Sunday for year y (Anonymous Gregorian algorithm)."""
    a = y % 19
    b, c = divmod(y, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(114 + h + l - 7 * m, 31)
    return date(y, month, day + 1)


def _nth_weekday(y: int, month: int, weekday: int, n: int) -> date:
    """Return the nth occurrence (1-based) of weekday (0=Mon) in given month/year."""
    first = date(y, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + timedelta(days=delta + (n - 1) * 7)


def _last_monday(y: int, month: int) -> date:
    """Return the last Monday of the given month/year."""
    # Start from day 31 and work back
    last_day = date(y, month, 28) + timedelta(days=4)  # last day of month
    last_day = last_day - timedelta(days=last_day.day - 1)  # first of next month
    last_day -= timedelta(days=1)  # actual last day
    return last_day - timedelta(days=(last_day.weekday()) % 7)


def _nyse_holidays(y: int) -> set:
    """Return the set of NYSE market holidays for year y.

    Rules follow the NYSE holiday schedule:
    https://www.nyse.com/markets/hours-calendars
    When a holiday falls on Saturday, the preceding Friday is observed.
    When a holiday falls on Sunday, the following Monday is observed.
    """
    def observe(d: date) -> date:
        if d.weekday() == 5:   # Saturday → Friday
            return d - timedelta(days=1)
        if d.weekday() == 6:   # Sunday → Monday
            return d + timedelta(days=1)
        return d

    easter_sunday = _easter(y)
    good_friday   = easter_sunday - timedelta(days=2)

    holidays = {
        observe(date(y, 1, 1)),                      # New Year's Day
        _nth_weekday(y, 1, 0, 3),                    # MLK Day (3rd Mon Jan)
        _nth_weekday(y, 2, 0, 3),                    # Presidents' Day (3rd Mon Feb)
        good_friday,                                 # Good Friday
        _last_monday(y, 5),                          # Memorial Day (last Mon May)
        observe(date(y, 6, 19)),                     # Juneteenth
        observe(date(y, 7, 4)),                      # Independence Day
        _nth_weekday(y, 9, 0, 1),                    # Labor Day (1st Mon Sep)
        _nth_weekday(y, 11, 3, 4),                   # Thanksgiving (4th Thu Nov)
        observe(date(y, 12, 25)),                    # Christmas Day
    }
    return holidays


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in _nyse_holidays(d.year)


def next_trading_day(d: date) -> date:
    d += timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def is_early_close(d: date) -> bool:
    """NYSE closes at 1 PM ET on July 3, the day after Thanksgiving, and
    Christmas Eve, when those are trading days."""
    thanksgiving = _nth_weekday(d.year, 11, 3, 4)
    return is_trading_day(d) and ((d.month, d.day) in {(7, 3), (12, 24)}
                                  or d == thanksgiving + timedelta(days=1))


def et_now() -> datetime:
    """Current US/Eastern wall-clock time as a naive datetime (DST-aware)."""
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    offset = -4 if _is_dst_et(now_utc) else -5
    return now_utc + timedelta(hours=offset)


def market_state() -> dict:
    """Return current NYSE trading state + local ET time string."""
    et = et_now()
    hour, minute = et.hour, et.minute
    minutes = hour * 60 + minute
    today = et.date()
    close = (13 if is_early_close(today) else 16) * 60

    if et.weekday() >= 5:
        state, label, color = "weekend", "Weekend", "gray"
    elif today in _nyse_holidays(today.year):
        state, label, color = "closed", "Market Holiday", "gray"
    elif minutes < 4 * 60:                           # before 4:00 AM
        state, label, color = "closed",    "Closed",      "gray"
    elif minutes < 9 * 60 + 30:                      # 4:00 – 9:30 AM
        state, label, color = "premarket", "Pre-Market",  "orange"
    elif minutes < close:                            # 9:30 AM – 4:00 PM (1:00 on early closes)
        state, label, color = "open",      "Market Open", "green"
    elif minutes < 20 * 60:                          # close – 8:00 PM
        state, label, color = "afterhours","After Hours", "orange"
    else:
        state, label, color = "closed",    "Closed",      "gray"

    return {
        "state": state, "label": label, "color": color,
        "et_time": et.strftime("%H:%M ET"),
        "et_date": et.strftime("%a %b %d"),
    }


# ─── Economic calendar ──────────────────────────────────────────────────────
# Key US economic release dates: CPI, PPI, NFP (Jobs), GDP (advance estimate).
# Source: BLS / BEA / Fed schedule.  Update this list annually.
_ECON_CALENDAR = [
    # (date, type, short_name)
    # --- 2025 ---
    ("2025-07-03", "NFP",  "Jobs Report"),
    ("2025-07-10", "CPI",  "CPI"),
    ("2025-07-11", "PPI",  "PPI"),
    ("2025-07-30", "GDP",  "GDP (Adv)"),
    ("2025-08-01", "NFP",  "Jobs Report"),
    ("2025-08-12", "CPI",  "CPI"),
    ("2025-08-13", "PPI",  "PPI"),
    ("2025-09-05", "NFP",  "Jobs Report"),
    ("2025-09-10", "CPI",  "CPI"),
    ("2025-09-11", "PPI",  "PPI"),
    ("2025-09-25", "GDP",  "GDP (Rev)"),
    ("2025-10-03", "NFP",  "Jobs Report"),
    ("2025-10-15", "CPI",  "CPI"),
    ("2025-10-14", "PPI",  "PPI"),
    ("2025-10-30", "GDP",  "GDP (Adv)"),
    ("2025-11-07", "NFP",  "Jobs Report"),
    ("2025-11-12", "CPI",  "CPI"),
    ("2025-11-13", "PPI",  "PPI"),
    ("2025-12-05", "NFP",  "Jobs Report"),
    ("2025-12-10", "CPI",  "CPI"),
    ("2025-12-11", "PPI",  "PPI"),
    ("2025-12-18", "GDP",  "GDP (Rev)"),
    # --- 2026 ---
    ("2026-01-09", "NFP",  "Jobs Report"),
    ("2026-01-14", "PPI",  "PPI"),
    ("2026-01-15", "CPI",  "CPI"),
    ("2026-01-29", "GDP",  "GDP (Adv)"),
    ("2026-02-06", "NFP",  "Jobs Report"),
    ("2026-02-11", "CPI",  "CPI"),
    ("2026-02-12", "PPI",  "PPI"),
    ("2026-03-06", "NFP",  "Jobs Report"),
    ("2026-03-11", "CPI",  "CPI"),
    ("2026-03-12", "PPI",  "PPI"),
    ("2026-03-26", "GDP",  "GDP (Rev)"),
    ("2026-04-03", "NFP",  "Jobs Report"),
    ("2026-04-10", "CPI",  "CPI"),
    ("2026-04-09", "PPI",  "PPI"),
    ("2026-04-29", "GDP",  "GDP (Adv)"),
    ("2026-05-01", "NFP",  "Jobs Report"),
    ("2026-05-12", "CPI",  "CPI"),
    ("2026-05-13", "PPI",  "PPI"),
    ("2026-06-05", "NFP",  "Jobs Report"),
    ("2026-06-10", "CPI",  "CPI"),
    ("2026-06-11", "PPI",  "PPI"),
    ("2026-06-25", "GDP",  "GDP (Rev)"),
    # --- 2026 H2 ---
    ("2026-07-02", "NFP",  "Jobs Report"),
    ("2026-07-14", "CPI",  "CPI"),
    ("2026-07-15", "PPI",  "PPI"),
    ("2026-07-30", "GDP",  "GDP (Adv)"),
    ("2026-08-07", "NFP",  "Jobs Report"),
    ("2026-08-12", "CPI",  "CPI"),
    ("2026-08-13", "PPI",  "PPI"),
    ("2026-09-04", "NFP",  "Jobs Report"),
    ("2026-09-10", "PPI",  "PPI"),
    ("2026-09-11", "CPI",  "CPI"),
    ("2026-09-24", "GDP",  "GDP (Rev)"),
    ("2026-10-02", "NFP",  "Jobs Report"),
    ("2026-10-14", "CPI",  "CPI"),
    ("2026-10-15", "PPI",  "PPI"),
    ("2026-10-29", "GDP",  "GDP (Adv)"),
    ("2026-11-06", "NFP",  "Jobs Report"),
    ("2026-11-10", "CPI",  "CPI"),
    ("2026-11-13", "PPI",  "PPI"),
    ("2026-11-25", "GDP",  "GDP (2nd)"),
    ("2026-12-04", "NFP",  "Jobs Report"),
    ("2026-12-10", "CPI",  "CPI"),
    ("2026-12-15", "PPI",  "PPI"),
    ("2026-12-23", "GDP",  "GDP (Rev)"),
    # --- 2027 ---
    ("2027-01-08", "NFP",  "Jobs Report"),
    ("2027-01-13", "CPI",  "CPI"),
    ("2027-01-14", "PPI",  "PPI"),
    ("2027-01-28", "GDP",  "GDP (Adv)"),
    ("2027-02-05", "NFP",  "Jobs Report"),
    ("2027-02-11", "CPI",  "CPI"),
    ("2027-02-12", "PPI",  "PPI"),
    ("2027-02-25", "GDP",  "GDP (2nd)"),
    ("2027-03-05", "NFP",  "Jobs Report"),
    ("2027-03-10", "CPI",  "CPI"),
    ("2027-03-12", "PPI",  "PPI"),
    ("2027-03-31", "GDP",  "GDP (Rev)"),
    ("2027-04-02", "NFP",  "Jobs Report"),
    ("2027-04-13", "CPI",  "CPI"),
    ("2027-04-14", "PPI",  "PPI"),
    ("2027-04-29", "GDP",  "GDP (Adv)"),
    ("2027-05-07", "NFP",  "Jobs Report"),
    ("2027-05-12", "CPI",  "CPI"),
    ("2027-05-13", "PPI",  "PPI"),
    ("2027-05-27", "GDP",  "GDP (2nd)"),
    ("2027-06-04", "NFP",  "Jobs Report"),
    ("2027-06-10", "CPI",  "CPI"),
    ("2027-06-11", "PPI",  "PPI"),
    ("2027-06-25", "GDP",  "GDP (Rev)"),
]

# Last date in _ECON_CALENDAR — used to warn when coverage is running out.
_ECON_CALENDAR_LAST = _ECON_CALENDAR[-1][0]
_ECON_EXPIRY_WARN_DAYS = 30


def econ_proximity() -> list[dict]:
    """Return the next 3 upcoming economic releases with days-until and risk color."""
    today = et_now().date()

    # Warn when fewer than _ECON_EXPIRY_WARN_DAYS of coverage remain.
    last_date = datetime.strptime(_ECON_CALENDAR_LAST, "%Y-%m-%d").date()
    if (last_date - today).days <= _ECON_EXPIRY_WARN_DAYS:
        logger.warning(
            "Economic calendar expires %s (%d days away). "
            "Update _ECON_CALENDAR in data.py.",
            _ECON_CALENDAR_LAST,
            (last_date - today).days,
        )

    upcoming = []
    for date_str, etype, name in _ECON_CALENDAR:
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
        if d >= today:
            days = (d - today).days
            if days == 0:
                color, urgency = "red", "TODAY"
            elif days == 1:
                color, urgency = "red", "Tomorrow"
            elif days <= 3:
                color, urgency = "orange", f"{days}d"
            elif days <= 7:
                color, urgency = "yellow", f"{days}d"
            else:
                color, urgency = "gray", f"{days}d"
            upcoming.append({
                "date": date_str,
                "date_pretty": d.strftime("%b %d"),
                "days_until": days,
                "type": etype,
                "name": name,
                "color": color,
                "urgency": urgency,
            })
    return sorted(upcoming, key=lambda x: x["days_until"])[:3]


# ─── Extended economic calendar (tier-2, rule-derived) ──────────────────────
# _ECON_CALENDAR above is the tier-1 list: hand-maintained, deliberately short,
# and the only thing econ_proximity() (and therefore the dashboard's "next 3
# releases") reads.  Do NOT add tier-2 events to it — they would crowd CPI/NFP
# out of the UI.
#
# The releases below land on fixed rules, so they are derived instead of typed
# out: no annual maintenance and they can never go stale.  Releases whose date
# is NOT rule-derivable (PCE, retail sales, and every foreign print) are
# deliberately absent — a guessed date presented as ground truth is worse than
# no date at all.  Consumers must source those elsewhere.
_TIER2_RULES = {
    "CLAIMS":     ("Jobless Claims",       "08:30"),
    "ISM_MFG":    ("ISM Manufacturing",    "10:00"),
    "ISM_SVC":    ("ISM Services",         "10:00"),
    "CONF_BOARD": ("Consumer Confidence",  "10:00"),
    "UMICH_P":    ("UMich Sentiment (P)",  "10:00"),
    "UMICH_F":    ("UMich Sentiment (F)",  "10:00"),
}


def _nth_business_day(y: int, month: int, n: int) -> date:
    """Return the nth business day (1-based) of the given month, skipping NYSE holidays."""
    holidays = _nyse_holidays(y)
    d, seen = date(y, month, 1), 0
    while True:
        if d.weekday() < 5 and d not in holidays:
            seen += 1
            if seen == n:
                return d
        d += timedelta(days=1)


def _last_weekday_of_month(y: int, month: int, weekday: int) -> date:
    """Return the last occurrence of weekday (0=Mon) in the given month/year."""
    d = date(y + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def econ_calendar_extended(start: date, end: date) -> list[tuple]:
    """Rule-derived tier-2 US releases falling in [start, end], as (date, type, name, time_et).

    Weekly jobless claims move to Wednesday when Thursday is a market holiday;
    that is the only holiday shift applied.
    """
    out: list[tuple] = []

    # Weekly: jobless claims every Thursday (Wednesday on holiday weeks).
    d = start + timedelta(days=(3 - start.weekday()) % 7)   # first Thursday >= start
    while d <= end:
        released = d - timedelta(days=1) if d in _nyse_holidays(d.year) else d
        if start <= released <= end:
            name, t = _TIER2_RULES["CLAIMS"]
            out.append((released.isoformat(), "CLAIMS", name, t))
        d += timedelta(days=7)

    # Monthly: walk each month touched by the window.
    y, m = start.year, start.month
    while date(y, m, 1) <= end:
        for etype, when in (
            ("ISM_MFG",    _nth_business_day(y, m, 1)),
            ("ISM_SVC",    _nth_business_day(y, m, 3)),
            ("CONF_BOARD", _last_weekday_of_month(y, m, 1)),   # last Tuesday
            ("UMICH_P",    _nth_weekday(y, m, 4, 2)),          # 2nd Friday
            ("UMICH_F",    _last_weekday_of_month(y, m, 4)),   # last Friday
        ):
            if start <= when <= end:
                name, t = _TIER2_RULES[etype]
                out.append((when.isoformat(), etype, name, t))
        m += 1
        if m > 12:
            m, y = 1, y + 1

    return sorted(out)


def econ_calendar_window(days_ahead: int = 7) -> list[dict]:
    """Merged tier-1 + tier-2 + FOMC calendar for the next `days_ahead` days.

    Entries carry `tier`: 1 = hand-verified date, 2 = derived from a fixed rule
    (right in the overwhelming majority of months, but confirm before relying on
    an exact date).  Built for the briefing routines, which need the full picture;
    the dashboard keeps using econ_proximity() and sees tier-1 only.
    """
    today = et_now().date()
    end = today + timedelta(days=days_ahead)
    events: list[dict] = []

    for date_str, etype, name in _ECON_CALENDAR:
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
        if today <= d <= end:
            events.append({"date": date_str, "type": etype, "name": name,
                           "time_et": "08:30", "tier": 1})

    for date_str, etype, name, t in econ_calendar_extended(today, end):
        events.append({"date": date_str, "type": etype, "name": name,
                       "time_et": t, "tier": 2})

    for date_str in _FOMC_2026_2027:
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
        if today <= d <= end:
            events.append({"date": date_str, "type": "FOMC", "name": "FOMC Decision",
                           "time_et": "14:00", "tier": 1})

    return sorted(events, key=lambda e: (e["date"], e["time_et"]))


# ─── Options Expiration calendar ──────────────────────────────────────────────
# Standard monthly OpEx = 3rd Friday of each month.
# Quarterly (Mar/Jun/Sep/Dec) = "Triple Witching" — stock futures + index options
# + equity options all expire simultaneously. Higher gamma, pinning, and vol effects.
_QUARTERLY_OPEX_MONTHS = {3, 6, 9, 12}


def _third_friday(year: int, month: int):
    """Return the date of the 3rd Friday of the given year/month."""
    d = datetime(year, month, 1).date()
    days_to_friday = (4 - d.weekday()) % 7   # Friday = weekday 4
    return d + timedelta(days=days_to_friday + 14)  # first Friday + 2 weeks


def opex_proximity() -> dict:
    """Days until next options expiration (3rd Friday). Flags Triple Witching months."""
    today = et_now().date()
    y, m = today.year, today.month
    # Scan the next 6 months to find the next OpEx >= today
    for _ in range(6):
        opex_date = _third_friday(y, m)
        if opex_date >= today:
            break
        m += 1
        if m > 12:
            m, y = 1, y + 1
    else:
        return {"days_until": None, "label": "N/A", "color": "gray",
                "is_quarterly": False, "kind": "OpEx", "date_pretty": None}

    is_quarterly = m in _QUARTERLY_OPEX_MONTHS
    kind = "Triple Witching" if is_quarterly else "Monthly OpEx"
    days = (opex_date - today).days

    if   days == 0: label, color = f"{kind} TODAY",       "red"
    elif days == 1: label, color = f"{kind} Tomorrow",    "red"
    elif days <= 3: label, color = f"{kind} in {days}d",  "orange"
    elif days <= 7: label, color = f"OpEx week ({days}d)", "yellow"
    else:           label, color = f"OpEx in {days}d",    "gray"

    return {
        "days_until":   days,
        "date_pretty":  opex_date.strftime("%b %d"),
        "label":        label,
        "color":        color,
        "is_quarterly": is_quarterly,
        "kind":         kind,
    }


# ─── Seasonality ────────────────────────────────────────────────────────────────
# Historical monthly S&P 500 average bias (Stock Trader's Almanac / academic data).
# Score adjustments intentionally small (max ±8 pts) — seasonality is a weak signal.
_MONTHLY_SEASONALITY = {
    1:  {"score": +3, "label": "Jan Effect",      "bias": "Mild Bullish",    "color": "green"},
    2:  {"score":  0, "label": "Feb Neutral",     "bias": "Neutral",         "color": "yellow"},
    3:  {"score": +3, "label": "Spring Rally",    "bias": "Mild Bullish",    "color": "green"},
    4:  {"score": +6, "label": "April Strength",  "bias": "Historically Strong", "color": "green"},
    5:  {"score": -5, "label": "Sell in May",     "bias": "Historically Weak","color": "orange"},
    6:  {"score":  0, "label": "June Neutral",    "bias": "Neutral",         "color": "yellow"},
    7:  {"score": +5, "label": "Summer Rally",    "bias": "Mild Bullish",    "color": "green"},
    8:  {"score": -5, "label": "Aug Weakness",    "bias": "Historically Weak","color": "orange"},
    9:  {"score": -8, "label": "September Effect","bias": "Weakest Month",   "color": "red"},
    10: {"score": +2, "label": "Oct Reversal",    "bias": "Volatile",        "color": "yellow"},
    11: {"score": +7, "label": "Year-End Rally",  "bias": "Historically Strong", "color": "green"},
    12: {"score": +6, "label": "Santa Rally",     "bias": "Historically Strong", "color": "green"},
}


def seasonality() -> dict:
    """Current month's historical seasonal bias for US equities."""
    month = et_now().month
    s = _MONTHLY_SEASONALITY[month]
    return {
        "month":     month,
        "score_adj": s["score"],
        "label":     s["label"],
        "bias":      s["bias"],
        "color":     s["color"],
    }


# ─── Earnings Season ────────────────────────────────────────────────────────────
# Approximate windows when the bulk of S&P 500 companies report each quarter.
# Q4 → Jan/Feb, Q1 → Apr/May, Q2 → Jul/Aug, Q3 → Oct/Nov.
_EARNINGS_WINDOWS = [
    (1,  8, 2,  7,  "Q4"),
    (4,  7, 5,  2,  "Q1"),
    (7,  7, 8,  1,  "Q2"),
    (10, 7, 11, 1,  "Q3"),
]


def earnings_season() -> dict:
    """Return current or next earnings season status with gap-risk context."""
    today = et_now()
    year  = today.year

    for ms, ds, me, de, quarter in _EARNINGS_WINDOWS:
        start = datetime(year, ms, ds)
        end   = datetime(year, me, de)
        if start <= today <= end:
            days_left = (end.date() - today.date()).days
            return {
                "in_season":  True,
                "quarter":    quarter,
                "label":      f"{quarter} Earnings",
                "detail":     f"~{days_left}d remaining",
                "color":      "orange",
                "days_until": 0,
            }

    # Not currently in a season — find the next one
    candidates = []
    for yr in (year, year + 1):
        for ms, ds, me, de, quarter in _EARNINGS_WINDOWS:
            start = datetime(yr, ms, ds)
            if start.date() > today.date():
                candidates.append(((start.date() - today.date()).days, quarter))
    if candidates:
        days_until, quarter = min(candidates)
        return {
            "in_season":  False,
            "quarter":    quarter,
            "label":      f"{quarter} Earnings",
            "detail":     f"in {days_until}d",
            "color":      "yellow" if days_until <= 14 else "gray",
            "days_until": days_until,
        }
    return {"in_season": False, "label": "N/A", "color": "gray", "days_until": None}


# 2026–2027 FOMC meeting decision dates (day 2 of each meeting, when statement hits).
# Source: federalreserve.gov/monetarypolicy/fomccalendars.htm, checked 2026-12-31
# after the Fed revised 2027 on 2026-11-12. The Oct 26-27, 2027 meeting is a
# strategy meeting with no rate decision, so it is left out on purpose.
# Update annually when the Fed publishes a new schedule.
_FOMC_2026_2027 = [
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
    "2027-07-28", "2027-09-15", "2027-11-17",
]

# Last FOMC date in list — used to warn when coverage is running out.
_FOMC_LAST = _FOMC_2026_2027[-1]
_FOMC_EXPIRY_WARN_DAYS = 30


def fomc_proximity() -> dict:
    """Days until next FOMC decision + event-risk label."""
    today = et_now().date()

    # Warn when fewer than _FOMC_EXPIRY_WARN_DAYS of coverage remain.
    last_date = datetime.strptime(_FOMC_LAST, "%Y-%m-%d").date()
    if (last_date - today).days <= _FOMC_EXPIRY_WARN_DAYS:
        logger.warning(
            "FOMC calendar expires %s (%d days away). "
            "Update _FOMC_2026_2027 in data.py.",
            _FOMC_LAST,
            (last_date - today).days,
        )

    upcoming = [datetime.strptime(d, "%Y-%m-%d").date() for d in _FOMC_2026_2027]
    next_date = next((d for d in upcoming if d >= today), None)
    if not next_date:
        return {"days_until": None, "date": None,
                "label": "⚠ Calendar outdated", "color": "orange"}

    days = (next_date - today).days
    if days == 0:
        label, color = "FOMC TODAY", "red"
    elif days == 1:
        label, color = "FOMC Tomorrow", "red"
    elif days <= 3:
        label, color = f"{days}d to FOMC", "red"
    elif days <= 7:
        label, color = f"{days}d to FOMC", "orange"
    elif days <= 14:
        label, color = f"{days}d to FOMC", "yellow"
    else:
        label, color = f"{days}d to FOMC", "green"

    return {
        "days_until": days,
        "date": next_date.isoformat(),
        "date_pretty": next_date.strftime("%b %d"),
        "label": label,
        "color": color,
    }
