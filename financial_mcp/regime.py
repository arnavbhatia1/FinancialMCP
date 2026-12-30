"""Market regime detection using SPY and VIX data from yfinance.

Classifies the current market environment as one of:
BULL, BEAR, SIDEWAYS, HIGH_VOLATILITY, or CRASH.

Every public function catches exceptions internally and returns None or an
empty container -- callers never need to handle yfinance errors.
"""

import logging
from datetime import datetime, timedelta

from .market_data import yf_download
from .utils import safe_round

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Regime labels
# ---------------------------------------------------------------------------

REGIME_BULL = "BULL"
REGIME_BEAR = "BEAR"
REGIME_SIDEWAYS = "SIDEWAYS"
REGIME_HIGH_VOLATILITY = "HIGH_VOLATILITY"
REGIME_CRASH = "CRASH"

# ---------------------------------------------------------------------------
# Recommendations per regime
# ---------------------------------------------------------------------------

_RECOMMENDATIONS: dict[str, str] = {
    REGIME_BULL: (
        "Maintain equity exposure with a growth tilt. "
        "Consider trailing stops to protect gains."
    ),
    REGIME_SIDEWAYS: (
        "Favor income-generating strategies and sector rotation. "
        "Keep position sizes moderate."
    ),
    REGIME_HIGH_VOLATILITY: (
        "Favor defensive positions and increase cash allocation. "
        "Reduce leverage and tighten stop-losses."
    ),
    REGIME_BEAR: (
        "Prioritize capital preservation. Raise cash, favor defensive sectors, "
        "and consider hedging with inverse ETFs or put options."
    ),
    REGIME_CRASH: (
        "Extreme risk-off environment. Maximize cash, halt new equity purchases, "
        "and review all stop-losses immediately."
    ),
}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _classify_regime(score: int, crash_signal: int, volatility_signal: int) -> str:
    """Map the composite score to a regime label.

    A triggered crash signal always means CRASH. HIGH_VOLATILITY is only used
    when VIX itself is elevated; a weak market with a calm VIX is BEAR.
    """
    if crash_signal <= -3:
        return REGIME_CRASH
    if score >= 3:
        return REGIME_BULL
    if score < -3:
        return REGIME_BEAR
    if volatility_signal < 0 and score <= 0:
        return REGIME_HIGH_VOLATILITY
    if score <= -2:
        return REGIME_BEAR
    return REGIME_SIDEWAYS


def _window(days: int) -> dict:
    """Download bounds covering the last *days*, including today (end is exclusive)."""
    now = datetime.now()
    return {
        "start": (now - timedelta(days=days)).strftime("%Y-%m-%d"),
        "end": (now + timedelta(days=1)).strftime("%Y-%m-%d"),
    }


def _compute_signals(spy_close, vix_close) -> dict | None:
    """Compute all regime signals from SPY and VIX close-price Series.

    Returns a dict with keys: trend, momentum, volatility, breadth,
    crash_signal, and a details sub-dict, or None if the data is
    insufficient.
    """
    if spy_close is None or len(spy_close) < 200:
        logger.warning(
            "Insufficient SPY data for regime detection: need 200 days, got %s",
            len(spy_close) if spy_close is not None else 0,
        )
        return None

    if vix_close is None or vix_close.empty:
        logger.warning("VIX data is empty; cannot compute volatility signal")
        return None

    current_price = float(spy_close.iloc[-1])
    vix_current = float(vix_close.iloc[-1])

    # a) Trend: 50-day SMA vs 200-day SMA -----------------------------------
    sma_50 = float(spy_close.rolling(window=50).mean().iloc[-1])
    sma_200 = float(spy_close.rolling(window=200).mean().iloc[-1])

    if sma_200 == 0:
        trend_signal = 0
    else:
        sma_ratio = sma_50 / sma_200 - 1
        if sma_ratio > 0.01:
            trend_signal = 1
        elif sma_ratio < -0.01:
            trend_signal = -1
        else:
            trend_signal = 0

    # b) Momentum: 20-session return ---------------------------------------------
    price_20d_ago = float(spy_close.iloc[-21])
    return_20d = current_price / price_20d_ago - 1 if price_20d_ago else 0.0

    if return_20d > 0.05:
        momentum_signal = 2
    elif return_20d > 0:
        momentum_signal = 1
    elif return_20d < -0.05:
        momentum_signal = -2
    else:
        momentum_signal = -1

    # c) Volatility: VIX level -----------------------------------------------
    if vix_current < 15:
        volatility_signal = 1
        vix_level = "low"
    elif vix_current <= 25:
        volatility_signal = 0
        vix_level = "normal"
    elif vix_current <= 35:
        volatility_signal = -1
        vix_level = "high"
    else:
        volatility_signal = -2
        vix_level = "extreme"

    # d) Breadth proxy: distance from 52-week high ---------------------------
    high_52w = float(spy_close.iloc[-252:].max()) if len(spy_close) >= 252 else float(spy_close.max())
    if high_52w == 0:
        breadth_signal = 0
    else:
        distance = 1 - current_price / high_52w
        if distance <= 0.05:
            breadth_signal = 1
        elif distance <= 0.10:
            breadth_signal = 0
        elif distance <= 0.20:
            breadth_signal = -1
        else:
            breadth_signal = -2

    # e) Rate of decline: 5-day return (crash detection) ---------------------
    price_5d_ago = float(spy_close.iloc[-6])
    return_5d = current_price / price_5d_ago - 1 if price_5d_ago else 0.0

    crash_signal = -3 if return_5d < -0.07 else 0

    return {
        "signals": {
            "trend": trend_signal,
            "momentum": momentum_signal,
            "volatility": volatility_signal,
            "breadth": breadth_signal,
            "crash_signal": crash_signal,
        },
        "details": {
            "spy_price": safe_round(current_price),
            "spy_50sma": safe_round(sma_50),
            "spy_200sma": safe_round(sma_200),
            "spy_20d_return": safe_round(return_20d),
            "spy_52w_high": safe_round(high_52w),
            "spy_5d_return": safe_round(return_5d),
            "vix": safe_round(vix_current),
            "vix_level": vix_level,
        },
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def detect_regime() -> dict | None:
    """Classify the current market regime using SPY and VIX data.

    Fetches 1 year of daily data (to have enough history for the 200-day SMA)
    and computes trend, momentum, volatility, breadth, and crash signals.

    Returns a dict with keys: regime, score, signals, details, recommendation.
    Returns None on any data-fetching or computation failure.
    """
    try:
        # Fetch SPY and VIX together for efficiency. 400 days keeps a margin
        # above the 200 sessions the long average needs.
        data = yf_download(["SPY", "^VIX"], progress=False, **_window(400))

        if data.empty:
            logger.warning("yf.download returned empty data for SPY/VIX")
            return None

        # yf.download with multiple tickers returns multi-level columns.
        spy_close = data["Close"]["SPY"].dropna()
        vix_close = data["Close"]["^VIX"].dropna()

        result = _compute_signals(spy_close, vix_close)
        if result is None:
            return None

        signals = result["signals"]
        score = (
            signals["trend"]
            + signals["momentum"]
            + signals["volatility"]
            + signals["breadth"]
            + signals["crash_signal"]
        )
        regime = _classify_regime(score, signals["crash_signal"], signals["volatility"])

        return {
            "regime": regime,
            "score": score,
            "signals": signals,
            "details": result["details"],
            "recommendation": _RECOMMENDATIONS[regime],
        }
    except Exception:
        logger.exception("detect_regime failed")
        return None


def get_regime_history(months: int = 12) -> list[dict] | None:
    """Compute monthly regime classification for the last *months* months.

    For each month, uses the last trading day's available data to classify
    the regime. Requires enough history for the 200-day SMA, so fetches
    roughly months + 12 months of data.

    Returns a list of ``{month, regime, score}`` dicts, or None on failure.
    """
    try:
        months = max(1, months)
        # Need ~200 extra trading days for the SMA calculation.
        data = yf_download(
            ["SPY", "^VIX"], progress=False, **_window((months + 12) * 31)
        )

        if data.empty:
            logger.warning("yf.download returned empty data for regime history")
            return None

        spy_close = data["Close"]["SPY"].dropna()
        vix_close = data["Close"]["^VIX"].dropna()

        if len(spy_close) < 200:
            logger.warning(
                "Insufficient SPY history for regime_history: %d days", len(spy_close)
            )
            return None

        # Determine which calendar months fall in the requested window.
        results: list[dict] = []
        processed_months: set[str] = set()

        # Walk backwards through the SPY index to find the last trading day
        # of each month.
        for date in reversed(spy_close.index):
            month_key = date.strftime("%Y-%m")
            if month_key in processed_months:
                continue
            if len(processed_months) >= months:
                break

            # Slice data up to this date to simulate computing signals
            # as of month-end.
            spy_slice = spy_close.loc[:date]
            vix_slice = vix_close.loc[:date]

            if len(spy_slice) < 200:
                continue

            result = _compute_signals(spy_slice, vix_slice)
            if result is None:
                continue

            signals = result["signals"]
            score = (
                signals["trend"]
                + signals["momentum"]
                + signals["volatility"]
                + signals["breadth"]
                + signals["crash_signal"]
            )
            regime = _classify_regime(score, signals["crash_signal"], signals["volatility"])

            results.append({
                "month": month_key,
                "regime": regime,
                "score": score,
            })
            processed_months.add(month_key)

        # Return in chronological order.
        results.sort(key=lambda r: r["month"])
        return results
    except Exception:
        logger.exception("get_regime_history failed")
        return None


def get_vix_analysis() -> dict | None:
    """Analyse the VIX over the last year.

    Returns current level, 1-year statistics, a simple term-structure
    signal, and a qualitative fear/complacency label.
    Returns None on any data-fetching or computation failure.
    """
    try:
        data = yf_download(["^VIX", "^VIX3M"], progress=False, **_window(365))

        if data.empty:
            logger.warning("yf.download returned empty data for VIX analysis")
            return None

        closes = data["Close"]
        vix_close = closes["^VIX"].dropna()
        if vix_close.empty:
            return None

        current = float(vix_close.iloc[-1])
        high_1y = float(vix_close.max())
        low_1y = float(vix_close.min())
        mean_1y = float(vix_close.mean())

        # Percentile: fraction of past-year observations below the current level.
        percentile_1y = float((vix_close < current).sum() / len(vix_close))

        # Term structure: spot VIX against 3-month VIX. Spot below is the
        # normal upward slope (contango); spot above signals acute fear.
        vix_3m = None
        if "^VIX3M" in closes and not closes["^VIX3M"].dropna().empty:
            vix_3m = float(closes["^VIX3M"].dropna().iloc[-1])
        if vix_3m is None:
            term_structure = "unknown"
        else:
            term_structure = "contango" if current <= vix_3m else "backwardation"

        # Qualitative signal.
        if current < 12:
            signal = "complacent"
        elif current <= 20:
            signal = "normal"
        elif current <= 30:
            signal = "fearful"
        else:
            signal = "panic"

        return {
            "vix": safe_round(current),
            "current": safe_round(current),
            "vix_signal": signal,
            "signal": signal,
            "vix_1y_percentile": safe_round(percentile_1y * 100),
            "percentile_1y": safe_round(percentile_1y),
            "mean_1y": safe_round(mean_1y),
            "high_1y": safe_round(high_1y),
            "low_1y": safe_round(low_1y),
            "term_structure": term_structure,
            "vix_3m": safe_round(vix_3m),
        }
    except Exception:
        logger.exception("get_vix_analysis failed")
        return None
