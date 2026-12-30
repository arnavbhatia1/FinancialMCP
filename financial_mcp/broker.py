"""Paper broker — executes simulated buy/sell trades against SQLite-backed portfolios."""

import logging

from . import db, market_data
from .utils import as_number, normalize_symbol

logger = logging.getLogger(__name__)

_TRADABLE_TYPES = {"stock", "etf", "mutualfund", "cryptocurrency"}


def _not_a_security(symbol: str) -> bool:
    """Indexes, FX pairs and futures, recognisable from the symbol alone."""
    return symbol.startswith("^") or symbol.endswith(("=X", "=F"))


def apply_corporate_actions(portfolio_id: str) -> None:
    """Bring holdings up to date for splits and dividends since last checked.

    Without this a split looks like a crash, and returns miss the dividends
    that the SPY benchmark includes. Lookup failures leave holdings unchanged
    to be retried on the next call.
    """
    for holding in db.get_holdings(portfolio_id):
        since = (holding["adjusted_at"] or holding["acquired_at"])[:10]
        actions = market_data.get_corporate_actions(holding["symbol"], since)
        if not actions:
            continue

        shares, cost, cash, entries = holding["shares"], holding["avg_cost_basis"], 0.0, []
        for index, (day, dividend, split) in enumerate(actions):
            if split and split > 0:
                new_shares = round(shares * split, 8)
                entries.append({
                    "action": "split", "shares": new_shares - shares, "price": 0.0,
                    "total_value": 0.0, "reason": f"{split:g}:1 split on {day}",
                })
                shares, cost = new_shares, cost / split
            if dividend and dividend > 0:
                # Yahoo restates old dividends for later splits; undo that.
                per_share = dividend
                for _, _, later in actions[index + 1:]:
                    per_share *= later or 1.0
                paid = shares * per_share
                cash += paid
                entries.append({
                    "action": "dividend", "shares": shares, "price": per_share,
                    "total_value": paid, "reason": f"dividend ex {day}",
                })
        db.apply_adjustment(holding, shares, cost, actions[-1][0], cash, entries)


class PaperBroker:
    """SQLite-backed paper trading broker.

    Each instance is bound to a single portfolio. Buy and sell methods
    validate the order, persist it atomically, and return a result dict
    describing success or failure. Cash is in USD.
    """

    def __init__(self, portfolio_id: str) -> None:
        self.portfolio_id = portfolio_id

        if db.get_portfolio(portfolio_id) is None:
            raise ValueError(f"Portfolio not found: {portfolio_id}")

    def execute_buy(self, symbol: str, shares: int, **record) -> dict:
        """Buy *shares* (fractions allowed) of *symbol* at the current market price.

        *record* may carry ``trigger`` and ``formula_score`` for the trade log,
        and ``max_position_value`` / ``min_cash`` limits to enforce.
        """
        return self._execute("buy", symbol, shares, **record)

    def execute_sell(self, symbol: str, shares: int, **record) -> dict:
        """Sell *shares* of *symbol* at the current market price."""
        return self._execute("sell", symbol, shares, **record)

    def _execute(self, action: str, symbol: str, shares: int, **record) -> dict:
        symbol = normalize_symbol(symbol)

        if action == "buy" and _not_a_security(symbol):
            return _refused(f"{symbol} is not a tradable security")

        count = as_number(shares)
        if count is None or round(count, 8) <= 0:
            return _refused(f"shares must be a positive number, got {shares}")
        count = round(count, 8)

        price = as_number(market_data.get_current_price(symbol, fresh=True))
        if price is None or price <= 0:
            return _refused(f"Could not fetch price for {symbol}")

        apply_corporate_actions(self.portfolio_id)

        profile = None
        if action == "buy":
            profile = market_data.get_asset_profile(symbol)
            currency = profile.get("currency")
            if currency and currency != "USD":
                return _refused(
                    f"{symbol} is priced in {currency}; only USD instruments can be traded"
                )
            if profile.get("asset_type") not in _TRADABLE_TYPES:
                return _refused(
                    f"{symbol} is not a tradable security ({profile.get('asset_type')})"
                )

        try:
            db.apply_trade(
                self.portfolio_id, symbol, action, count, price,
                profile=profile, **record,
            )
        except ValueError as e:
            return _refused(str(e))

        logger.info(
            "%s %s x%g @ $%.2f — portfolio %s",
            action.upper(), symbol, count, price, self.portfolio_id,
        )
        total_key = "total_cost" if action == "buy" else "total_proceeds"
        return {
            "success": True,
            "symbol": symbol,
            "shares": count,
            "price": price,
            total_key: count * price,
        }


def _refused(reason: str) -> dict:
    return {"success": False, "error": reason}
