"""Paper broker — executes simulated buy/sell trades against SQLite-backed portfolios."""

import logging

from . import db, market_data
from .utils import as_number, normalize_symbol

logger = logging.getLogger(__name__)

_TRADABLE_TYPES = {"stock", "etf", "mutualfund", "cryptocurrency"}


def _not_a_security(symbol: str) -> bool:
    """Indexes, FX pairs and futures, recognisable from the symbol alone."""
    return symbol.startswith("^") or symbol.endswith(("=X", "=F"))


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
        """Buy *shares* of *symbol* at the current market price.

        *record* may carry ``trigger`` and ``formula_score`` for the trade log.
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
        if count is None or count <= 0 or not count.is_integer():
            return _refused(f"shares must be a positive whole number, got {shares}")
        count = int(count)

        price = as_number(market_data.get_current_price(symbol, fresh=True))
        if price is None or price <= 0:
            return _refused(f"Could not fetch price for {symbol}")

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
            "%s %s x%d @ $%.2f — portfolio %s",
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
