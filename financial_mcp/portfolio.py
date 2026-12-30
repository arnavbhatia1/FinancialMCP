"""Portfolio management — create, summarize, measure, and snapshot portfolios."""

import logging
import math
import uuid
from datetime import date, datetime, timedelta, timezone

from . import broker, db, engine, market_data, risk
from .utils import as_number, parse_symbols

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Validation constants
# ---------------------------------------------------------------------------

VALID_RISK_PROFILES = {"conservative", "moderate", "aggressive"}
VALID_HORIZONS = {"short", "medium", "long"}
MAX_CAPITAL = 1e12  # beyond this, float cash loses cent precision

_RISK_FREE_DAILY = 0.05 / 252  # 5% annualized, per trading day
_TRADING_DAYS_PER_YEAR = 252
_MIN_SHARPE_DAYS = 20  # fewer daily returns than this is noise, not a ratio

# Candidates considered by a rebalance when the caller names no symbols.
_DEFAULT_UNIVERSE = [
    "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA", "JPM", "V", "JNJ",
    "SPY", "VOO", "VTI", "QQQ", "BND", "SCHD",
]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def create_portfolio(
    starting_capital: float,
    risk_profile: str,
    horizon: str,
    name: str | None = None,
) -> str:
    """Create a new portfolio after validating inputs. Returns the portfolio id."""
    risk_profile = risk_profile.strip().lower()
    horizon = horizon.strip().lower()
    if not 0 < starting_capital <= MAX_CAPITAL:
        raise ValueError(
            f"starting_capital must be above 0 and at most {MAX_CAPITAL:,.0f}, "
            f"got {starting_capital}"
        )
    if risk_profile not in VALID_RISK_PROFILES:
        raise ValueError(
            f"risk_profile must be one of {sorted(VALID_RISK_PROFILES)}, "
            f"got {risk_profile!r}"
        )
    if horizon not in VALID_HORIZONS:
        raise ValueError(
            f"horizon must be one of {sorted(VALID_HORIZONS)}, got {horizon!r}"
        )

    return db.create_portfolio(
        starting_capital=starting_capital,
        risk_profile=risk_profile,
        horizon=horizon,
        name=name,
    )


def value_holdings(holdings: list[dict]) -> list[dict]:
    """Holdings with live price and market value.

    A holding that cannot be priced is carried at cost and flagged.
    """
    valued = []
    for h in holdings:
        price = as_number(market_data.get_current_price(h["symbol"]))
        stale = price is None or price <= 0
        if stale:
            price = h["avg_cost_basis"]
        value = price * h["shares"]
        valued.append({
            **h,
            "current_price": price,
            "current_value": round(value, 2),
            "gain_loss": round(value - h["avg_cost_basis"] * h["shares"], 2),
            "price_unavailable": stale,
        })
    return valued


def current_holdings(portfolio_id: str) -> list[dict]:
    """Holdings after splits and dividends, at live prices."""
    broker.apply_corporate_actions(portfolio_id)
    return value_holdings(db.get_holdings(portfolio_id))


def get_summary(portfolio_id: str) -> dict | None:
    """Build a full portfolio summary with live-priced holdings and allocations.

    Returns None if the portfolio does not exist.
    """
    if db.get_portfolio(portfolio_id) is None:
        return None

    holdings = current_holdings(portfolio_id)
    portfolio = db.get_portfolio(portfolio_id)  # after any dividends
    holdings_value = sum(h["current_value"] for h in holdings)
    total_value = portfolio["current_cash"] + holdings_value

    for h in holdings:
        h["weight"] = round(h["current_value"] / total_value, 4) if total_value else 0.0

    sector_allocation = risk.get_sector_allocation(holdings, total_value)
    geo_allocation = risk.get_geo_allocation(holdings, total_value)

    # Daily change is measured against the last snapshot from an earlier day.
    daily_change = 0.0
    daily_change_pct = 0.0
    previous = _earlier_snapshots(portfolio_id)
    if previous:
        prev_value = previous[-1]["total_value"]
        daily_change = round(total_value - prev_value, 2)
        if prev_value:
            daily_change_pct = round(daily_change / prev_value, 4)

    return {
        "portfolio": portfolio,
        "holdings": holdings,
        "total_value": round(total_value, 2),
        "holdings_value": round(holdings_value, 2),
        "daily_change": daily_change,
        "daily_change_pct": daily_change_pct,
        "sector_allocation": {k: round(v, 4) for k, v in sector_allocation.items()},
        "geo_allocation": {k: round(v, 4) for k, v in geo_allocation.items()},
    }


def compute_performance(portfolio_id: str, current_value: float | None = None) -> dict:
    """Performance from starting capital, through daily snapshots, to live value.

    ``sharpe_ratio`` is None until there are enough days to mean anything.
    """
    defaults = {
        "cumulative_return": 0.0,
        "daily_return": 0.0,
        "benchmark_return": 0.0,
        "sharpe_ratio": None,
        "max_drawdown": 0.0,
    }

    portfolio = db.get_portfolio(portfolio_id)
    if portfolio is None:
        return defaults

    if current_value is None:
        current_value = get_summary(portfolio_id)["total_value"]

    starting_capital = portfolio["starting_capital"]
    earlier = _earlier_snapshots(portfolio_id)
    values = [starting_capital, *(s["total_value"] for s in earlier), current_value]
    dates = [portfolio["created_at"][:10], *(s["snapshot_date"] for s in earlier), _today()]
    gaps = [_sessions_between(a, b) for a, b in zip(dates, dates[1:])]

    cumulative_return = current_value / starting_capital - 1 if starting_capital else 0.0
    daily_return = current_value / values[-2] - 1 if values[-2] else 0.0
    sharpe = _compute_sharpe(values, gaps)

    return {
        "cumulative_return": round(cumulative_return, 4),
        "daily_return": round(daily_return, 4),
        # Snapshots are not necessarily daily; this is what it is measured from.
        "daily_return_since": dates[-2],
        "benchmark_return": round(
            _compute_benchmark_return(portfolio["created_at"][:10]), 4
        ),
        "sharpe_ratio": None if sharpe is None else round(sharpe, 4),
        "max_drawdown": round(_compute_max_drawdown(values), 4),
    }


def take_snapshot(portfolio_id: str) -> dict:
    """Capture current state and performance, persist to db, and return the snapshot."""
    summary = get_summary(portfolio_id)
    if summary is None:
        raise ValueError(f"Portfolio {portfolio_id!r} not found")

    performance = compute_performance(portfolio_id, summary["total_value"])

    snapshot = {
        "id": str(uuid.uuid4()),
        "portfolio_id": portfolio_id,
        "snapshot_date": _today(),
        "total_value": summary["total_value"],
        "cash_value": summary["portfolio"]["current_cash"],
        "holdings_value": summary["holdings_value"],
        **performance,
        "sector_allocation": summary["sector_allocation"],
        "geo_allocation": summary["geo_allocation"],
    }

    db.save_snapshot(snapshot)
    return snapshot


def rebalance(
    portfolio_id: str, config: dict, trigger: str = "agent", symbols: str = ""
) -> dict:
    """Score a universe, sell weak holdings, buy strong candidates within limits."""
    portfolio = db.get_portfolio(portfolio_id)
    if portfolio is None:
        raise ValueError(f"Portfolio {portfolio_id} not found")
    risk_profile = portfolio["risk_profile"]

    summary = get_summary(portfolio_id)
    held = {h["symbol"]: h for h in summary["holdings"]}
    universe = parse_symbols(symbols) or list(
        dict.fromkeys([*held, *_DEFAULT_UNIVERSE])
    )

    scores = engine.score_universe(
        symbols=universe,
        holdings=summary["holdings"],
        portfolio_value=summary["total_value"],
        risk_profile=risk_profile,
        config=config,
    )

    scoring_cfg = config.get("scoring", {})
    buy_threshold = scoring_cfg.get("buy_threshold", 65)
    sell_threshold = scoring_cfg.get("sell_threshold", 35)
    buys = [s for s in scores if s["score"] >= buy_threshold and s["symbol"] not in held]
    sells = [s for s in scores if s["score"] <= sell_threshold and s["symbol"] in held]

    paper = broker.PaperBroker(portfolio_id)
    executed: list[dict] = []
    failed: list[dict] = []

    def _trade(action: str, scored: dict, shares: float, **limits) -> None:
        method = paper.execute_buy if action == "buy" else paper.execute_sell
        result = method(
            scored["symbol"], shares, trigger=trigger,
            formula_score=scored["score"], **limits,
        )
        (executed if result["success"] else failed).append({
            "action": action, "symbol": scored["symbol"],
            "result": result, "score": scored["score"],
        })

    for sell in sells:
        _trade("sell", sell, held[sell["symbol"]]["shares"])

    after_sells = get_summary(portfolio_id)
    cash = after_sells["portfolio"]["current_cash"]
    total = after_sells["total_value"]
    limits = config.get("position_limits", {}).get(risk_profile, {})
    max_position = limits.get("max_position", 0.08)
    min_cash = limits.get("min_cash", 0.10)
    budget = max(0.0, cash - total * min_cash) * 0.80
    total_score = sum(b["score"] for b in buys)

    for buy in buys:
        if budget <= 0 or total_score <= 0:
            break
        allocation = min(budget * buy["score"] / total_score, total * max_position)
        price = as_number(market_data.get_current_price(buy["symbol"], fresh=True))
        if price is None or price <= 0:
            failed.append({
                "action": "buy", "symbol": buy["symbol"], "score": buy["score"],
                "result": {"success": False, "error": "No price available"},
            })
            continue
        if int(allocation / price) > 0:
            _trade(
                "buy", buy, int(allocation / price),
                max_position_value=total * max_position, min_cash=total * min_cash,
            )

    snapshot = take_snapshot(portfolio_id)
    db.update_portfolio(portfolio_id, last_rebalanced_at=snapshot["snapshot_date"])

    scored_symbols = {s["symbol"] for s in scores}
    return {
        "portfolio_id": portfolio_id,
        "trigger": trigger,
        "universe_scored": len(scores),
        "unavailable": [s for s in universe if s not in scored_symbols],
        "buy_signals": len(buys),
        "sell_signals": len(sells),
        "trades_executed": executed,
        "trades_failed": failed,
        "snapshot": snapshot,
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _earlier_snapshots(portfolio_id: str) -> list[dict]:
    """Snapshots from before today, oldest first."""
    today = _today()
    snapshots = db.get_snapshots(portfolio_id, limit=365)  # newest first
    return [s for s in reversed(snapshots) if s["snapshot_date"] < today]


def _compute_benchmark_return(start_date: str) -> float:
    """SPY return since the last close on or before *start_date*."""
    try:
        end = datetime.now(timezone.utc) + timedelta(days=1)  # end is exclusive
        # Look back far enough to span a weekend or holiday.
        lookback = datetime.fromisoformat(start_date) - timedelta(days=7)
        hist = market_data.ticker("SPY").history(
            start=lookback.strftime("%Y-%m-%d"), end=end.strftime("%Y-%m-%d")
        )
        closes = hist["Close"].dropna()
        before = closes[closes.index.strftime("%Y-%m-%d") <= start_date]
        if before.empty:
            return 0.0
        return float(closes.iloc[-1] / before.iloc[-1] - 1)
    except Exception:
        logger.debug("Benchmark (SPY) fetch failed; returning 0.0")
        return 0.0


def _sessions_between(start: str, end: str) -> int:
    """Weekdays from *start* to *end*, at least 1."""
    day = date.fromisoformat(start)
    last = date.fromisoformat(end)
    count = 0
    while day < last:
        day += timedelta(days=1)
        count += day.weekday() < 5
    return max(count, 1)


def _compute_sharpe(values: list[float], gaps: list[int] | None = None) -> float | None:
    """Annualized Sharpe ratio, or None with too little history.

    *gaps* holds the trading days between consecutive values, so that a return
    earned over a week is not treated as one day's.
    """
    gaps = gaps or [1] * (len(values) - 1)
    steps = [
        (values[i] / values[i - 1] - 1, gaps[i - 1])
        for i in range(1, len(values))
        if values[i - 1]
    ]
    if len(steps) < _MIN_SHARPE_DAYS:
        return None

    mean_daily = sum(r for r, _ in steps) / sum(n for _, n in steps)
    variance = sum((r - mean_daily * n) ** 2 / n for r, n in steps) / (len(steps) - 1)
    std_dev = math.sqrt(variance)

    if std_dev == 0:
        return 0.0

    return (mean_daily - _RISK_FREE_DAILY) / std_dev * math.sqrt(_TRADING_DAYS_PER_YEAR)


def _compute_max_drawdown(values: list[float]) -> float:
    """Worst peak-to-trough decline from a chronological list of portfolio values."""
    if len(values) < 2:
        return 0.0

    peak = values[0]
    max_dd = 0.0

    for v in values[1:]:
        if v > peak:
            peak = v
        if peak:
            dd = (v - peak) / peak
            if dd < max_dd:
                max_dd = dd

    return max_dd
