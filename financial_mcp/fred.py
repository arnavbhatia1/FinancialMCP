"""FRED (Federal Reserve Economic Data) client for macroeconomic indicators.

Every public function catches exceptions internally and returns None or an
empty container -- callers never need to handle FRED API errors.

Data comes from FRED's public CSV download when no key is set. A free key
(FRED_API_KEY) adds series search and series titles/units. Get one at https://fred.stlouisfed.org/docs/api/api_key.html
"""

import csv
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import requests

from . import fred_catalog

logger = logging.getLogger(__name__)

BASE_URL = "https://api.stlouisfed.org/fred"
CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
_SERIES_ID = re.compile(r"[A-Za-z0-9_]{1,40}")

_api_key = os.environ.get("FRED_API_KEY", "")


def _hide_api_key(record: logging.LogRecord) -> bool:
    """FRED only takes the key in the URL, which urllib3 logs at DEBUG."""
    message = record.getMessage()
    if "api_key=" in message:
        record.msg = re.sub(r"(api_key=)[^&\s\"']+", r"\1***", message)
        record.args = ()
    return True


logging.getLogger("urllib3.connectionpool").addFilter(_hide_api_key)

_NO_KEY_ERROR = {
    "error": (
        "FRED_API_KEY not set. "
        "Get a free key at https://fred.stlouisfed.org/docs/api/api_key.html"
    ),
}

# Yield curve maturities: series_id -> human-readable label.
_YIELD_CURVE_SERIES = {
    "DGS1MO": "1mo",
    "DGS3MO": "3mo",
    "DGS6MO": "6mo",
    "DGS1":   "1yr",
    "DGS2":   "2yr",
    "DGS3":   "3yr",
    "DGS5":   "5yr",
    "DGS7":   "7yr",
    "DGS10":  "10yr",
    "DGS20":  "20yr",
    "DGS30":  "30yr",
}

# Economic snapshot indicators: key -> (series_id, display_name).
_SNAPSHOT_SERIES = {
    "gdp_growth":    ("A191RL1Q225SBEA",  "Real GDP Growth (% annualized)"),
    "cpi":           ("CPIAUCSL",         "CPI (all items)"),
    "unemployment":  ("UNRATE",           "Unemployment Rate"),
    "fed_funds":     ("FEDFUNDS",         "Federal Funds Rate"),
    "vix":           ("VIXCLS",           "VIX"),
    "credit_spread": ("BAMLH0A0HYM2",    "High Yield OAS"),
    "yield_spread":  ("T10Y2Y",          "10yr-2yr Spread"),
}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _check_api_key() -> bool:
    """Return True if the API key is available."""
    return bool(_api_key)


def _get(endpoint: str, params: dict) -> dict | None:
    """Issue a GET request to FRED and return the parsed JSON, or None."""
    params["api_key"] = _api_key
    params["file_type"] = "json"
    url = f"{BASE_URL}/{endpoint}"
    try:
        resp = requests.get(url, params=params, timeout=15)
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as e:
        # Never log the exception itself: its text holds the URL with the key.
        status = getattr(e.response, "status_code", None)
        logger.error("FRED request failed: %s (%s, status %s)",
                     endpoint, type(e).__name__, status)
        return None


def _csv_observations(
    series_id: str, start_date: str | None = None, end_date: str | None = None
) -> list[dict] | None:
    """All observations from the keyless CSV download, newest first, or None."""
    # A comma or "&" would ask for something other than one series.
    if not _SERIES_ID.fullmatch(series_id):
        return None
    params = {"id": series_id}
    if start_date:
        params["cosd"] = start_date
    if end_date:
        params["coed"] = end_date
    try:
        resp = requests.get(CSV_URL, params=params, timeout=30)
        resp.raise_for_status()
        rows = list(csv.reader(resp.text.splitlines()))[1:]
        return [
            {"date": day, "value": float(raw) if raw not in ("", ".") else None}
            for day, raw in reversed(rows)
        ]
    except (requests.RequestException, ValueError):
        logger.error("FRED download failed for %s", series_id)
        return None


def _fetch_series_info(series_id: str) -> dict:
    """Fetch title and units for a series. Returns {} on failure."""
    data = _get("series", {"series_id": series_id})
    if data is None:
        return {}
    try:
        series = data["seriess"][0]
        return {
            "title": series.get("title", ""),
            "units": series.get("units", ""),
        }
    except (KeyError, IndexError):
        logger.warning("Could not parse series info for %s", series_id)
        return {}


def _latest_value(series_id: str) -> dict | None:
    """Fetch the most recent observation for *series_id*.

    Returns ``{"value": float_or_str, "date": str}`` or None.
    """
    if not _check_api_key():
        # Far enough back to include the latest quarterly figure.
        since = (date.today() - timedelta(days=400)).isoformat()
        rows = _csv_observations(series_id, since)
        if not rows:
            return None
        return next((o for o in rows if o["value"] is not None), rows[0])

    data = _get(
        "series/observations",
        {"series_id": series_id, "sort_order": "desc", "limit": 10},
    )
    if data is None:
        return None
    try:
        observations = data["observations"]
        # FRED uses "." for holidays and other gaps; skip to the last real one.
        obs = next((o for o in observations if o["value"] != "."), observations[0])
        value = float(obs["value"]) if obs["value"] != "." else None
        return {"value": value, "date": obs["date"]}
    except (KeyError, IndexError, ValueError):
        logger.warning("Could not parse latest value for %s", series_id)
        return None


def _latest_values(series_ids) -> list[dict | None]:
    """Latest value of each series, fetched together: one at a time takes ~30s."""
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(_latest_value, series_ids))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_series(
    series_id: str,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 100,
) -> dict | None:
    """Fetch observations for a FRED series.

    Parameters
    ----------
    series_id:
        FRED series identifier (e.g. ``"GDP"``, ``"UNRATE"``).
    start_date, end_date:
        Optional ISO date strings (``"YYYY-MM-DD"``) to bound the query.
    limit:
        Maximum number of observations to return (most recent first).

    Returns
    -------
    dict | None
        ``{series_id, title, units, observations: [{date, value}]}``
        or None on failure. Without a key, title and units are empty.
    """
    limit = max(1, limit)
    if not _check_api_key():
        rows = _csv_observations(series_id, start_date, end_date)
        if rows is None:
            return None
        return {
            "series_id": series_id,
            "title": "",
            "units": "",
            "observations": rows[:limit],
        }

    try:
        # Observations -------------------------------------------------------
        params: dict = {
            "series_id": series_id,
            "sort_order": "desc",
            "limit": limit,
        }
        if start_date is not None:
            params["observation_start"] = start_date
        if end_date is not None:
            params["observation_end"] = end_date

        obs_data = _get("series/observations", params)
        if obs_data is None:
            return None

        observations = []
        for obs in obs_data.get("observations", []):
            raw = obs.get("value")
            value = float(raw) if raw not in (None, ".") else None
            observations.append({"date": obs.get("date"), "value": value})

        # Series metadata ----------------------------------------------------
        info = _fetch_series_info(series_id)

        return {
            "series_id": series_id,
            "title": info.get("title", ""),
            "units": info.get("units", ""),
            "observations": observations,
        }
    except Exception:
        logger.exception("get_series failed for %s", series_id)
        return None


def get_yield_curve() -> dict | None:
    """Fetch the current US Treasury yield curve.

    Returns
    -------
    dict | None
        ``{date, rates: {1mo: x, ..., 30yr: x}, inverted: bool,
        spread_10y2y: float}`` or None when nothing could be fetched.
    """
    try:
        rates: dict[str, float | None] = {}
        latest_date: str | None = None

        results = _latest_values(_YIELD_CURVE_SERIES)
        for label, result in zip(_YIELD_CURVE_SERIES.values(), results):
            if result is not None:
                rates[label] = result["value"]
                # Track the most recent date across all maturities.
                if latest_date is None or (
                    result["date"] is not None and result["date"] > latest_date
                ):
                    latest_date = result["date"]
            else:
                rates[label] = None

        if all(value is None for value in rates.values()):
            return None

        rate_10y = rates.get("10yr")
        rate_2y = rates.get("2yr")

        if rate_10y is not None and rate_2y is not None:
            spread = round(rate_10y - rate_2y, 4)
            inverted = rate_10y < rate_2y
        else:
            spread = None
            inverted = None

        return {
            "date": latest_date,
            "rates": rates,
            "inverted": inverted,
            "spread_10y2y": spread,
        }
    except Exception:
        logger.exception("get_yield_curve failed")
        return None


def get_economic_snapshot() -> dict | None:
    """Fetch latest values for key macroeconomic indicators.

    Returns
    -------
    dict | None
        ``{date, indicators: {gdp_growth: {value, date, name}, ...}}``
        or None when nothing could be fetched.
    """
    try:
        indicators: dict[str, dict] = {}
        latest_date: str | None = None

        results = _latest_values(sid for sid, _ in _SNAPSHOT_SERIES.values())
        for (key, (series_id, display_name)), result in zip(_SNAPSHOT_SERIES.items(), results):
            if result is not None:
                indicators[key] = {
                    "value": result["value"],
                    "date": result["date"],
                    "name": display_name,
                    "series_id": series_id,
                }
                if latest_date is None or (
                    result["date"] is not None and result["date"] > latest_date
                ):
                    latest_date = result["date"]
            else:
                indicators[key] = {
                    "value": None,
                    "date": None,
                    "name": display_name,
                    "series_id": series_id,
                }

        if all(item["value"] is None for item in indicators.values()):
            return None

        return {
            "date": latest_date,
            "indicators": indicators,
        }
    except Exception:
        logger.exception("get_economic_snapshot failed")
        return None


def search_series(query: str, limit: int = 10) -> list[dict] | None:
    """Search FRED for series matching *query*.

    Parameters
    ----------
    query:
        Free-text search string (e.g. ``"consumer price index"``).
    limit:
        Maximum number of results.

    Returns
    -------
    list[dict] | None
        ``[{series_id, title, frequency, units, popularity}]``
        or a single ``{error}`` element, or None on failure. Without a key only
        a built-in list of common series is searched.
    """
    if not _check_api_key():
        found = fred_catalog.search(query, max(1, limit))
        if found:
            return found
        return [{"error": "Not in the built-in list of common series. A free "
                          "FRED_API_KEY searches all of FRED."}]

    try:
        data = _get(
            "series/search",
            {"search_text": query, "limit": limit},
        )
        if data is None:
            return None

        results = []
        for series in data.get("seriess", []):
            results.append({
                "series_id": series.get("id", ""),
                "title": series.get("title", ""),
                "frequency": series.get("frequency", ""),
                "units": series.get("units", ""),
                "popularity": series.get("popularity", 0),
            })

        return results
    except Exception:
        logger.exception("search_series failed for query=%s", query)
        return None
