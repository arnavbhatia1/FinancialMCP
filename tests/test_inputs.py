"""Bad arguments are refused or bounded, never answered as if they were fine."""

import json
from types import SimpleNamespace

import pytest

from financial_mcp import cftc, company, market_data, server, treasury, trends


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("a bad argument reached the network")

    monkeypatch.setattr(market_data, "ticker", fail)
    monkeypatch.setattr(cftc.requests, "get", fail)
    monkeypatch.setattr(trends.requests, "get", fail)


@pytest.mark.parametrize("symbol", ["", "   ", "'; DROP TABLE x;--", "../etc", "A" * 40])
@pytest.mark.parametrize("tool", ["get_price", "get_ticker_news", "get_analyst_ratings"])
def test_malformed_symbols_are_refused(tool, symbol):
    out = json.loads(getattr(server, tool)(symbol))
    assert "symbol" in out["error"].lower() and out["tool"] == tool


@pytest.mark.parametrize("call", [
    lambda: server.get_futures_positioning(""),
    lambda: server.get_smart_money_signal("  "),
    lambda: server.get_trending_searches(""),
    lambda: server.search_sec_filings("  "),
])
def test_empty_search_terms_are_refused(call):
    assert "required" in json.loads(call())["error"]


def test_market_names_cannot_use_wildcards(monkeypatch):
    seen = []

    def get(url, params=None, timeout=None):
        seen.append(params["$where"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [])

    monkeypatch.setattr(cftc.requests, "get", get)
    assert cftc.get_positioning("%_") is None
    assert seen == []


@pytest.mark.parametrize("given, used", [(0, 1), (-5, 1), (10**9, 36500), (30, 30)])
def test_day_counts_are_bounded(monkeypatch, given, used):
    seen = []
    monkeypatch.setattr(
        treasury, "get_yield_curve_daily", lambda days: seen.append(days) or []
    )
    assert json.loads(server.get_treasury_yield_curve(given))["days"] == used
    assert seen == [used]


def test_an_unknown_ticker_has_no_analyst_ratings(monkeypatch):
    stub = SimpleNamespace(
        info={"trailingPegRatio": None}, recommendations_summary=None, recommendations=None
    )
    monkeypatch.setattr(market_data, "ticker", lambda s: stub)
    assert company.get_analyst_ratings("ZZZZZZ") is None
