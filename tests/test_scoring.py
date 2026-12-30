"""Offline tests for scoring and market-data behaviour."""

import json

import pandas as pd
import pytest

from financial_mcp import engine, market_data, server


def _momentum(**over):
    base = {
        "price_momentum_30d": 0.0, "price_momentum_90d": 0.0,
        "relative_strength": 0.0, "volatility": 0.25,
    }
    return {**base, **over}


def test_momentum_of_a_single_ticker_reflects_its_own_numbers():
    strong = _momentum(price_momentum_30d=0.12, price_momentum_90d=0.30, relative_strength=0.20)
    weak = _momentum(price_momentum_30d=-0.12, price_momentum_90d=-0.30, relative_strength=-0.20)
    assert engine.compute_momentum_composite(strong, [strong]) > 75
    assert engine.compute_momentum_composite(weak, [weak]) < 25


def test_cheap_and_expensive_differ_without_a_peer_group():
    def value(pe, ev, pb):
        f = {"sector": "Technology", "pe_ratio": pe, "ev_to_ebitda": ev, "price_to_book": pb}
        own = {"Technology": {"median_pe": pe, "median_ev_ebitda": ev, "count": 1}}
        return engine.compute_valuation_composite(f, own)

    assert value(8, 6, 1.5) > value(60, 40, 20) + 40


@pytest.mark.parametrize("multiple", ["pe_ratio", "ev_to_ebitda", "price_to_book"])
def test_negative_multiples_are_not_bargains(multiple):
    medians = {"X": {"median_pe": 20, "median_ev_ebitda": 12, "count": 5}}
    score = engine.compute_valuation_composite({"sector": "X", multiple: -5}, medians)
    assert score == 0


def _history(closes):
    index = pd.date_range("2026-01-01", periods=len(closes), freq="B")
    return pd.DataFrame({"Close": closes}, index=index)


def test_momentum_windows_and_relative_strength(monkeypatch):
    stock = [100.0] * 90 + [110.0]   # +10% over both 30 and 90 bars
    spy = [100.0] * 90 + [95.0]      # market fell 5%
    stock[-31] = 100.0
    monkeypatch.setattr(
        market_data, "_history", lambda s, p: _history(spy if s == "SPY" else stock)
    )

    out = market_data.get_momentum_signals("AAA")

    assert out["price_momentum_30d"] == 0.10
    assert out["price_momentum_90d"] == 0.10
    assert out["relative_strength"] == 0.15  # beat a falling market: positive


def test_failed_lookups_are_not_cached():
    calls = []

    def producer():
        calls.append(1)
        return {} if len(calls) == 1 else {"ok": True}

    market_data._cache.clear()
    assert market_data._cached("k", producer) == {}
    assert market_data._cached("k", producer) == {"ok": True}


def test_junk_yahoo_values_become_none(monkeypatch):
    monkeypatch.setattr(
        market_data, "_info",
        lambda s: {"trailingPE": "Infinity", "marketCap": 1e10, "sector": "Technology"},
    )
    assert market_data.get_fundamentals("AAA")["pe_ratio"] is None


@pytest.fixture
def no_data(monkeypatch):
    monkeypatch.setattr(market_data, "get_fundamentals", lambda s: None)
    monkeypatch.setattr(market_data, "get_momentum_signals", lambda s: None)
    monkeypatch.setattr(market_data, "get_current_price", lambda s, fresh=False: None)
    monkeypatch.setattr(market_data, "get_batch_prices", lambda s: {})


def test_unknown_ticker_is_an_error_not_a_neutral_score(no_data):
    assert "error" in json.loads(server.score_ticker("NOPE"))


def test_scan_lists_unknown_tickers_instead_of_scoring_them(no_data):
    out = json.loads(server.scan_universe("NOPE, nope"))
    assert out["scores"] == []
    assert out["unavailable"] == ["NOPE"]


@pytest.mark.parametrize("sentiment", ['{"score": 80}', "80"])
def test_sentiment_is_accepted_as_documented(monkeypatch, sentiment):
    monkeypatch.setattr(market_data, "get_fundamentals", lambda s: {"market_cap": 1e11})
    monkeypatch.setattr(market_data, "get_momentum_signals", lambda s: None)
    assert json.loads(server.score_ticker("AAA", sentiment))["sentiment"] == 80


@pytest.mark.parametrize("sentiment", ['{"score": 500}', "bullish", '{"mood": 1}'])
def test_bad_sentiment_is_explained(monkeypatch, sentiment):
    monkeypatch.setattr(market_data, "get_fundamentals", lambda s: {"market_cap": 1e11})
    monkeypatch.setattr(market_data, "get_momentum_signals", lambda s: None)
    assert "sentiment" in json.loads(server.score_ticker("AAA", sentiment))["error"]


def test_share_class_symbols_use_the_dash_form(monkeypatch):
    seen = []
    monkeypatch.setattr(
        market_data, "get_current_price", lambda s, fresh=False: seen.append(s) or 1.0
    )
    server.get_price(" $brk.b ")
    server.get_price("SHOP.TO")
    assert seen == ["BRK-B", "SHOP.TO"]
