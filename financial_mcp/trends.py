"""Google Trends data retrieval via pytrends.

Every public function catches exceptions internally and returns None or an
empty container — callers never need to handle pytrends errors.  Google
Trends is notoriously flaky (rate limits, geo-blocks, session expiry), so
a fresh TrendReq instance is created per call and a 1-second delay is
inserted before each API hit.
"""

import logging
import time
import xml.etree.ElementTree as ET

import requests

logger = logging.getLogger(__name__)

try:
    from pytrends.request import TrendReq
except ImportError:
    TrendReq = None  # type: ignore[assignment,misc]
    logger.warning(
        "pytrends is not installed — Google Trends functions will return None. "
        "Install it with: pip install pytrends"
    )

VALID_TIMEFRAMES = frozenset({
    "now 7-d",
    "today 1-m",
    "today 3-m",
    "today 12-m",
    "today 5-y",
})

_MAX_KEYWORDS = 5

_API_DELAY_SECONDS = 1

_TRENDING_RSS = "https://trends.google.com/trending/rss"

_GEO_CODES = {
    "united_states": "US",
    "united_kingdom": "GB",
    "canada": "CA",
    "australia": "AU",
    "india": "IN",
    "germany": "DE",
    "france": "FR",
    "japan": "JP",
    "brazil": "BR",
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_search_interest(
    keywords: list[str],
    timeframe: str = "today 3-m",
) -> dict | None:
    """Return search-interest time series for *keywords*, or None on failure.

    *keywords* may contain up to 5 terms (Google Trends limit).  Values in
    the returned data are 0-100 (relative interest within the timeframe).

    Returns::

        {
            "keywords": ["AAPL", "MSFT"],
            "timeframe": "today 3-m",
            "data": [
                {"date": "2026-01-04", "AAPL": 72, "MSFT": 55},
                ...
            ],
        }
    """
    if TrendReq is None:
        return None

    if not keywords or len(keywords) > _MAX_KEYWORDS:
        logger.error(
            "get_search_interest: keywords must be a non-empty list of "
            "at most %d items, got %d",
            _MAX_KEYWORDS,
            len(keywords) if keywords else 0,
        )
        return None

    if timeframe not in VALID_TIMEFRAMES:
        logger.error(
            "get_search_interest: invalid timeframe %r (valid: %s)",
            timeframe,
            ", ".join(sorted(VALID_TIMEFRAMES)),
        )
        return None

    try:
        pytrends = TrendReq()
        pytrends.build_payload(keywords, timeframe=timeframe)
        time.sleep(_API_DELAY_SECONDS)
        df = pytrends.interest_over_time()

        if df is None or df.empty:
            logger.info(
                "get_search_interest: empty result for %s", keywords
            )
            return None

        # Drop the boolean 'isPartial' column that pytrends appends.
        if "isPartial" in df.columns:
            df = df.drop(columns=["isPartial"])

        records: list[dict] = []
        for date, row in df.iterrows():
            entry: dict = {"date": date.strftime("%Y-%m-%d")}
            for kw in keywords:
                if kw in row:
                    entry[kw] = int(row[kw])
            records.append(entry)

        return {
            "keywords": keywords,
            "timeframe": timeframe,
            "data": records,
        }
    except Exception:
        logger.exception("get_search_interest failed for %s", keywords)
        return None


def get_trending_searches(country: str = "united_states") -> list[str] | None:
    """Return currently trending search terms for *country*, or None on failure.

    *country* is a name such as ``"united_states"`` or a two-letter code.
    Reads Google Trends' public RSS feed.
    """
    try:
        key = country.strip().lower().replace(" ", "_")
        geo = _GEO_CODES.get(key, key.upper())
        resp = requests.get(_TRENDING_RSS, params={"geo": geo}, timeout=15)
        resp.raise_for_status()

        items = ET.fromstring(resp.content).findall("./channel/item/title")
        return [item.text for item in items if item.text] or None
    except Exception:
        logger.exception(
            "get_trending_searches failed for country=%s", country
        )
        return None
