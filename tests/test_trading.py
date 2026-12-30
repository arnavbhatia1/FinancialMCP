"""Offline tests for the paper-trading layer (market data is faked)."""

import json
import threading

import pytest

from financial_mcp import broker, db, engine, market_data, portfolio, server

PRICES = {"AAA": 100.0, "BBB": 50.0, "VXUS": 60.0}
_REAL_BENCHMARK = portfolio._compute_benchmark_return


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    previous = db._db_path
    db.set_db_path(str(tmp_path / "t.db"))
    db.init_db()
    prices = dict(PRICES)
    monkeypatch.setattr(
        market_data, "get_current_price", lambda s, fresh=False: prices.get(s)
    )
    monkeypatch.setattr(
        market_data,
        "get_asset_profile",
        lambda s: {
            "asset_type": "stock", "sector": "Technology", "company_name": f"{s} Inc",
            "geography": "us", "currency": "USD",
        },
    )
    monkeypatch.setattr(market_data, "get_corporate_actions", lambda s, since: [])
    monkeypatch.setattr(portfolio, "_compute_benchmark_return", lambda *a: 0.0)
    yield prices
    db.set_db_path(previous)


def _new(capital=100_000):
    return portfolio.create_portfolio(capital, "moderate", "long")


def _cash(pid):
    return db.get_portfolio(pid)["current_cash"]


@pytest.mark.parametrize("shares", [0, -5, 1e-12, float("nan")])
@pytest.mark.parametrize("side", ["execute_buy", "execute_sell"])
def test_trades_need_a_positive_number_of_shares(side, shares):
    pid = _new()
    broker.PaperBroker(pid).execute_buy("AAA", 10)
    before = (_cash(pid), db.get_holdings(pid)[0]["shares"])

    result = getattr(broker.PaperBroker(pid), side)("AAA", shares)

    assert result["success"] is False
    assert (_cash(pid), db.get_holdings(pid)[0]["shares"]) == before


@pytest.mark.parametrize("price", [None, 0.0, -1.0, float("nan")])
def test_no_trade_without_a_usable_price(isolated, price):
    pid = _new()
    isolated["AAA"] = price
    assert broker.PaperBroker(pid).execute_buy("AAA", 1)["success"] is False
    assert _cash(pid) == 100_000


def test_non_usd_and_untradable_symbols_are_refused(monkeypatch):
    pid = _new()
    monkeypatch.setattr(
        market_data, "get_asset_profile",
        lambda s: {"asset_type": "stock", "currency": "CAD"},
    )
    assert "CAD" in broker.PaperBroker(pid).execute_buy("AAA", 1)["error"]
    monkeypatch.setattr(
        market_data, "get_asset_profile",
        lambda s: {"asset_type": "index", "currency": "USD"},
    )
    assert broker.PaperBroker(pid).execute_buy("AAA", 1)["success"] is False


def test_concurrent_buys_cannot_overspend():
    pid = _new(10_000)
    results = []

    def buy():
        results.append(broker.PaperBroker(pid).execute_buy("AAA", 60)["success"])

    threads = [threading.Thread(target=buy) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(True) == 1
    assert _cash(pid) == 4_000
    assert db.get_holdings(pid)[0]["shares"] == 60
    assert len(db.get_trades(pid)) == 1


def test_holding_keeps_name_and_first_purchase_date():
    pid = _new()
    paper = broker.PaperBroker(pid)
    paper.execute_buy("AAA", 1)
    first = db.get_holdings(pid)[0]
    paper.execute_buy("AAA", 1)
    second = db.get_holdings(pid)[0]
    assert second["company_name"] == "AAA Inc"
    assert second["acquired_at"] == first["acquired_at"]


def test_risk_uses_market_value_not_cost(isolated):
    pid = _new()
    broker.PaperBroker(pid).execute_buy("AAA", 100)  # $10,000 at cost
    isolated["AAA"] = 300.0                          # now worth $30,000

    report = json.loads(server.check_risk(pid))

    assert report["portfolio_value"] == 120_000
    assert report["sector_allocation"]["Technology"] == 0.25


def test_performance_is_measured_from_live_value(isolated):
    pid = _new()
    broker.PaperBroker(pid).execute_buy("AAA", 100)
    isolated["AAA"] = 80.0  # down $2,000, no rebalance has ever run

    performance = json.loads(server.analyze_portfolio(pid))["performance"]

    assert performance["cumulative_return"] == -0.02
    assert performance["max_drawdown"] == -0.02


def test_one_snapshot_per_day():
    pid = _new()
    portfolio.take_snapshot(pid)
    portfolio.take_snapshot(pid)
    assert len(db.get_snapshots(pid)) == 1


def test_risk_penalty_sees_sector_concentration():
    holdings = [{"symbol": "AAA", "sector": "Technology", "current_value": 60_000}]
    penalty = engine.compute_risk_penalty(
        "NEW", holdings, 100_000, {}, sector="Technology"
    )
    assert penalty > 0


def test_list_portfolios_lets_an_agent_recover_its_ids():
    pid = _new()
    listed = json.loads(server.list_portfolios())
    assert listed["count"] == 1
    assert listed["portfolios"][0]["portfolio_id"] == pid


def test_rebalance_reports_refused_trades_and_records_why(monkeypatch):
    pid = _new()
    monkeypatch.setattr(
        engine, "score_universe",
        lambda **kw: [
            {"symbol": "AAA", "score": 90.0},
            {"symbol": "ZZZ", "score": 80.0},  # no price: must not be "executed"
        ],
    )

    out = json.loads(server.run_rebalance(pid, trigger="scheduled", symbols="AAA,ZZZ"))

    assert [t["symbol"] for t in out["trades_executed"]] == ["AAA"]
    assert [t["symbol"] for t in out["trades_failed"]] == ["ZZZ"]
    trade = db.get_trades(pid)[0]
    assert (trade["trigger"], trade["formula_score"]) == ("scheduled", 90.0)


def test_rebalance_respects_position_limit_and_cash_floor(monkeypatch):
    pid = _new()
    monkeypatch.setattr(
        engine, "score_universe", lambda **kw: [{"symbol": "AAA", "score": 90.0}]
    )
    server.run_rebalance(pid, symbols="AAA")
    assert db.get_holdings(pid)[0]["shares"] * 100 <= 8_000
    assert _cash(pid) >= 10_000


def test_create_portfolio_accepts_any_case():
    out = json.loads(server.create_portfolio(50_000, "Moderate", " LONG "))
    assert out["risk_profile"] == "moderate"
    assert out["investment_horizon"] == "long"


def test_benchmark_is_measured_from_the_last_close_before_creation(monkeypatch):
    import pandas as pd
    from types import SimpleNamespace

    closes = pd.DataFrame(
        {"Close": [400.0, 500.0, 550.0]},
        index=pd.DatetimeIndex(["2026-12-28", "2026-12-29", "2027-01-04"], tz="America/New_York"),
    )
    asked = {}

    def history(start, end):
        asked["start"] = start
        return closes

    monkeypatch.setattr(market_data, "ticker", lambda s: SimpleNamespace(history=history))

    # Created on a UTC date the market has not traded yet.
    assert round(_REAL_BENCHMARK("2026-12-30"), 4) == 0.1
    assert asked["start"] < "2026-12-29"


def test_usd_crypto_can_still_be_traded(monkeypatch):
    pid = _new()
    monkeypatch.setattr(
        market_data, "get_asset_profile",
        lambda s: {"asset_type": "cryptocurrency", "currency": "USD"},
    )
    assert broker.PaperBroker(pid).execute_buy("AAA", 1)["success"] is True


@pytest.mark.parametrize("symbol", ["^GSPC", "EURUSD=X", "CL=F"])
def test_indexes_fx_and_futures_are_refused_even_without_quote_data(isolated, symbol):
    pid = _new()
    isolated[symbol] = 100.0  # profile lookup may be rate-limited and say "stock"
    assert broker.PaperBroker(pid).execute_buy(symbol, 1)["success"] is False
