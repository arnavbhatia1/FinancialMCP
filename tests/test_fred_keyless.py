"""FRED data is available without a key, through FRED's public CSV download."""

import json
from types import SimpleNamespace

import pytest
import requests

from financial_mcp import fred, server

CSV = "observation_date,DGS10\n2026-12-23,4.40\n2026-12-24,4.50\n2026-12-25,\n"


@pytest.fixture
def keyless(monkeypatch):
    calls = []

    def get(url, params=None, timeout=None):
        calls.append((url, params))
        return SimpleNamespace(raise_for_status=lambda: None, text=CSV)

    monkeypatch.setattr(fred, "_api_key", "")
    monkeypatch.setattr(fred.requests, "get", get)
    return calls


def test_a_series_is_read_newest_first_without_a_key(keyless):
    out = json.loads(server.get_economic_indicator("dgs10", limit=2))
    assert out["observations"] == [
        {"date": "2026-12-25", "value": None},
        {"date": "2026-12-24", "value": 4.5},
    ]
    assert keyless[0][0].endswith("fredgraph.csv")


def test_yield_curve_and_snapshot_work_without_a_key(keyless):
    curve = json.loads(server.get_yield_curve())
    assert curve["rates"]["10yr"] == 4.5 and curve["date"] == "2026-12-24"
    snapshot = json.loads(server.get_economic_snapshot())
    assert snapshot["indicators"]["cpi"]["value"] == 4.5


@pytest.mark.parametrize("series_id", ["A,B", "", "../x", "UNRATE&id=GDP"])
def test_only_one_well_formed_series_id_is_sent(keyless, series_id):
    assert "error" in json.loads(server.get_economic_indicator(series_id))
    assert keyless == []


@pytest.mark.parametrize("call", [server.get_yield_curve, server.get_economic_snapshot])
def test_an_outage_is_an_error_not_a_page_of_blanks(monkeypatch, call):
    def get(*args, **kwargs):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(fred, "_api_key", "")
    monkeypatch.setattr(fred.requests, "get", get)
    assert "error" in json.loads(call())


def test_the_yield_curve_downloads_its_series_together(monkeypatch):
    import threading

    # Every download waits for a second one; one at a time would break the barrier.
    barrier = threading.Barrier(2, timeout=2)

    def latest(series_id):
        if series_id in ("DGS1MO", "DGS3MO"):
            barrier.wait()
        return {"value": 4.0, "date": "2026-12-24"}

    monkeypatch.setattr(fred, "_latest_value", latest)
    assert fred.get_yield_curve()["rates"]["1mo"] == 4.0


@pytest.mark.parametrize("query, expected", [
    ("inflation", "CPIAUCSL"),
    ("Unemployment Rate", "UNRATE"),
    ("30 year mortgage", "MORTGAGE30US"),
    ("jobs", "PAYEMS"),
    ("fed funds", "FEDFUNDS"),
    ("DGS10", "DGS10"),
    ("gdp", "GDPC1"),
])
def test_series_can_be_searched_without_a_key(keyless, query, expected):
    out = json.loads(server.search_fred_series(query))
    assert expected in [r["series_id"] for r in out["results"][:3]]
    assert "built-in" in out["source"]
    assert keyless == []


def test_keyless_search_respects_the_limit_and_says_when_nothing_matches(keyless):
    assert json.loads(server.search_fred_series("rate", limit=2))["count"] == 2
    assert "FRED_API_KEY" in json.loads(server.search_fred_series("zebra migration"))["error"]
