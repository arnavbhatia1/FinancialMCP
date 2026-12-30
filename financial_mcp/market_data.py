"""yfinance wrapper for market data retrieval.

Every public function catches exceptions internally and returns None or an
empty container — callers never need to handle yfinance errors.
"""

import logging
import threading
import time
from statistics import median

import yfinance as yf

from .utils import TRADING_DAYS_PER_YEAR, as_number, safe_round

logger = logging.getLogger(__name__)

# Used only when Yahoo does not say what a symbol is.
_KNOWN_ETFS = {
    "SPY", "QQQ", "IVV", "VOO", "VTI", "VXUS", "BND", "AGG", "GLD", "SLV",
    "TLT", "IEF", "SHY", "VNQ", "SCHD", "VIG", "VYM", "IWM", "DIA", "EFA",
}
_BOND_ETFS = {"BND", "AGG", "TLT", "IEF", "SHY", "BNDX"}
_INTERNATIONAL_ETFS = {"VXUS", "VEA", "VWO", "EFA", "IEFA", "IEMG", "EEM", "BNDX"}

# ── Browser-impersonating session ─────────────────────────────────────────────
# Yahoo blocks requests whose TLS fingerprint looks like a bot/datacenter client,
# which is why yfinance works on a laptop but 429s on Streamlit Cloud / AWS / GCP.
# A curl_cffi session impersonating Chrome presents a real browser fingerprint,
# which is the standard remedy for cloud-host rate-limiting.
def _make_session():
    try:
        from curl_cffi import requests as cffi_requests
        return cffi_requests.Session(impersonate="chrome")
    except Exception as e:  # pragma: no cover - depends on optional dep
        logger.warning(
            "curl_cffi session unavailable (%s); yfinance will use its default "
            "session and may be rate-limited on cloud hosts", e
        )
        return None


_SESSION = _make_session()


def get_session():
    """The shared impersonating session (or None). For other modules' yf calls."""
    return _SESSION


def ticker(symbol: str):
    """Public: yf.Ticker using the impersonating session when available."""
    return _ticker(symbol)


def _ticker(symbol: str):
    """yf.Ticker using the impersonating session when available."""
    if _SESSION is not None:
        try:
            return yf.Ticker(symbol, session=_SESSION)
        except TypeError:
            pass
    return yf.Ticker(symbol)


# yf.download collects results in module globals, so concurrent calls can mix
# up each other's data.
_download_lock = threading.Lock()


def yf_download(*args, **kwargs):
    """yf.download routed through the impersonating session when available."""
    with _download_lock:
        return _download(*args, **kwargs)


def _download(*args, **kwargs):
    if _SESSION is not None and "session" not in kwargs:
        try:
            return yf.download(*args, session=_SESSION, **kwargs)
        except TypeError:
            pass
    return yf.download(*args, **kwargs)


# ── Tiny TTL cache ─────────────────────────────────────────────────────────────
# The bot rescans the same tickers every cycle and the UI re-queries on each
# interaction, so the same .info / history is fetched repeatedly. Caching for a
# short window slashes call volume — the main driver of rate-limiting.
_CACHE_TTL = 120  # seconds
_CACHE_MAX = 2000  # entries; a long-running server sees many symbols
_cache: dict = {}
_cache_lock = threading.Lock()


def _is_empty(value) -> bool:
    if value is None:
        return True
    empty = getattr(value, "empty", None)  # DataFrame
    return bool(empty) if empty is not None else not value


def _cached(key: str, producer):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < _CACHE_TTL:
            return hit[1]
    value = producer()
    # An empty answer is usually a transient failure; retry it next time.
    if not _is_empty(value):
        with _cache_lock:
            if len(_cache) >= _CACHE_MAX:
                # Insertion order is close enough to age order.
                for old in list(_cache)[: len(_cache) - _CACHE_MAX + 1]:
                    del _cache[old]
            _cache[key] = (now, value)
    return value


def _info(symbol: str) -> dict:
    """Cached, session-backed Ticker.info (the most rate-limited endpoint)."""
    return _cached(f"info:{symbol}", lambda: (_ticker(symbol).info or {})) or {}


def _history(symbol: str, period: str):
    """Cached, session-backed price history."""
    return _cached(f"hist:{symbol}:{period}", lambda: _ticker(symbol).history(period=period))


def get_history(symbol: str, period: str = "6mo", interval: str = "1d"):
    """Cached OHLCV history DataFrame for symbol, or None on failure."""
    try:
        # Daily history shares cache entries with _history (same key format).
        key = (
            f"hist:{symbol}:{period}"
            if interval == "1d"
            else f"hist:{symbol}:{period}:{interval}"
        )
        return _cached(
            key, lambda: _ticker(symbol).history(period=period, interval=interval)
        )
    except Exception:
        logger.exception("get_history failed for %s", symbol)
        return None

_FUNDAMENTALS_FIELD_MAP = {
    "trailingPE": "pe_ratio",
    "enterpriseToEbitda": "ev_to_ebitda",
    "priceToBook": "price_to_book",
    "dividendYield": "dividend_yield",
    "marketCap": "market_cap",
    "sector": "sector",
    "industry": "industry",
}


def get_fundamentals(symbol: str) -> dict | None:
    """Return key fundamental ratios for *symbol*, or None on failure.

    Returns a dict with keys: pe_ratio, ev_to_ebitda, price_to_book,
    dividend_yield, market_cap, sector, industry.
    """
    try:
        info = _info(symbol)
        if not info:
            return None

        result = {
            out_key: info.get(yf_key)
            for yf_key, out_key in _FUNDAMENTALS_FIELD_MAP.items()
        }

        for key in ("pe_ratio", "ev_to_ebitda", "price_to_book",
                    "dividend_yield", "market_cap"):
            result[key] = as_number(result[key])

        # If every value came back None the ticker is likely invalid.
        if all(v is None for v in result.values()):
            return None

        return result
    except Exception:
        logger.exception("get_fundamentals failed for %s", symbol)
        return None


def get_current_price(symbol: str, fresh: bool = False) -> float | None:
    """Return the latest price for *symbol*, or None on failure.

    History first — the chart endpoint stays reachable from cloud IPs even when
    the .info/quote endpoint is rate-limited. ``fresh=True`` skips the cache.
    """
    try:
        if fresh:
            with _cache_lock:
                _cache.pop(f"hist:{symbol}:1d", None)
                _cache.pop(f"info:{symbol}", None)

        hist = _history(symbol, "1d")
        if hist is not None and not hist.empty:
            closes = hist["Close"].dropna()
            if not closes.empty:
                return float(closes.iloc[-1])

        return as_number(_info(symbol).get("currentPrice"))
    except Exception:
        logger.exception("get_current_price failed for %s", symbol)
        return None


def get_corporate_actions(symbol: str, since: str) -> list[tuple[str, float, float]]:
    """(date, dividend per share, split ratio) for events after *since*, oldest first."""
    try:
        def fetch():
            frame = _ticker(symbol).actions
            rows = [] if frame is None else [
                (
                    day.strftime("%Y-%m-%d"),
                    as_number(row.get("Dividends")) or 0.0,
                    as_number(row.get("Stock Splits")) or 0.0,
                )
                for day, row in frame.iterrows()
            ]
            # Wrapped so "no events" is cached too, and not refetched each time.
            return ("ok", sorted(rows))

        return [a for a in _cached(f"actions:{symbol}", fetch)[1] if a[0] > since]
    except Exception:
        logger.exception("get_corporate_actions failed for %s", symbol)
        return []


def get_asset_profile(symbol: str) -> dict:
    """What a symbol is: asset_type, sector, company_name, geography, currency."""
    try:
        info = _info(symbol)
    except Exception:
        logger.exception("get_asset_profile failed for %s", symbol)
        info = {}

    quote_type = str(info.get("quoteType") or "").lower()
    asset_type = {"equity": "stock", "": "stock"}.get(quote_type, quote_type)
    if asset_type == "stock" and symbol in _KNOWN_ETFS:
        asset_type = "etf"

    country = info.get("country")
    abroad = symbol in _INTERNATIONAL_ETFS or (country and country != "United States")

    # Funds and crypto have no sector; name the risk class for stress tests.
    sector = info.get("sector")
    category = str(info.get("category") or "")
    if asset_type == "cryptocurrency":
        sector = "Cryptocurrency"
    elif asset_type in ("etf", "mutualfund") and (
        symbol in _BOND_ETFS
        or any(word in category for word in ("Bond", "Government", "Muni", "Treasury"))
    ):
        sector = "Bonds"

    return {
        "asset_type": asset_type,
        "sector": sector,
        "company_name": info.get("longName") or info.get("shortName"),
        "geography": "international" if abroad else "us",
        "currency": info.get("currency"),
    }


def get_momentum_signals(symbol: str) -> dict | None:
    """Return momentum / volatility metrics for *symbol*, or None on failure.

    Uses 6 months of daily history.  Returns a dict with keys:
    price_momentum_30d, price_momentum_90d, volatility,
    relative_strength (90-bar return minus SPY's), max_drawdown.
    """
    try:
        hist = _history(symbol, "6mo")
        if hist is None or hist.empty or len(hist) < 30:
            return None

        closes = hist["Close"].dropna()
        current = closes.iloc[-1]

        # -- momentum ----------------------------------------------------------
        def _return_over(series, bars: int):
            # A price *bars* sessions ago needs bars + 1 observations.
            if len(series) <= bars:
                return None
            return float(series.iloc[-1] / series.iloc[-(bars + 1)] - 1)

        momentum_30d = _return_over(closes, 30)
        momentum_90d = _return_over(closes, 90)

        # -- volatility (annualised 30-day rolling std of daily returns) -------
        daily_returns = closes.pct_change().dropna()
        rolling_std = daily_returns.rolling(window=30).std()
        volatility = (
            float(rolling_std.iloc[-1] * (TRADING_DAYS_PER_YEAR ** 0.5))
            if len(rolling_std) >= 30 and rolling_std.iloc[-1] is not None
            else None
        )

        # -- relative strength: 90-bar return in excess of SPY's --------------
        relative_strength = None
        if momentum_90d is not None:
            try:
                spy_hist = _history("SPY", "6mo")
                spy_return = _return_over(spy_hist["Close"].dropna(), 90)
                if spy_return is not None:
                    relative_strength = momentum_90d - spy_return
            except Exception:
                logger.debug("SPY fetch failed; relative_strength will be None")

        # -- max drawdown ------------------------------------------------------
        running_max = closes.cummax()
        drawdowns = (closes - running_max) / running_max
        max_drawdown = float(drawdowns.min())

        return {
            "price_momentum_30d": safe_round(momentum_30d),
            "price_momentum_90d": safe_round(momentum_90d),
            "volatility": safe_round(volatility),
            "relative_strength": safe_round(relative_strength),
            "max_drawdown": safe_round(max_drawdown),
        }
    except Exception:
        logger.exception("get_momentum_signals failed for %s", symbol)
        return None


def get_batch_prices(symbols: list[str]) -> dict[str, float]:
    """Return the latest close for each symbol from a single batched download.

    One ``yf.download`` call covers the whole list, so scoring a 25-symbol
    universe costs one network round-trip for prices instead of N. Symbols with
    no data are simply omitted. Falls back to per-symbol lookup only for the
    handful that the batch misses.
    """
    symbols = [s for s in dict.fromkeys(s.upper() for s in symbols)]  # dedupe, keep order
    if not symbols:
        return {}

    prices: dict[str, float] = {}
    try:
        df = yf_download(symbols, period="2d", progress=False, group_by="column")
        if df is not None and not df.empty:
            close = df["Close"] if "Close" in df.columns else None
            if close is not None:
                # Multi-symbol → DataFrame of symbol columns; single → Series.
                if hasattr(close, "columns"):
                    for sym in close.columns:
                        series = close[sym].dropna()
                        if not series.empty:
                            prices[str(sym).upper()] = float(series.iloc[-1])
                else:
                    series = close.dropna()
                    if not series.empty:
                        prices[symbols[0]] = float(series.iloc[-1])
    except Exception:
        logger.exception("get_batch_prices: batch download failed")

    # Backfill any symbols the batch didn't cover (rare; e.g. odd tickers).
    for sym in symbols:
        if sym not in prices:
            p = get_current_price(sym)
            if p is not None:
                prices[sym] = p
    return prices


def get_batch_fundamentals(symbols: list[str]) -> dict[str, dict]:
    """Return fundamentals for each symbol in *symbols*.

    Symbols whose lookup returns None are silently omitted from the result.
    """
    results: dict[str, dict] = {}
    for symbol in symbols:
        try:
            data = get_fundamentals(symbol)
            if data is not None:
                results[symbol] = data
        except Exception:
            # get_fundamentals already logs; this is a defensive belt.
            logger.exception("get_batch_fundamentals: unexpected error for %s", symbol)
    return results


def get_sector_medians(batch_fundamentals: dict[str, dict]) -> dict[str, dict]:
    """Compute median PE and EV/EBITDA per sector from *batch_fundamentals*.

    Returns ``{sector: {"median_pe": ..., "median_ev_ebitda": ...}}``.
    Sectors with no valid data points for a metric will have that metric
    set to None.
    """
    sector_groups: dict[str, list[dict]] = {}
    for data in batch_fundamentals.values():
        sector = data.get("sector")
        if sector is None:
            continue
        sector_groups.setdefault(sector, []).append(data)

    def _median(entries, key):
        values = [e[key] for e in entries if (e.get(key) or 0) > 0]
        return safe_round(median(values)) if values else None

    result: dict[str, dict] = {}
    for sector, entries in sector_groups.items():
        result[sector] = {
            "median_pe": _median(entries, "pe_ratio"),
            "median_ev_ebitda": _median(entries, "ev_to_ebitda"),
            "count": len(entries),
        }
    return result


