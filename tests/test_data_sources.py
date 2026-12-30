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


def test_sec_search_reports_cik_form_and_document_url(monkeypatch):
    hit = {
        "_id": "0001214659-26-015552:doc.htm",
        "_source": {
            "ciks": ["0001350487"],
            "form": "497K",
            "file_num": ["333-132380"],
            "file_date": "2026-12-17",
            "display_names": ["WisdomTree Trust  (WT)  (CIK 0001350487)"],
        },
    }
    monkeypatch.setattr(
        sec_edgar, "_sec_get", lambda url, **kw: FakeResponse({"hits": {"hits": [hit]}})
    )
    row = sec_edgar.search_filings("ai")[0]
    assert row["cik"] == "0001350487"
    assert row["filing_type"] == "497K"
    assert row["ticker"] == "WT"
    assert row["accession_number"] == "0001214659-26-015552"
    assert row["url"] == (
        "https://www.sec.gov/Archives/edgar/data/1350487/000121465926015552/doc.htm"
    )


def test_bill_auctions_carry_the_discount_rate(monkeypatch):
    record = {"auction_date": "2026-10-15", "security_type": "Bill", "high_yield": "null", "high_discnt_rate": "4.050000"}
    monkeypatch.setattr(
        treasury, "_fiscal_get", lambda url: FakeResponse({"data": [record]})
    )
    assert treasury.get_treasury_auctions()[0]["high_discount_rate"] == 4.05


def test_trending_searches_reads_the_rss_feed(monkeypatch):
    feed = (
        b"<rss><channel><title>Daily Search Trends</title>"
        b"<item><title>first term</title></item>"
        b"<item><title>second term</title></item></channel></rss>"
    )
    seen = {}

    def get(url, params=None, timeout=None):
        seen.update(params)
        return FakeResponse(content=feed)

    monkeypatch.setattr(trends.requests, "get", get)
    monkeypatch.setattr(trends, "TrendReq", None)

    assert trends.get_trending_searches("united_kingdom") == ["first term", "second term"]
    assert seen == {"geo": "GB"}


def test_unmatched_fred_search_without_key_is_an_error(monkeypatch):
    monkeypatch.setattr(fred, "_check_api_key", lambda: False)
    payload = json.loads(server.search_fred_series("zebra migration"))
    assert "FRED_API_KEY" in payload["error"]
    assert "results" not in payload
