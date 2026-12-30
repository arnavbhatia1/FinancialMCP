"""SQLite storage layer for the Financial MCP server."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

_db_path: str = "data/financial_mcp.db"


def set_db_path(path: str) -> None:
    """Override the default database path."""
    global _db_path
    _db_path = path


def get_connection() -> sqlite3.Connection:
    """Return a connection with Row factory, creating parent dirs if needed."""
    Path(_db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def transaction():
    """One write transaction. The write lock is taken up front, so a balance read
    inside it cannot be changed by another thread or process before commit."""
    conn = get_connection()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create all tables if they don't already exist."""
    conn = get_connection()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS portfolios (
                portfolio_id TEXT PRIMARY KEY,
                name TEXT DEFAULT 'Default',
                starting_capital REAL NOT NULL,
                current_cash REAL NOT NULL,
                risk_profile TEXT NOT NULL,
                investment_horizon TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_rebalanced_at TEXT
            );

            CREATE TABLE IF NOT EXISTS holdings (
                portfolio_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                shares REAL NOT NULL,
                avg_cost_basis REAL NOT NULL,
                asset_type TEXT NOT NULL DEFAULT 'stock',
                company_name TEXT,
                sector TEXT,
                geography TEXT DEFAULT 'us',
                acquired_at TEXT NOT NULL,
                PRIMARY KEY (portfolio_id, symbol),
                FOREIGN KEY (portfolio_id) REFERENCES portfolios(portfolio_id)
            );

            CREATE TABLE IF NOT EXISTS trades (
                trade_id TEXT PRIMARY KEY,
                portfolio_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                action TEXT NOT NULL,
                shares REAL NOT NULL,
                price REAL NOT NULL,
                total_value REAL NOT NULL,
                formula_score REAL,
                reason TEXT,
                status TEXT DEFAULT 'executed',
                trigger TEXT,
                proposed_at TEXT NOT NULL,
                executed_at TEXT,
                FOREIGN KEY (portfolio_id) REFERENCES portfolios(portfolio_id)
            );

            CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                id TEXT PRIMARY KEY,
                portfolio_id TEXT NOT NULL,
                snapshot_date TEXT NOT NULL,
                total_value REAL NOT NULL,
                cash_value REAL NOT NULL,
                holdings_value REAL NOT NULL,
                daily_return REAL DEFAULT 0,
                cumulative_return REAL DEFAULT 0,
                benchmark_return REAL DEFAULT 0,
                sharpe_ratio REAL DEFAULT 0,
                max_drawdown REAL DEFAULT 0,
                sector_allocation TEXT,
                geo_allocation TEXT,
                FOREIGN KEY (portfolio_id) REFERENCES portfolios(portfolio_id)
            );
        """)
        # Added after 0.1.x databases were created: how far splits and
        # dividends have been applied to a holding.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(holdings)")}
        if "adjusted_at" not in columns:
            conn.execute("ALTER TABLE holdings ADD COLUMN adjusted_at TEXT")
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Portfolios
# ---------------------------------------------------------------------------


def create_portfolio(
    starting_capital: float,
    risk_profile: str,
    horizon: str,
    name: str | None = None,
) -> str:
    """Create a new portfolio and return its id."""
    portfolio_id = str(uuid4())
    now = _now()
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO portfolios
                (portfolio_id, name, starting_capital, current_cash,
                 risk_profile, investment_horizon, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                portfolio_id,
                name or "Default",
                starting_capital,
                starting_capital,
                risk_profile,
                horizon,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return portfolio_id


def get_portfolio(portfolio_id: str) -> dict | None:
    """Fetch a single portfolio by id, or None if not found."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM portfolios WHERE portfolio_id = ?",
            (portfolio_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_portfolios() -> list[dict]:
    """Every portfolio, oldest first."""
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM portfolios ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def update_portfolio(portfolio_id: str, **kwargs) -> None:
    """Update specified columns on a portfolio."""
    if not kwargs:
        return
    columns = ", ".join(f"{col} = ?" for col in kwargs)
    values = list(kwargs.values())
    values.append(portfolio_id)
    conn = get_connection()
    try:
        conn.execute(
            f"UPDATE portfolios SET {columns} WHERE portfolio_id = ?",
            values,
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Holdings
# ---------------------------------------------------------------------------


def get_holdings(portfolio_id: str) -> list[dict]:
    """Return all holdings for a portfolio."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM holdings WHERE portfolio_id = ? ORDER BY symbol",
            (portfolio_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Trades
# ---------------------------------------------------------------------------


def apply_trade(
    portfolio_id: str,
    symbol: str,
    action: str,
    shares: int,
    price: float,
    profile: dict | None = None,
    trigger: str = "agent",
    formula_score: float | None = None,
    max_position_value: float | None = None,
    min_cash: float = 0.0,
) -> None:
    """Move cash, update the holding and record the trade, all or nothing.

    *max_position_value* and *min_cash* are limits checked inside the same
    transaction, so two callers cannot each pass them and both buy.
    Raises ValueError when cash or shares are insufficient or a limit is hit.
    """
    total = shares * price
    now = _now()
    profile = profile or {}

    with transaction() as conn:
        row = conn.execute(
            "SELECT current_cash FROM portfolios WHERE portfolio_id = ?",
            (portfolio_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Portfolio not found: {portfolio_id}")
        cash = row["current_cash"]
        held = conn.execute(
            "SELECT shares, avg_cost_basis FROM holdings "
            "WHERE portfolio_id = ? AND symbol = ?",
            (portfolio_id, symbol),
        ).fetchone()

        if action == "buy":
            owned = held["shares"] if held else 0
            if (max_position_value is not None
                    and (owned + shares) * price > max_position_value + 0.01):
                raise ValueError(f"Buy would exceed the position limit for {symbol}")
            if cash - total < min_cash - 0.01:
                raise ValueError(f"Buy would breach the minimum cash of ${min_cash:,.2f}")
            if cash < total - 1e-9:
                raise ValueError(
                    f"Insufficient cash: need ${total:,.2f} "
                    f"but only ${cash:,.2f} available"
                )
            cash -= total
            if held:
                new_shares = round(held["shares"] + shares, 8)
                new_avg = (held["shares"] * held["avg_cost_basis"] + total) / new_shares
                conn.execute(
                    "UPDATE holdings SET shares = ?, avg_cost_basis = ? "
                    "WHERE portfolio_id = ? AND symbol = ?",
                    (new_shares, new_avg, portfolio_id, symbol),
                )
            else:
                conn.execute(
                    "INSERT INTO holdings (portfolio_id, symbol, shares, "
                    "avg_cost_basis, asset_type, company_name, sector, geography, "
                    "acquired_at, adjusted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        portfolio_id, symbol, shares, price,
                        profile.get("asset_type") or "stock",
                        profile.get("company_name"),
                        profile.get("sector"),
                        profile.get("geography") or "us",
                        now,
                        now,
                    ),
                )
        else:
            if held is None:
                raise ValueError(f"No holding found for {symbol}")
            if held["shares"] < shares - 1e-8:
                raise ValueError(
                    f"Insufficient shares: trying to sell {shares} "
                    f"but only {held['shares']:g} held"
                )
            cash += total
            if held["shares"] - shares < 1e-8:
                conn.execute(
                    "DELETE FROM holdings WHERE portfolio_id = ? AND symbol = ?",
                    (portfolio_id, symbol),
                )
            else:
                conn.execute(
                    "UPDATE holdings SET shares = ? "
                    "WHERE portfolio_id = ? AND symbol = ?",
                    (round(held["shares"] - shares, 8), portfolio_id, symbol),
                )

        conn.execute(
            "UPDATE portfolios SET current_cash = ? WHERE portfolio_id = ?",
            (cash, portfolio_id),
        )
        conn.execute(
            "INSERT INTO trades (trade_id, portfolio_id, symbol, action, shares, "
            "price, total_value, formula_score, status, trigger, proposed_at, "
            "executed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'executed', ?, ?, ?)",
            (
                str(uuid4()), portfolio_id, symbol, action, shares, price, total,
                formula_score, trigger, now, now,
            ),
        )


def apply_adjustment(
    holding: dict,
    shares: float,
    avg_cost_basis: float,
    adjusted_at: str,
    cash: float,
    entries: list[dict],
) -> None:
    """Record splits and dividends on a holding, once.

    Does nothing if the holding changed since it was read, so concurrent
    callers cannot pay the same dividend twice.
    """
    key = (holding["portfolio_id"], holding["symbol"])
    with transaction() as conn:
        updated = conn.execute(
            "UPDATE holdings SET shares = ?, avg_cost_basis = ?, adjusted_at = ? "
            "WHERE portfolio_id = ? AND symbol = ? AND shares = ? "
            "AND adjusted_at IS ?",
            (shares, avg_cost_basis, adjusted_at, *key,
             holding["shares"], holding["adjusted_at"]),
        )
        if updated.rowcount != 1:
            return
        conn.execute(
            "UPDATE portfolios SET current_cash = current_cash + ? "
            "WHERE portfolio_id = ?",
            (cash, holding["portfolio_id"]),
        )
        for entry in entries:
            conn.execute(
                "INSERT INTO trades (trade_id, portfolio_id, symbol, action, shares, "
                "price, total_value, reason, status, trigger, proposed_at, "
                "executed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'executed', "
                "'corporate_action', ?, ?)",
                (str(uuid4()), *key, entry["action"], entry["shares"],
                 entry["price"], entry["total_value"], entry["reason"],
                 _now(), _now()),
            )


def get_trades(
    portfolio_id: str,
    status: str | None = None,
) -> list[dict]:
    """Return trades for a portfolio, newest first. Optionally filter by status."""
    conn = get_connection()
    try:
        if status is not None:
            rows = conn.execute(
                "SELECT * FROM trades WHERE portfolio_id = ? AND status = ? "
                "ORDER BY proposed_at DESC",
                (portfolio_id, status),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM trades WHERE portfolio_id = ? "
                "ORDER BY proposed_at DESC",
                (portfolio_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------


def save_snapshot(snapshot_dict: dict) -> None:
    """Insert a portfolio snapshot. Dict values for allocation fields are JSON-serialized."""
    data = dict(snapshot_dict)
    data.setdefault("id", str(uuid4()))

    for field in ("sector_allocation", "geo_allocation"):
        val = data.get(field)
        if isinstance(val, dict):
            data[field] = json.dumps(val)

    # One snapshot per portfolio per day: a second one replaces the first.
    with transaction() as conn:
        conn.execute(
            "DELETE FROM portfolio_snapshots "
            "WHERE portfolio_id = ? AND snapshot_date = ?",
            (data["portfolio_id"], data["snapshot_date"]),
        )
        conn.execute(
            """
            INSERT INTO portfolio_snapshots
                (id, portfolio_id, snapshot_date, total_value, cash_value,
                 holdings_value, daily_return, cumulative_return,
                 benchmark_return, sharpe_ratio, max_drawdown,
                 sector_allocation, geo_allocation)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data["id"],
                data["portfolio_id"],
                data["snapshot_date"],
                data["total_value"],
                data["cash_value"],
                data["holdings_value"],
                data.get("daily_return", 0),
                data.get("cumulative_return", 0),
                data.get("benchmark_return", 0),
                data.get("sharpe_ratio", 0),
                data.get("max_drawdown", 0),
                data.get("sector_allocation"),
                data.get("geo_allocation"),
            ),
        )


def get_snapshots(
    portfolio_id: str,
    limit: int = 365,
) -> list[dict]:
    """Return snapshots newest-first, JSON-parsing allocation fields."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM portfolio_snapshots WHERE portfolio_id = ? "
            "ORDER BY snapshot_date DESC LIMIT ?",
            (portfolio_id, limit),
        ).fetchall()
    finally:
        conn.close()

    results = []
    for row in rows:
        d = dict(row)
        for field in ("sector_allocation", "geo_allocation"):
            val = d.get(field)
            if val is not None:
                try:
                    d[field] = json.loads(val)
                except (json.JSONDecodeError, TypeError):
                    pass
        results.append(d)
    return results
