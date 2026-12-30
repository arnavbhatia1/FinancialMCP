"""FinancialMCP — MCP server for AI-powered stock market intelligence."""

import argparse
import functools
import inspect
import json
import logging
import math
import os
import re
import sys
from pathlib import Path

import anyio
import yaml
from mcp.server.fastmcp import FastMCP

# Ensure package is importable when run as a script
_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _root not in sys.path:
    sys.path.insert(0, _root)

from financial_mcp import market_data, engine, db, broker, portfolio, risk
from financial_mcp import sec_edgar, fred, cftc, trends, treasury, regime, anomaly
from financial_mcp import technicals, company
from financial_mcp.utils import as_number, normalize_symbol, parse_symbols

logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────

# Baseline config so a pip-installed server works with no config.yaml present.
# A config file (if found) is shallow-merged on top of this.
DEFAULT_CONFIG: dict = {
    "server": {"host": "127.0.0.1", "port": 8520, "name": "financial-mcp"},
    "database": {"path": ""},  # resolved separately; see _resolve_db_path
    "scoring": {"buy_threshold": 65, "sell_threshold": 35},
    "position_limits": {
        "conservative": {"max_position": 0.05, "min_cash": 0.20},
        "moderate": {"max_position": 0.08, "min_cash": 0.10},
        "aggressive": {"max_position": 0.12, "min_cash": 0.05},
    },
}


def _load_config() -> dict:
    """Load config.yaml if present, merged over DEFAULT_CONFIG.

    Search order: $FINANCIAL_MCP_CONFIG, then the source checkout. The working
    directory is not searched: it belongs to whatever app launched the server.
    """
    candidates = [
        os.environ.get("FINANCIAL_MCP_CONFIG"),
        os.path.join(_root, "config.yaml"),
    ]
    loaded: dict = {}
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            try:
                with open(candidate) as f:
                    loaded = yaml.safe_load(f) or {}
            except (OSError, yaml.YAMLError):
                logger.exception("Ignoring unreadable config %s", candidate)
            if not isinstance(loaded, dict):
                logger.error("Ignoring config %s: not a mapping", candidate)
                loaded = {}
            break

    # Shallow merge: file sections override default sections wholesale.
    merged = {k: dict(v) if isinstance(v, dict) else v for k, v in DEFAULT_CONFIG.items()}
    for key, value in loaded.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    return merged


def _resolve_db_path(config: dict) -> str:
    """Pick a writable SQLite path.

    Precedence: $FINANCIAL_MCP_DB_PATH > absolute config path > ~/.financial-mcp/.
    Never defaults under site-packages, which is typically read-only when the
    package is pip-installed.
    """
    env_path = os.environ.get("FINANCIAL_MCP_DB_PATH")
    if env_path:
        return os.path.expanduser(env_path)

    cfg_path = (config.get("database") or {}).get("path") or ""
    if cfg_path and os.path.isabs(cfg_path):
        return cfg_path

    return str(Path.home() / ".financial-mcp" / "financial_mcp.db")


_config = _load_config()
_server_cfg = _config.get("server", {})

# Resolve a writable DB path and initialize. Guarded so that, even if the
# location is unwritable, the read-only market/macro tools still load.
_db_path = _resolve_db_path(_config)
db.set_db_path(_db_path)
try:
    db.init_db()
except Exception:
    logger.exception("Could not initialize database at %s; "
                     "portfolio/trading tools will be unavailable", _db_path)

# ── MCP Server ────────────────────────────────────────────────────────────────

# log_level flows through to uvicorn's access logger; default WARNING so the
# SSE server doesn't print a line per tool call. Set FINANCIAL_MCP_LOG_LEVEL=DEBUG
# (or INFO) to see request traffic.
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _log_level_name(value: str, default: str) -> str:
    return value.upper() if value.upper() in _LOG_LEVELS else default


mcp = FastMCP(
    _server_cfg.get("name", "financial-mcp"),
    host=os.environ.get("FINANCIAL_MCP_HOST") or _server_cfg.get("host", "127.0.0.1"),
    port=int(os.environ.get("FINANCIAL_MCP_PORT") or _server_cfg.get("port", 8520)),
    log_level=_log_level_name(os.environ.get("FINANCIAL_MCP_LOG_LEVEL", ""), "WARNING"),
)


# Yahoo tickers: letters and digits, with "." "-" "=" "^" for classes,
# exchanges, FX, futures and indexes.
_SYMBOL = re.compile(r"\^?[A-Z0-9][A-Z0-9.\-=&]{0,19}")
# Out-of-range counts are clamped, not sent to a data source.
_BOUNDS = {"count": (1, 100), "limit": (1, 10000), "days": (1, 36500), "months": (1, 360)}
_REQUIRED_TEXT = ("market", "query", "country")


def _checked(fn):
    """Validate and bound arguments before the tool body sees them."""
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def run(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        for name, value in bound.arguments.items():
            if name == "symbol" and not _SYMBOL.fullmatch(normalize_symbol(value)):
                return _error(fn.__name__, f"Invalid symbol: {value[:40]!r}")
            if name in _REQUIRED_TEXT and not value.strip():
                return _error(fn.__name__, f"{name} is required")
            if name in _BOUNDS:
                low, high = _BOUNDS[name]
                bound.arguments[name] = max(low, min(value, high))
        return fn(*bound.args, **bound.kwargs)

    return run


def _tool(fn):
    """Register *fn* to run in a worker thread.

    Tools block on network calls; on the event loop, one slow scan would stall
    every other request. The checked synchronous function is returned for
    direct use.
    """
    fn = _checked(fn)

    @functools.wraps(fn)
    async def run(*args, **kwargs):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

    mcp.tool()(run)
    return fn


# ── Helpers ───────────────────────────────────────────────────────────────────

def _clean(obj):
    """Make *obj* valid JSON: NaN/Infinity become null, numpy scalars unwrap."""
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if hasattr(obj, "item") and getattr(obj, "ndim", None) == 0:
        obj = obj.item()
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


def _json(obj) -> str:
    """Serialize to strict JSON."""
    return json.dumps(_clean(obj), default=str, allow_nan=False)


def _error(tool_name: str, msg: str) -> str:
    return _json({"error": msg, "tool": tool_name})


def _reply(tool_name: str, data: dict) -> str:
    """JSON for *data*, naming the tool when a data source reported an error."""
    return _error(tool_name, data["error"]) if "error" in data else _json(data)


def _parse_symbols(symbols: str) -> list[str] | None:
    """Parse a comma-separated symbol string into a cleaned list, or None if empty."""
    return parse_symbols(symbols) or None


def _parse_sentiment(sentiment: str) -> float | None:
    """Accept '75' or '{"score": 75}'; None when empty."""
    if not sentiment.strip():
        return None
    try:
        value = json.loads(sentiment)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, dict):
        value = value.get("score")
    number = None if isinstance(value, bool) else as_number(value)
    if number is None or not 0 <= number <= 100:
        raise ValueError(
            'sentiment must be a number from 0 to 100, or JSON like {"score": 75}'
        )
    return number


# ── Analysis & Scoring Tools ─────────────────────────────────────────────────

@_tool
def analyze_ticker(symbol: str) -> str:
    """Full analysis of a ticker: fundamentals, momentum, and composite score."""
    try:
        symbol = normalize_symbol(symbol)
        fundamentals = market_data.get_fundamentals(symbol)
        momentum = market_data.get_momentum_signals(symbol)
        price = market_data.get_current_price(symbol)

        if fundamentals is None and momentum is None and price is None:
            return _error("analyze_ticker", f"No data available for {symbol}")

        batch = market_data.get_batch_fundamentals([symbol])
        sector_medians = market_data.get_sector_medians(batch)
        all_momentum = [momentum] if momentum else []

        score_result = engine.score_ticker(
            symbol=symbol,
            fundamentals=fundamentals,
            momentum=momentum,
            all_momentum=all_momentum,
            sector_medians=sector_medians,
            config=_config,
        )

        return _json({
            "symbol": symbol,
            "price": price,
            "fundamentals": fundamentals,
            "momentum": momentum,
            "score": score_result,
        })
    except Exception as e:
        logger.exception("analyze_ticker failed for %s", symbol)
        return _error("analyze_ticker", str(e))


@_tool
def scan_universe(symbols: str) -> str:
    """Score a list of tickers and return them ranked by composite score.

    Args:
        symbols: Comma-separated list of ticker symbols (e.g. "AAPL,MSFT,GOOGL").
    """
    try:
        symbol_list = _parse_symbols(symbols)
        if not symbol_list:
            return _error("scan_universe", "No symbols provided")

        scores = engine.score_universe(
            symbols=symbol_list,
            config=_config,
        )
        scored = {s["symbol"] for s in scores}
        return _json({
            "count": len(scores),
            "scores": scores,
            "unavailable": [s for s in symbol_list if s not in scored],
        })
    except Exception as e:
        logger.exception("scan_universe failed")
        return _error("scan_universe", str(e))


@_tool
def get_fundamentals(symbol: str) -> str:
    """Get fundamental metrics for a ticker: PE, EV/EBITDA, P/B, dividend yield, market cap, sector."""
    try:
        symbol = normalize_symbol(symbol)
        data = market_data.get_fundamentals(symbol)
        if data is None:
            return _error("get_fundamentals", f"No fundamentals for {symbol}")
        return _json(data)
    except Exception as e:
        logger.exception("get_fundamentals failed for %s", symbol)
        return _error("get_fundamentals", str(e))


@_tool
def get_momentum(symbol: str) -> str:
    """Get momentum signals: 30/90-bar price momentum, volatility, relative strength (excess return vs SPY), max drawdown."""
    try:
        symbol = normalize_symbol(symbol)
        data = market_data.get_momentum_signals(symbol)
        if data is None:
            return _error("get_momentum", f"No momentum data for {symbol}")
        return _json(data)
    except Exception as e:
        logger.exception("get_momentum failed for %s", symbol)
        return _error("get_momentum", str(e))


@_tool
def get_price(symbol: str) -> str:
    """Get the current price for a ticker symbol."""
    try:
        symbol = normalize_symbol(symbol)
        price = market_data.get_current_price(symbol)
        if price is None:
            return _error("get_price", f"No price data for {symbol}")
        return _json({"symbol": symbol, "price": price})
    except Exception as e:
        logger.exception("get_price failed for %s", symbol)
        return _error("get_price", str(e))


@_tool
def score_ticker(symbol: str, sentiment: str = "") -> str:
    """Score a single ticker (0-100) with component breakdown.

    Args:
        symbol: Ticker symbol.
        sentiment: Optional 0-100 sentiment, as a number or JSON ('{"score": 75}').
    """
    try:
        symbol = normalize_symbol(symbol)
        fundamentals = market_data.get_fundamentals(symbol)
        momentum = market_data.get_momentum_signals(symbol)
        batch = market_data.get_batch_fundamentals([symbol])
        sector_medians = market_data.get_sector_medians(batch)
        all_momentum = [momentum] if momentum else []

        sentiment_score = _parse_sentiment(sentiment)
        if fundamentals is None and momentum is None:
            return _error("score_ticker", f"No data available for {symbol}")

        result = engine.score_ticker(
            symbol=symbol,
            fundamentals=fundamentals,
            momentum=momentum,
            all_momentum=all_momentum,
            sector_medians=sector_medians,
            config=_config,
            sentiment=sentiment_score,
        )
        return _json(result)
    except Exception as e:
        logger.exception("score_ticker failed for %s", symbol)
        return _error("score_ticker", str(e))


# ── Price Action & Technicals Tools ──────────────────────────────────────────

@_tool
def get_price_history(symbol: str, period: str = "3mo", interval: str = "1d") -> str:
    """Get OHLCV price bars for a ticker.

    Args:
        symbol: Ticker symbol.
        period: One of 1d, 5d, 1mo, 3mo, 6mo, 1y, 2y, 5y, max.
        interval: One of 1m, 5m, 15m, 30m, 1h, 1d, 1wk, 1mo (intraday intervals only work for short periods).
    """
    try:
        symbol = normalize_symbol(symbol)
        data = technicals.get_price_history(symbol, period, interval)
        if data is None:
            return _error("get_price_history", f"No price history for {symbol}")
        return _reply("get_price_history", data)
    except Exception as e:
        logger.exception("get_price_history failed for %s", symbol)
        return _error("get_price_history", str(e))


@_tool
def get_technical_indicators(symbol: str) -> str:
    """Get technical indicators for a ticker: RSI, MACD, SMAs (20/50/200), Bollinger Bands, ATR, 52-week levels, volume ratio — plus a plain-English summary of the signals."""
    try:
        symbol = normalize_symbol(symbol)
        data = technicals.get_technical_indicators(symbol)
        if data is None:
            return _error("get_technical_indicators", f"Not enough history for {symbol}")
        return _json(data)
    except Exception as e:
        logger.exception("get_technical_indicators failed for %s", symbol)
        return _error("get_technical_indicators", str(e))


@_tool
def get_sector_performance() -> str:
    """Get performance of all 11 S&P sector ETFs vs SPY over 1d/5d/1mo/3mo, ranked, with leaders and laggards — a one-call view of sector rotation."""
    try:
        data = technicals.get_sector_performance()
        if data is None:
            return _error("get_sector_performance", "Could not fetch sector data")
        return _json(data)
    except Exception as e:
        logger.exception("get_sector_performance failed")
        return _error("get_sector_performance", str(e))


# ── Company Intelligence Tools ───────────────────────────────────────────────

@_tool
def get_ticker_news(symbol: str, count: int = 10) -> str:
    """Get the latest news headlines for a ticker with publisher, date, and summary.

    Args:
        symbol: Ticker symbol.
        count: Max headlines to return.
    """
    try:
        symbol = normalize_symbol(symbol)
        data = company.get_ticker_news(symbol, count)
        if data is None:
            return _error("get_ticker_news", f"Could not fetch news for {symbol}")
        return _json(data)
    except Exception as e:
        logger.exception("get_ticker_news failed for %s", symbol)
        return _error("get_ticker_news", str(e))


@_tool
def get_earnings_info(symbol: str) -> str:
    """Get earnings data for a ticker: next earnings date, EPS estimate, and recent quarters' estimate vs actual with surprise %. Critical before holding through an earnings event."""
    try:
        symbol = normalize_symbol(symbol)
        data = company.get_earnings_info(symbol)
        if data is None:
            return _error("get_earnings_info", f"No earnings data for {symbol}")
        return _json(data)
    except Exception as e:
        logger.exception("get_earnings_info failed for %s", symbol)
        return _error("get_earnings_info", str(e))


@_tool
def get_analyst_ratings(symbol: str) -> str:
    """Get analyst price targets (mean/high/low), upside vs current price, consensus recommendation, and the monthly recommendation trend."""
    try:
        symbol = normalize_symbol(symbol)
        data = company.get_analyst_ratings(symbol)
        if data is None:
            return _error("get_analyst_ratings", f"No analyst data for {symbol}")
        return _json(data)
    except Exception as e:
        logger.exception("get_analyst_ratings failed for %s", symbol)
        return _error("get_analyst_ratings", str(e))


@_tool
def get_options_snapshot(symbol: str, expiry: str = "") -> str:
    """Get an options-market snapshot for a ticker: put/call volume and open-interest ratios, ATM implied volatility, and max pain for one expiry.

    Args:
        symbol: Ticker symbol.
        expiry: Optional expiry date (YYYY-MM-DD). Defaults to the nearest expiry.
    """
    try:
        symbol = normalize_symbol(symbol)
        data = company.get_options_snapshot(symbol, expiry.strip())
        if data is None:
            return _error("get_options_snapshot", f"No options data for {symbol}")
        return _reply("get_options_snapshot", data)
    except Exception as e:
        logger.exception("get_options_snapshot failed for %s", symbol)
        return _error("get_options_snapshot", str(e))


# ── SEC EDGAR Tools ───────────────────────────────────────────────────────────

@_tool
def get_sec_filings(symbol: str, filing_type: str = "10-K", count: int = 5) -> str:
    """Get recent SEC filings for a company.

    Args:
        symbol: Ticker symbol.
        filing_type: Filing type (10-K, 10-Q, 8-K, etc).
        count: Number of filings to return.
    """
    try:
        symbol = normalize_symbol(symbol)
        filings = sec_edgar.get_filings(symbol, filing_type, count)
        if filings is None:
            return _error("get_sec_filings",
                          f"No filings found for {symbol}." + sec_edgar.failure_hint())
        return _json({"symbol": symbol, "filing_type": filing_type, "filings": filings})
    except Exception as e:
        logger.exception("get_sec_filings failed")
        return _error("get_sec_filings", str(e))


@_tool
def get_insider_trades(symbol: str, days: int = 90) -> str:
    """Get recent insider trading filings (Forms 3/4/5) for a company.

    Args:
        symbol: Ticker symbol.
        days: Look back this many days.
    """
    try:
        symbol = normalize_symbol(symbol)
        trades = sec_edgar.get_insider_trades(symbol, days)
        if trades is None:
            return _error("get_insider_trades",
                          f"No insider trades found for {symbol}." + sec_edgar.failure_hint())
        return _json({"symbol": symbol, "insider_trades": trades})
    except Exception as e:
        logger.exception("get_insider_trades failed")
        return _error("get_insider_trades", str(e))


@_tool
def search_sec_filings(query: str, filing_type: str = "", count: int = 10) -> str:
    """Search SEC EDGAR full-text for filings matching a query.

    Args:
        query: Search text (company name, keyword, ticker).
        filing_type: Optional filter (10-K, 10-Q, 8-K, etc). Empty for all types.
        count: Max results.
    """
    try:
        ft = filing_type.strip() or None
        results = sec_edgar.search_filings(query, filing_type=ft, count=count)
        if results is None:
            return _error("search_sec_filings",
                          f"No results for '{query}'." + sec_edgar.failure_hint())
        return _json({"query": query, "count": len(results), "filings": results})
    except Exception as e:
        logger.exception("search_sec_filings failed")
        return _error("search_sec_filings", str(e))


# ── FRED Macro Tools ─────────────────────────────────────────────────────────

@_tool
def get_economic_indicator(series_id: str, limit: int = 100) -> str:
    """Get economic data from FRED (Federal Reserve). Common series: GDP, CPIAUCSL, UNRATE, FEDFUNDS, DFF, T10Y2Y, VIXCLS.

    Args:
        series_id: FRED series ID.
        limit: Number of observations.
    """
    try:
        data = fred.get_series(series_id.upper().strip(), limit=limit)
        if data is None:
            return _error("get_economic_indicator", f"No data for {series_id}")
        return _reply("get_economic_indicator", data)
    except Exception as e:
        logger.exception("get_economic_indicator failed")
        return _error("get_economic_indicator", str(e))


@_tool
def get_yield_curve() -> str:
    """Get the current US Treasury yield curve with inversion detection."""
    try:
        data = fred.get_yield_curve()
        if data is None:
            return _error("get_yield_curve", "Could not fetch yield curve")
        return _reply("get_yield_curve", data)
    except Exception as e:
        logger.exception("get_yield_curve failed")
        return _error("get_yield_curve", str(e))


@_tool
def get_economic_snapshot() -> str:
    """Get a snapshot of key economic indicators: GDP, CPI, unemployment, fed funds, VIX, credit spreads."""
    try:
        data = fred.get_economic_snapshot()
        if data is None:
            return _error("get_economic_snapshot", "Could not fetch economic snapshot")
        return _reply("get_economic_snapshot", data)
    except Exception as e:
        logger.exception("get_economic_snapshot failed")
        return _error("get_economic_snapshot", str(e))


@_tool
def search_fred_series(query: str, limit: int = 10) -> str:
    """Search FRED for economic data series by keyword — use this to find the right series ID before calling get_economic_indicator.

    Args:
        query: Free-text search (e.g. 'consumer price index', 'mortgage rate').
        limit: Max results.
    """
    try:
        results = fred.search_series(query, limit=limit)
        if results is None:
            return _error("search_fred_series", f"Search failed for '{query}'")
        if results and "error" in results[0]:
            return _error("search_fred_series", results[0]["error"])
        reply = {"query": query, "count": len(results), "results": results}
        if not fred._check_api_key():
            reply["source"] = "built-in list of common series"
        return _json(reply)
    except Exception as e:
        logger.exception("search_fred_series failed")
        return _error("search_fred_series", str(e))


# ── CFTC COT Tools ───────────────────────────────────────────────────────────

@_tool
def get_futures_positioning(market: str, limit: int = 10) -> str:
    """Get CFTC Commitments of Traders data showing how commercials and speculators are positioned.

    Args:
        market: Market name (e.g. GOLD, CRUDE OIL, E-MINI S&P 500, BITCOIN, EURO FX, CORN).
        limit: Number of weekly reports.
    """
    try:
        data = cftc.get_positioning(market, limit)
        if data is None:
            return _error("get_futures_positioning", f"No COT data for '{market}'")
        return _json(data)
    except Exception as e:
        logger.exception("get_futures_positioning failed")
        return _error("get_futures_positioning", str(e))


@_tool
def get_smart_money_signal(market: str) -> str:
    """Get a bullish/bearish/neutral signal based on commercial hedger positioning (the 'smart money').

    Args:
        market: Market name (e.g. GOLD, CRUDE OIL, E-MINI S&P 500).
    """
    try:
        data = cftc.get_smart_money_signal(market)
        if data is None:
            return _error("get_smart_money_signal", f"Could not compute signal for '{market}'")
        return _json(data)
    except Exception as e:
        logger.exception("get_smart_money_signal failed")
        return _error("get_smart_money_signal", str(e))


# ── Google Trends Tools ──────────────────────────────────────────────────────

@_tool
def get_search_trends(keywords: str, timeframe: str = "today 3-m") -> str:
    """Get Google Trends search interest over time. Useful as a leading indicator for market sentiment.

    Args:
        keywords: Comma-separated keywords (max 5). E.g. "recession,stock market,buy stocks".
        timeframe: Time range: 'now 7-d', 'today 1-m', 'today 3-m', 'today 12-m', 'today 5-y'.
    """
    try:
        kw_list = [k.strip() for k in keywords.split(",") if k.strip()]
        if not kw_list:
            return _error("get_search_trends", "No keywords provided")
        if len(kw_list) > 5:
            return _error("get_search_trends", "Google Trends compares at most 5 keywords")
        if timeframe not in trends.VALID_TIMEFRAMES:
            return _error("get_search_trends", "Invalid timeframe. Use one of: "
                          + ", ".join(sorted(trends.VALID_TIMEFRAMES)))
        data = trends.get_search_interest(kw_list, timeframe)
        if data is None:
            return _error("get_search_trends", "Could not fetch trends data")
        return _json(data)
    except Exception as e:
        logger.exception("get_search_trends failed")
        return _error("get_search_trends", str(e))


@_tool
def get_trending_searches(country: str = "united_states") -> str:
    """Get currently trending Google searches for a country."""
    try:
        data = trends.get_trending_searches(country)
        if data is None:
            return _error("get_trending_searches", "Could not fetch trending searches")
        return _json({"country": country, "trending": data})
    except Exception as e:
        logger.exception("get_trending_searches failed")
        return _error("get_trending_searches", str(e))


# ── Treasury Tools ───────────────────────────────────────────────────────────

@_tool
def get_treasury_rates(days: int = 30) -> str:
    """Get US Treasury average interest rates (monthly data).

    Args:
        days: Include months dated within this many days; the latest month is always included.
    """
    try:
        data = treasury.get_treasury_rates(days)
        if data is None:
            return _error("get_treasury_rates", "Could not fetch treasury rates")
        return _json(data)
    except Exception as e:
        logger.exception("get_treasury_rates failed")
        return _error("get_treasury_rates", str(e))


@_tool
def get_treasury_yield_curve(days: int = 5) -> str:
    """Get daily Treasury yield curve data (1mo through 30yr maturities)."""
    try:
        data = treasury.get_yield_curve_daily(days)
        if data is None:
            return _error("get_treasury_yield_curve", "Could not fetch yield curve")
        return _json({"days": days, "curves": data})
    except Exception as e:
        logger.exception("get_treasury_yield_curve failed")
        return _error("get_treasury_yield_curve", str(e))


@_tool
def get_treasury_auctions(security_type: str = "", days: int = 30) -> str:
    """Get recent Treasury auction results.

    Args:
        security_type: Optional filter: 'Bill', 'Note', 'Bond', 'TIPS' or 'FRN'. Empty for all.
        days: Look back this many days; announced upcoming auctions are included.
    """
    try:
        st = security_type.strip() or None
        data = treasury.get_treasury_auctions(st, days)
        if data is None:
            return _error("get_treasury_auctions", "Could not fetch auctions")
        return _json({"count": len(data), "auctions": data})
    except ValueError as e:
        return _error("get_treasury_auctions", str(e))
    except Exception as e:
        logger.exception("get_treasury_auctions failed")
        return _error("get_treasury_auctions", str(e))


# ── Market Regime Tools ──────────────────────────────────────────────────────

@_tool
def get_market_brief() -> str:
    """One-call market situational awareness: regime (BULL/BEAR/...), VIX analysis, sector rotation (leaders/laggards), and the Treasury yield curve. Each section degrades independently if its data source is down — call this first to orient before deeper analysis."""
    try:
        brief: dict = {}

        try:
            brief["regime"] = regime.detect_regime()
        except Exception:
            logger.exception("market_brief: regime failed")
            brief["regime"] = None

        try:
            brief["vix"] = regime.get_vix_analysis()
        except Exception:
            logger.exception("market_brief: vix failed")
            brief["vix"] = None

        try:
            brief["sectors"] = technicals.get_sector_performance()
        except Exception:
            logger.exception("market_brief: sectors failed")
            brief["sectors"] = None

        try:
            curves = treasury.get_yield_curve_daily(1)
            brief["yield_curve"] = curves[0] if curves else None
        except Exception:
            logger.exception("market_brief: yield curve failed")
            brief["yield_curve"] = None

        if all(v is None for v in brief.values()):
            return _error("get_market_brief", "All market data sources unavailable")

        unavailable = [k for k, v in brief.items() if v is None]
        if unavailable:
            brief["unavailable"] = unavailable
        return _json(brief)
    except Exception as e:
        logger.exception("get_market_brief failed")
        return _error("get_market_brief", str(e))


@_tool
def detect_market_regime() -> str:
    """Classify current market regime: BULL, BEAR, SIDEWAYS, HIGH_VOLATILITY, or CRASH. Uses SPY and VIX signals."""
    try:
        data = regime.detect_regime()
        if data is None:
            return _error("detect_market_regime", "Could not detect regime")
        return _json(data)
    except Exception as e:
        logger.exception("detect_market_regime failed")
        return _error("detect_market_regime", str(e))


@_tool
def get_regime_history(months: int = 12) -> str:
    """Get monthly market regime classification for the last N months.

    Args:
        months: Number of months of history.
    """
    try:
        data = regime.get_regime_history(months)
        if data is None:
            return _error("get_regime_history", "Could not compute regime history")
        return _json({"months": months, "history": data})
    except Exception as e:
        logger.exception("get_regime_history failed")
        return _error("get_regime_history", str(e))


@_tool
def get_vix_analysis() -> str:
    """Analyze VIX: current level, 1-year percentile, term structure, and fear signal."""
    try:
        data = regime.get_vix_analysis()
        if data is None:
            return _error("get_vix_analysis", "Could not analyze VIX")
        return _json(data)
    except Exception as e:
        logger.exception("get_vix_analysis failed")
        return _error("get_vix_analysis", str(e))


# ── Anomaly Scanner Tools ────────────────────────────────────────────────────

@_tool
def scan_anomalies(symbols: str = "", lookback_days: int = 30) -> str:
    """Scan for market anomalies: volume spikes, price gaps, 52-week extremes, volatility expansion, momentum divergence.

    Args:
        symbols: Comma-separated symbols. Empty uses 50 major tickers.
        lookback_days: Sessions that today is compared against (5-250).
    """
    try:
        sym_list = _parse_symbols(symbols)
        data = anomaly.scan_anomalies(sym_list, lookback_days)
        if data is None:
            return _error("scan_anomalies", "Could not fetch market data")
        return _json({"count": len(data), "anomalies": data})
    except Exception as e:
        logger.exception("scan_anomalies failed")
        return _error("scan_anomalies", str(e))


@_tool
def scan_volume_leaders(symbols: str = "", min_ratio: float = 2.0) -> str:
    """Find stocks with unusual volume (today's volume vs 20-day average).

    Args:
        symbols: Comma-separated symbols. Empty uses 50 major tickers.
        min_ratio: Minimum volume ratio to include (default 2x).
    """
    try:
        sym_list = _parse_symbols(symbols)
        data = anomaly.scan_volume_leaders(sym_list, min_ratio)
        if data is None:
            return _error("scan_volume_leaders", "Could not fetch market data")
        return _json({"count": len(data), "leaders": data})
    except Exception as e:
        logger.exception("scan_volume_leaders failed")
        return _error("scan_volume_leaders", str(e))


@_tool
def scan_gap_movers(symbols: str = "", min_gap_pct: float = 2.0) -> str:
    """Find stocks that gapped significantly at market open.

    Args:
        symbols: Comma-separated symbols. Empty uses 50 major tickers.
        min_gap_pct: Minimum gap percentage to include.
    """
    try:
        sym_list = _parse_symbols(symbols)
        data = anomaly.scan_gap_movers(sym_list, min_gap_pct)
        if data is None:
            return _error("scan_gap_movers", "Could not fetch market data")
        return _json({"count": len(data), "movers": data})
    except Exception as e:
        logger.exception("scan_gap_movers failed")
        return _error("scan_gap_movers", str(e))


# ── Portfolio & Trading Tools ────────────────────────────────────────────────

@_tool
def create_portfolio(
    starting_capital: float,
    risk_profile: str,
    investment_horizon: str,
    name: str = "Default",
) -> str:
    """Create a new paper trading portfolio.

    Args:
        starting_capital: Initial cash in USD (any positive amount).
        risk_profile: One of 'conservative', 'moderate', 'aggressive'.
        investment_horizon: One of 'short', 'medium', 'long'.
        name: Optional portfolio name.
    """
    try:
        pid = portfolio.create_portfolio(starting_capital, risk_profile, investment_horizon, name)
        port = db.get_portfolio(pid)
        return _json(port)
    except ValueError as e:
        return _error("create_portfolio", str(e))
    except Exception as e:
        logger.exception("create_portfolio failed")
        return _error("create_portfolio", str(e))


@_tool
def list_portfolios() -> str:
    """List every paper portfolio with its id, name, cash and profile — call this to find a portfolio_id."""
    try:
        ports = db.list_portfolios()
        return _json({"count": len(ports), "portfolios": ports})
    except Exception as e:
        logger.exception("list_portfolios failed")
        return _error("list_portfolios", str(e))


@_tool
def analyze_portfolio(portfolio_id: str) -> str:
    """Portfolio summary with holdings, allocations, performance, and risk."""
    try:
        summary = portfolio.get_summary(portfolio_id)
        if summary is None:
            return _error("analyze_portfolio", f"Portfolio {portfolio_id} not found")

        perf = portfolio.compute_performance(portfolio_id, summary["total_value"])
        stress = risk.compute_stress_score(
            summary["holdings"], summary["total_value"], _config
        )

        return _json({
            "portfolio": summary["portfolio"],
            "total_value": summary["total_value"],
            "holdings_value": summary["holdings_value"],
            "daily_change": summary["daily_change"],
            "daily_change_pct": summary["daily_change_pct"],
            "holdings": summary["holdings"],
            "sector_allocation": summary["sector_allocation"],
            "geo_allocation": summary["geo_allocation"],
            "performance": perf,
            "risk": stress,
        })
    except Exception as e:
        logger.exception("analyze_portfolio failed for %s", portfolio_id)
        return _error("analyze_portfolio", str(e))


@_tool
def get_holdings(portfolio_id: str) -> str:
    """List current holdings in a portfolio with values and metadata."""
    try:
        port = db.get_portfolio(portfolio_id)
        if port is None:
            return _error("get_holdings", f"Portfolio {portfolio_id} not found")
        holdings = portfolio.current_holdings(portfolio_id)
        return _json({"portfolio_id": portfolio_id, "count": len(holdings), "holdings": holdings})
    except Exception as e:
        logger.exception("get_holdings failed for %s", portfolio_id)
        return _error("get_holdings", str(e))


@_tool
def get_trades(portfolio_id: str, status: str = "") -> str:
    """Get trade history for a portfolio (buys, sells, dividends, splits), optionally filtered by status.

    Args:
        portfolio_id: The portfolio ID.
        status: Optional filter: 'executed', 'proposed', 'rejected'. Empty for all.
    """
    try:
        port = db.get_portfolio(portfolio_id)
        if port is None:
            return _error("get_trades", f"Portfolio {portfolio_id} not found")
        broker.apply_corporate_actions(portfolio_id)
        status_filter = status.strip() if status.strip() else None
        trades = db.get_trades(portfolio_id, status=status_filter)
        return _json({"portfolio_id": portfolio_id, "count": len(trades), "trades": trades})
    except Exception as e:
        logger.exception("get_trades failed for %s", portfolio_id)
        return _error("get_trades", str(e))


@_tool
def execute_buy(portfolio_id: str, symbol: str, shares: float) -> str:
    """Buy shares of a stock/ETF in a portfolio.

    Args:
        portfolio_id: The portfolio to trade in.
        symbol: Ticker symbol to buy.
        shares: Number of shares; fractions are allowed (e.g. 0.25).
    """
    try:
        paper = broker.PaperBroker(portfolio_id)
        result = paper.execute_buy(symbol.upper().strip(), shares)
        return _json(result)
    except ValueError as e:
        return _error("execute_buy", str(e))
    except Exception as e:
        logger.exception("execute_buy failed")
        return _error("execute_buy", str(e))


@_tool
def execute_sell(portfolio_id: str, symbol: str, shares: float) -> str:
    """Sell shares of a stock/ETF from a portfolio.

    Args:
        portfolio_id: The portfolio to trade in.
        symbol: Ticker symbol to sell.
        shares: Number of shares; fractions are allowed.
    """
    try:
        paper = broker.PaperBroker(portfolio_id)
        result = paper.execute_sell(symbol.upper().strip(), shares)
        return _json(result)
    except ValueError as e:
        return _error("execute_sell", str(e))
    except Exception as e:
        logger.exception("execute_sell failed")
        return _error("execute_sell", str(e))


@_tool
def run_rebalance(portfolio_id: str, trigger: str = "agent", symbols: str = "") -> str:
    """Run a full rebalance cycle: score universe, generate signals, execute trades.

    Args:
        portfolio_id: The portfolio to rebalance.
        trigger: What triggered this rebalance (e.g. 'agent', 'manual', 'scheduled').
        symbols: Comma-separated list of symbols to score. If empty, uses current holdings + large-caps.
    """
    try:
        return _json(portfolio.rebalance(portfolio_id, _config, trigger, symbols))
    except ValueError as e:
        return _error("run_rebalance", str(e))
    except Exception as e:
        logger.exception("run_rebalance failed for %s", portfolio_id)
        return _error("run_rebalance", str(e))


@_tool
def check_risk(portfolio_id: str) -> str:
    """Assess portfolio risk: stress score, scenario drawdowns, sector/geo allocation."""
    try:
        port = db.get_portfolio(portfolio_id)
        if port is None:
            return _error("check_risk", f"Portfolio {portfolio_id} not found")

        holdings_list = portfolio.current_holdings(portfolio_id)
        port = db.get_portfolio(portfolio_id)
        portfolio_value = port["current_cash"] + sum(
            h["current_value"] for h in holdings_list
        )

        stress = risk.compute_stress_score(holdings_list, portfolio_value, _config)
        sector_alloc = risk.get_sector_allocation(holdings_list, portfolio_value)
        geo_alloc = risk.get_geo_allocation(holdings_list, portfolio_value)

        return _json({
            "portfolio_id": portfolio_id, "portfolio_value": portfolio_value,
            "stress": stress, "sector_allocation": sector_alloc,
            "geo_allocation": geo_alloc,
        })
    except Exception as e:
        logger.exception("check_risk failed for %s", portfolio_id)
        return _error("check_risk", str(e))


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    """Run the MCP server.

    Defaults to stdio — the transport used by ``uvx``, Claude Desktop, and
    Claude Code. Use ``--transport streamable-http`` or ``--transport sse`` (or
    ``FINANCIAL_MCP_TRANSPORT``) for a network server. All logging goes to stderr so it never
    corrupts the stdio JSON-RPC channel on stdout.
    """
    parser = argparse.ArgumentParser(prog="financial-mcp",
                                     description="MCP server for stock market intelligence")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default=os.environ.get("FINANCIAL_MCP_TRANSPORT", "stdio"),
        help="Transport to use (default: stdio).",
    )
    args = parser.parse_args()
    # argparse does not check a default taken from the environment.
    if args.transport not in ("stdio", "sse", "streamable-http"):
        parser.error(f"invalid FINANCIAL_MCP_TRANSPORT: {args.transport!r}")

    log_level = _log_level_name(os.environ.get("FINANCIAL_MCP_LOG_LEVEL", ""), "INFO")
    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    # The network transports log one access line + one "Processing request" line
    # per tool call — far too noisy when an agent polls every second.
    if log_level != "DEBUG":
        logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
        logging.getLogger("mcp").setLevel(logging.WARNING)

    if args.transport == "stdio":
        logger.info("Starting FinancialMCP (stdio)")
        mcp.run(transport="stdio")
    else:
        logger.info("Starting FinancialMCP (%s) on %s:%s",
                    args.transport, mcp.settings.host, mcp.settings.port)
        if args.transport == "sse":
            mcp.run(transport="sse")
        else:
            mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
