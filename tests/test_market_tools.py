"""Offline tests for regime, scanner, technical and company tools."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from financial_mcp import anomaly, company, market_data, regime, server, technicals


def _frame(n, **columns):
    index = pd.date_range("2025-01-01", periods=n, freq="B")
    return pd.DataFrame(columns, index=index)


def _spy_vix(n, **_):
    index = pd.date_range("2025-01-01", periods=n, freq="B")
    data = {("Close", "SPY"): [500.0] * n, ("Close", "^VIX"): [15.0] * n,
            ("Close", "^VIX3M"): [18.0] * n}
    return pd.DataFrame(data, index=index)


@pytest.mark.parametrize("call", [
    lambda: regime.detect_regime(),
    lambda: regime.get_regime_history(3),
    lambda: regime.get_vix_analysis(),
    lambda: anomaly.scan_anomalies(["AAA"]),
    lambda: anomaly.scan_volume_leaders(["AAA"]),
    lambda: anomaly.scan_gap_movers(["AAA"]),
])
def test_downloads_include_todays_bar(monkeypatch, call):
    """yfinance treats ``end`` as exclusive, so it must be after today."""
    ends = []

    def download(*args, **kwargs):
        ends.append(kwargs["end"])
        return pd.DataFrame()

    monkeypatch.setattr(regime, "yf_download", download)
    monkeypatch.setattr(anomaly, "yf_download", download)
    call()
    today = datetime.now().strftime("%Y-%m-%d")
    assert ends and all(end > today for end in ends)


def test_regime_history_returns_exactly_the_months_asked(monkeypatch):
    end = datetime.now()

    def download(*args, **kwargs):
        frame = _spy_vix(700)
        frame.index = pd.date_range(end=end, periods=700, freq="D")
        return frame

    monkeypatch.setattr(regime, "yf_download", download)
    assert len(regime.get_regime_history(3)) == 3


def test_momentum_uses_twenty_and_five_full_sessions():
    closes = [100.0] * 230
    closes[-21] = 80.0
    closes[-6] = 125.0
    index = pd.date_range("2025-01-01", periods=230, freq="B")
    out = regime._compute_signals(
        pd.Series(closes, index=index), pd.Series([15.0] * 230, index=index)
    )
    assert out["details"]["spy_20d_return"] == 0.25
    assert out["details"]["spy_5d_return"] == -0.2


def test_vix_term_structure_compares_with_three_month_vix(monkeypatch):
    monkeypatch.setattr(regime, "yf_download", lambda *a, **k: _spy_vix(260))
    out = regime.get_vix_analysis()
    assert out["term_structure"] == "contango"
    assert out["vix_3m"] == 18.0


@pytest.mark.parametrize("tool", [
    "scan_anomalies", "scan_volume_leaders", "scan_gap_movers",
])
def test_scanner_outage_is_an_error_not_an_all_clear(monkeypatch, tool):
    monkeypatch.setattr(anomaly, "yf_download", lambda *a, **k: pd.DataFrame())
    assert "error" in json.loads(getattr(server, tool)("AAA"))


def test_anomaly_baseline_follows_lookback(monkeypatch):
    volume = [1000.0] * 50 + [100.0] * 10 + [500.0]
    n = len(volume)
    frame = _frame(n, Open=[10.0] * n, High=[10.5] * n, Low=[9.5] * n,
                   Close=[10.0] * n, Volume=volume)
    short = anomaly._detect_anomalies(frame, "AAA", 10)
    long = anomaly._detect_anomalies(frame, "AAA", 60)
    assert [a["type"] for a in short] == ["volume_spike"]
    assert long == []


def test_indicators_ignore_an_unfinished_last_row(monkeypatch):
    closes = [float(i) for i in range(1, 61)] + [float("nan")]
    frame = _frame(61, Open=closes, High=closes, Low=closes, Close=closes,
                   Volume=[100] * 61)
    monkeypatch.setattr(market_data, "get_history", lambda *a: frame)
    out = technicals.get_technical_indicators("AAA")
    assert out["price"] == 60.0
    assert out["indicators"]["sma_20"] == 50.5


def test_news_count_zero_returns_nothing(monkeypatch):
    item = {"title": "t"}
    monkeypatch.setattr(market_data, "ticker", lambda s: SimpleNamespace(news=[item, item]))
    assert company.get_ticker_news("AAA", 0)["count"] == 0


def test_unlisted_option_expiry_is_an_error(monkeypatch):
    monkeypatch.setattr(
        market_data, "ticker", lambda s: SimpleNamespace(options=("2027-01-15",))
    )
    out = json.loads(server.get_options_snapshot("AAA", "2027-02-20"))
    assert "2027-01-15" in out["error"]


def test_placeholder_implied_volatility_is_ignored():
    calls = pd.DataFrame({"strike": [100.0], "impliedVolatility": [0.00001]})
    assert company.compute_options_metrics(calls, calls, 100.0)["atm_iv"] is None


def test_past_calendar_date_is_not_the_next_earnings():
    past = datetime.now().date() - timedelta(days=30)
    future = datetime.now().date() + timedelta(days=30)
    assert company._calendar_next_earnings({"Earnings Date": [past]}) is None
    assert company._calendar_next_earnings({"Earnings Date": [past, future]}) == future.isoformat()


@pytest.mark.parametrize("tool", [
    "scan_anomalies", "scan_volume_leaders", "scan_gap_movers",
])
def test_scanning_only_unknown_symbols_is_an_error(monkeypatch, tool):
    blank = [float("nan")] * 40
    frame = _frame(40, Open=blank, High=blank, Low=blank, Close=blank, Volume=blank)
    monkeypatch.setattr(anomaly, "yf_download", lambda *a, **k: frame)
    assert "error" in json.loads(getattr(server, tool)("NOPE"))
