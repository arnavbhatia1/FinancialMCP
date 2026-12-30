"""Behaviour that only shows up in a portfolio that lives for a while."""

import json
import threading
import time

import pytest

from financial_mcp import broker, db, engine, market_data, portfolio, regime, risk, server


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    previous = db._db_path
    db.set_db_path(str(tmp_path / "t.db"))
    db.init_db()
    state = {"price": 100.0, "actions": []}
    monkeypatch.setattr(market_data, "get_current_price", lambda s, fresh=False: state["price"])
    monkeypatch.setattr(
        market_data, "get_asset_profile",
        lambda s: {"asset_type": "stock", "sector": "Technology", "currency": "USD"},
    )
    monkeypatch.setattr(
        market_data, "get_corporate_actions",
        lambda s, since: [a for a in state["actions"] if a[0] > since],
    )
    monkeypatch.setattr(portfolio, "_compute_benchmark_return", lambda *a: 0.0)
    yield state
    db.set_db_path(previous)


def _new(capital=100_000):
    return portfolio.create_portfolio(capital, "moderate", "long")


def _cash(pid):
    return db.get_portfolio(pid)["current_cash"]


def test_a_split_keeps_the_position_value(isolated):
    pid = _new()
    broker.PaperBroker(pid).execute_buy("AAA", 10)
    isolated["actions"] = [("2099-01-02", 0.0, 10.0)]
    isolated["price"] = 10.0

    summary = portfolio.get_summary(pid)

    assert summary["holdings"][0]["shares"] == 100
    assert summary["holdings"][0]["avg_cost_basis"] == 10.0
    assert summary["total_value"] == 100_000
    assert portfolio.get_summary(pid)["holdings"][0]["shares"] == 100  # only once


def test_dividends_are_paid_in_cash_once(isolated):
    pid = _new()
    broker.PaperBroker(pid).execute_buy("AAA", 10)
    isolated["actions"] = [("2099-01-02", 1.5, 0.0)]

    portfolio.get_summary(pid)
    portfolio.get_summary(pid)

    assert _cash(pid) == 99_015
    assert [t["action"] for t in db.get_trades(pid)].count("dividend") == 1


def test_dividend_before_a_split_uses_the_old_share_count(isolated):
    pid = _new()
    broker.PaperBroker(pid).execute_buy("AAA", 10)
    # Yahoo restates the earlier $2.00 dividend as $0.20 after a 10:1 split.
    isolated["actions"] = [("2099-01-02", 0.2, 0.0), ("2099-02-02", 0.0, 10.0)]

    portfolio.get_summary(pid)

    assert _cash(pid) == 99_020


def test_selling_after_a_split_sees_the_new_share_count(isolated):
    pid = _new()
    broker.PaperBroker(pid).execute_buy("AAA", 10)
    isolated["actions"] = [("2099-01-02", 0.0, 10.0)]
    isolated["price"] = 10.0

    assert broker.PaperBroker(pid).execute_sell("AAA", 100)["success"] is True
    assert db.get_holdings(pid) == []


def test_fractional_shares_can_be_bought_and_fully_sold(isolated):
    pid = _new()
    paper = broker.PaperBroker(pid)
    for _ in range(3):
        assert paper.execute_buy("AAA", 0.1)["success"] is True
    assert paper.execute_sell("AAA", 0.3)["success"] is True
    assert db.get_holdings(pid) == []
    out = json.loads(server.execute_buy(pid, "AAA", 0.25))
    assert out["shares"] == 0.25


@pytest.mark.parametrize("capital", [500, 25_000_000])
def test_any_sensible_starting_capital(capital):
    assert db.get_portfolio(_new(capital))["current_cash"] == capital


@pytest.mark.parametrize("capital", [0, -1, float("nan"), float("inf")])
def test_nonsense_capital_is_refused(capital):
    with pytest.raises(ValueError):
        _new(capital)


def test_simultaneous_rebalances_do_not_double_a_position(isolated, monkeypatch):
    pid = _new()

    def scores(**kw):
        time.sleep(0.05)
        return [{"symbol": "AAA", "score": 90.0}]

    monkeypatch.setattr(engine, "score_universe", scores)
    threads = [threading.Thread(target=portfolio.rebalance, args=(pid, {}, "agent", "AAA"))
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert db.get_holdings(pid)[0]["shares"] * 100 <= 8_000


def test_bonds_and_crypto_are_not_stressed_like_stocks():
    def stress(sector):
        holding = [{"sector": sector, "current_value": 100}]
        return risk.compute_stress_score(holding, 100)["scenario_drawdowns"]

    assert stress("Bonds")["2008"] < 0
    assert stress("Cryptocurrency")["2022"] > stress("Technology")["2022"]


@pytest.mark.parametrize("info, sector", [
    ({"quoteType": "ETF", "category": "Intermediate Core Bond"}, "Bonds"),
    ({"quoteType": "ETF", "category": "Long Government"}, "Bonds"),
    ({"quoteType": "ETF", "category": "Large Blend"}, None),
    ({"quoteType": "CRYPTOCURRENCY"}, "Cryptocurrency"),
])
def test_asset_profile_names_the_risk_class(monkeypatch, info, sector):
    monkeypatch.undo()
    monkeypatch.setattr(market_data, "_info", lambda s: info)
    assert market_data.get_asset_profile("AAA")["sector"] == sector


def test_sharpe_accounts_for_gaps_between_snapshots():
    values = [100 * (1.001 ** i) * (1 + 0.01 * (i % 2)) for i in range(30)]
    daily = portfolio._compute_sharpe(values, [1] * 29)
    weekly = portfolio._compute_sharpe(values, [5] * 29)
    assert abs(weekly) < abs(daily)


@pytest.mark.parametrize("score, volatility, expected", [
    (-2, 0, "BEAR"),
    (-2, -1, "HIGH_VOLATILITY"),
    (0, -2, "HIGH_VOLATILITY"),
    (0, 0, "SIDEWAYS"),
    (-5, -2, "BEAR"),
    (4, 0, "BULL"),
])
def test_high_volatility_label_needs_high_volatility(score, volatility, expected):
    assert regime._classify_regime(score, 0, volatility) == expected


def test_cache_does_not_grow_without_bound(monkeypatch):
    market_data._cache.clear()
    monkeypatch.setattr(market_data, "_CACHE_MAX", 10)
    for i in range(50):
        market_data._cached(f"k{i}", lambda: 1)
    assert len(market_data._cache) <= 10


@pytest.mark.parametrize("call", [
    lambda: server.get_price_history("AAA", "7y"),
    lambda: server.get_yield_curve(),
    lambda: server.get_economic_snapshot(),
    lambda: server.get_economic_indicator("UNRATE"),
])
def test_every_error_names_its_tool(monkeypatch, call):
    from financial_mcp import fred

    monkeypatch.setattr(fred, "_check_api_key", lambda: False)
    monkeypatch.setattr(fred, "_csv_observations", lambda *a: None)
    assert set(json.loads(call())) == {"error", "tool"}
