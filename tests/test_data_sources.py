"""Offline tests for data-source parsing and selection (no network)."""

import json

from financial_mcp import cftc, fred, sec_edgar, server, treasury, trends


class FakeResponse:
    def __init__(self, payload=None, content=b""):
        self._payload = payload
        self.content = content

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _cot_row(code, name, open_interest):
    return {
        "cftc_contract_market_code": code,
        "market_and_exchange_names": name,
        "report_date_as_yyyy_mm_dd": "2026-12-21T00:00:00.000",
        "open_interest_all": str(open_interest),
    }


def _fake_cot(monkeypatch, rows):
    """Stand in for the Socrata API: filters by code or case-folded name."""

    def get(url, params=None, timeout=None):
        where = params["$where"]
        if where.startswith("cftc_contract_market_code="):
            code = where.split("'")[1]
            found = [r for r in rows if r["cftc_contract_market_code"] == code]
        else:
            assert where.startswith("upper(market_and_exchange_names)")
            needle = where.split("'%")[1].split("%'")[0]
            found = [r for r in rows if needle in r["market_and_exchange_names"].upper()]
        return FakeResponse(found)

    monkeypatch.setattr(cftc.requests, "get", get)


def test_cftc_picks_the_contract_named_as_asked_in_any_case(monkeypatch):
    _fake_cot(monkeypatch, [
        _cot_row("180LM9", "PAX GOLD PERP STYLE - COINBASE", 999999),
        _cot_row("088695", "MICRO GOLD - COMMODITY EXCHANGE INC.", 65000),
        _cot_row("088691", "GOLD - COMMODITY EXCHANGE INC.", 500),
    ])
    result = cftc.get_positioning("gold")
    assert result["market"] == "GOLD - COMMODITY EXCHANGE INC."
    assert len(result["reports"]) == 1


def test_cftc_without_exact_name_takes_largest_open_interest(monkeypatch):
    _fake_cot(monkeypatch, [
        _cot_row("A", "PALM OIL SMALL - X", 10),
        _cot_row("B", "PALM OIL BIG - Y", 20),
    ])
    assert cftc.get_positioning("palm oil")["market"] == "PALM OIL BIG - Y"


def test_cftc_crude_oil_means_nymex_wti(monkeypatch):
    _fake_cot(monkeypatch, [
        _cot_row("067411", "CRUDE OIL, LIGHT SWEET-WTI - ICE", 800000),
        _cot_row("067651", "WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE", 100),
    ])
    assert cftc.get_positioning("Crude Oil")["market"].startswith("WTI-PHYSICAL")
