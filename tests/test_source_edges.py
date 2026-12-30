"""Offline edge cases for Treasury, FRED, SEC, CFTC and Trends."""

import json
import logging
from datetime import date, timedelta

import pytest
import requests

from financial_mcp import fred, sec_edgar, server, treasury


class FakeResponse:
    def __init__(self, payload=None, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)

    def json(self):
        return self._payload


def _day(offset):
    return (date.today() + timedelta(days=offset)).isoformat()


# -- Treasury -----------------------------------------------------------------


def _auctions(monkeypatch, records):
    urls = []
    monkeypatch.setattr(
        treasury, "_fiscal_get",
        lambda url: urls.append(url) or FakeResponse({"data": records}),
    )
    return urls


def test_auction_days_is_a_date_window(monkeypatch):
    _auctions(monkeypatch, [
        {"auction_date": _day(offset), "security_type": "Note"}
        for offset in (3, -1, -20, -90)
    ])
    found = treasury.get_treasury_auctions(days=30)
    assert [a["auction_date"] for a in found] == [_day(3), _day(-1), _day(-20)]


def test_auction_window_still_answers_when_the_source_lags(monkeypatch):
    _auctions(monkeypatch, [
        {"auction_date": _day(offset), "security_type": "Note"}
        for offset in (-70, -80, -200)
    ])
    found = treasury.get_treasury_auctions(days=30)
    assert [a["auction_date"] for a in found] == [_day(-70), _day(-80)]


@pytest.mark.parametrize("asked, clause", [
    ("tips", "inflation_index_security:eq:Yes"),
    ("frn", "floating_rate:eq:Yes"),
    ("bill", "security_type:eq:Bill"),
])
def test_auction_type_filter(monkeypatch, asked, clause):
    urls = _auctions(monkeypatch, [])
    treasury.get_treasury_auctions(asked)
    assert clause in urls[0]


def test_unknown_auction_type_is_explained():
    out = json.loads(server.get_treasury_auctions("gilt"))
    assert "TIPS" in out["error"]


def test_treasury_rates_days_limits_dates_but_keeps_the_latest_month(monkeypatch):
    records = [
        {"record_date": _day(offset), "security_desc": "Treasury Bills",
         "avg_interest_rate_amt": "4.0"}
        for offset in (-40, -70, -400)
    ]
    monkeypatch.setattr(
        treasury, "_fiscal_get", lambda url: FakeResponse({"data": records})
    )
    assert [r["date"] for r in treasury.get_treasury_rates(90)["rates"]] == [_day(-40), _day(-70)]
    assert [r["date"] for r in treasury.get_treasury_rates(5)["rates"]] == [_day(-40)]


def test_yield_curve_reaches_into_last_year_when_needed(monkeypatch):
    def fetch(year):
        return [{"date": f"{year}-01-0{d}"} for d in (2, 3)]

    monkeypatch.setattr(treasury, "_fetch_yield_xml", fetch)
    assert len(treasury.get_yield_curve_daily(4)) == 4


# -- FRED ---------------------------------------------------------------------


def test_fred_key_never_reaches_the_log(monkeypatch, caplog):
    def get(url, params=None, timeout=None):
        raise requests.ConnectionError(f"failed: {url}?api_key={params['api_key']}")

    monkeypatch.setattr(fred, "_api_key", "SECRETKEY")
    monkeypatch.setattr(fred.requests, "get", get)
    with caplog.at_level(logging.DEBUG):
        fred.get_series("UNRATE")
    assert caplog.records
    assert "SECRETKEY" not in caplog.text


def test_snapshot_gdp_growth_is_a_growth_rate():
    assert fred._SNAPSHOT_SERIES["gdp_growth"][0] == "A191RL1Q225SBEA"


def test_holiday_gap_does_not_blank_the_latest_value(monkeypatch):
    rows = [{"date": "2026-12-25", "value": "."}, {"date": "2026-12-24", "value": "4.5"}]
    monkeypatch.setattr(fred, "_api_key", "key")
    monkeypatch.setattr(fred, "_get", lambda *a: {"observations": rows})
    assert fred._latest_value("DGS10") == {"value": 4.5, "date": "2026-12-24"}


# -- SEC ----------------------------------------------------------------------


def _submissions(monkeypatch, forms):
    today = date.today().isoformat()
    payload = {"filings": {"recent": {
        "form": forms, "filingDate": [today] * len(forms),
        "accessionNumber": ["0000000001-26-000001"] * len(forms),
        "primaryDocument": ["d.htm"] * len(forms),
    }}}
    monkeypatch.setattr(sec_edgar, "get_company_cik", lambda s: "0000000001")
    monkeypatch.setattr(sec_edgar, "_sec_get", lambda url, **k: FakeResponse(payload))


def test_filing_type_matches_in_any_case(monkeypatch):
    _submissions(monkeypatch, ["10-K"])
    assert len(sec_edgar.get_filings("AAA", "10-k")) == 1


def test_insider_trades_include_amendments(monkeypatch):
    _submissions(monkeypatch, ["4", "4/A", "10-K"])
    assert [t["form_type"] for t in sec_edgar.get_insider_trades("AAA")] == ["4", "4/A"]


def test_rejection_by_sec_says_what_to_set(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.setattr(sec_edgar, "_tickers_loaded", False)
    monkeypatch.setattr(sec_edgar, "_cik_cache", {})
    monkeypatch.setattr(sec_edgar._SESSION, "get", lambda *a, **k: FakeResponse(status=403))
    for tool in (server.get_sec_filings, server.get_insider_trades):
        assert "SEC_USER_AGENT" in json.loads(tool("AAA"))["error"]


# -- Trends -------------------------------------------------------------------


def test_bad_trend_arguments_are_explained():
    assert "today 3-m" in json.loads(server.get_search_trends("a", "yesterday"))["error"]
    assert "5" in json.loads(server.get_search_trends("a,b,c,d,e,f"))["error"]


def test_debug_logging_of_the_request_url_hides_the_key(caplog):
    # urllib3 logs each request line, query string included, at DEBUG.
    with caplog.at_level(logging.DEBUG, logger="urllib3.connectionpool"):
        logging.getLogger("urllib3.connectionpool").debug(
            '%s://%s:%s "%s %s %s" %s %s', "https", "api.stlouisfed.org", 443, "GET",
            "/fred/series?series_id=UNRATE&api_key=SECRETKEY&file_type=json",
            "HTTP/1.1", 200, 10,
        )
    assert "series_id=UNRATE" in caplog.text
    assert "SECRETKEY" not in caplog.text
