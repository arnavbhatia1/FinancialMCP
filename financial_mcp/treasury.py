"""US Treasury data retrieval module.

Provides functions to fetch treasury interest rates, yield curve data,
national debt figures, and auction results via the Treasury.gov Fiscal Data
API (https://api.fiscaldata.treasury.gov) and the Treasury OData feed.
No authentication is required.

Every public function catches exceptions internally and returns None or an
empty container -- callers never need to handle Treasury API errors.
"""

import logging
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

import requests

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

_SESSION = requests.Session()
_SESSION.headers.update({
    "User-Agent": "FinancialMCP/1.0 (financial-mcp-server)",
    "Accept": "application/json",
})

_FISCAL_DATA_BASE = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service"
)

# The legacy data.treasury.gov OData feed was retired (it now returns an HTML
# page). The daily par yield curve is published as an OData/Atom XML feed here:
_TREASURY_YIELD_XML = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "pages/xml?data=daily_treasury_yield_curve&field_tdr_date_value={year}"
)

# XML namespaces used by the Treasury Atom feed.
_ATOM_NS = {
    "a": "http://www.w3.org/2005/Atom",
    "m": "http://schemas.microsoft.com/ado/2007/08/dataservices/metadata",
    "d": "http://schemas.microsoft.com/ado/2007/08/dataservices",
}

_ALLOWED_SECURITY_TYPES = {
    "Treasury Bills",
    "Treasury Notes",
    "Treasury Bonds",
    "Treasury Inflation-Protected Securities (TIPS)",
}

_YIELD_CURVE_FIELDS = {
    "BC_1MONTH":  "1mo",
    "BC_2MONTH":  "2mo",
    "BC_3MONTH":  "3mo",
    "BC_6MONTH":  "6mo",
    "BC_1YEAR":   "1yr",
    "BC_2YEAR":   "2yr",
    "BC_3YEAR":   "3yr",
    "BC_5YEAR":   "5yr",
    "BC_7YEAR":   "7yr",
    "BC_10YEAR":  "10yr",
    "BC_20YEAR":  "20yr",
    "BC_30YEAR":  "30yr",
}

_REQUEST_TIMEOUT = 15  # seconds


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _fiscal_get(url: str) -> requests.Response | None:
    """Perform a GET against a Fiscal Data or Treasury endpoint.

    Returns the Response on success, or None on any failure.
    """
    try:
        resp = _SESSION.get(url, timeout=_REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp
    except Exception:
        logger.exception("Treasury request failed: %s", url)
        return None


def _safe_float(value) -> float | None:
    """Coerce *value* to float, returning None if conversion fails."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_treasury_rates(days: int = 30) -> dict | None:
    """Average interest rates for marketable Treasury securities.

    The source is monthly. Rows dated within the last *days* are returned, and
    always at least the latest month.

    Returns ``{"rates": [{"date": ..., "security_type": ...,
    "avg_interest_rate": ...}, ...]}`` or None on failure.
    """
    try:
        # ~20 rows per month; 1000 rows is about four years.
        url = (
            f"{_FISCAL_DATA_BASE}/v2/accounting/od/avg_interest_rates"
            f"?sort=-record_date&page[size]=1000"
        )
        resp = _fiscal_get(url)
        if resp is None:
            return None

        # The human-readable security name lives in `security_desc`;
        # `security_type_desc` only holds "Marketable"/"Non-marketable".
        rates = [
            {
                "date": rec.get("record_date", ""),
                "security_type": rec.get("security_desc"),
                "avg_interest_rate": _safe_float(rec.get("avg_interest_rate_amt")),
            }
            for rec in resp.json().get("data", [])
            if rec.get("security_desc") in _ALLOWED_SECURITY_TYPES
        ]
        if not rates:
            return {"rates": []}

        cutoff = (date.today() - timedelta(days=max(days, 0))).isoformat()
        cutoff = min(cutoff, max(r["date"] for r in rates))
        return {"rates": [r for r in rates if r["date"] >= cutoff]}
    except Exception:
        logger.exception("get_treasury_rates failed")
        return None


def _fetch_yield_xml(year: int) -> list[dict]:
    """Fetch and parse the Treasury daily yield-curve Atom feed for *year*.

    Returns a list of ``{"date": ..., "1mo": ..., ...}`` rows (oldest first),
    or an empty list if the year has no data.
    """
    resp = _fiscal_get(_TREASURY_YIELD_XML.format(year=year))
    if resp is None:
        return []

    root = ET.fromstring(resp.content)
    rows: list[dict] = []
    for props in root.findall(".//m:properties", _ATOM_NS):
        date_el = props.find("d:NEW_DATE", _ATOM_NS)
        date_str = (date_el.text or "").split("T")[0] if date_el is not None else ""
        row: dict = {"date": date_str}
        for xml_key, label in _YIELD_CURVE_FIELDS.items():
            el = props.find(f"d:{xml_key}", _ATOM_NS)
            row[label] = _safe_float(el.text if el is not None else None)
        rows.append(row)
    return rows


def get_yield_curve_daily(days: int = 5) -> list[dict] | None:
    """Return the daily Treasury par yield curve for the most recent *days* days.

    Sourced from Treasury's daily yield-curve XML feed (the legacy OData feed
    was retired). Each row has ``"date"`` plus maturity keys (``"1mo"``,
    ``"2mo"``, ... ``"30yr"``), with yields in percent. Returns the rows
    newest-first, or None on failure.
    """
    try:
        year = datetime.now(timezone.utc).year
        days = max(days, 1)
        rows = _fetch_yield_xml(year)
        # Early in a year the current feed holds few (or no) days.
        if len(rows) < days:
            rows = _fetch_yield_xml(year - 1) + rows

        # Feed is chronological; newest dates are last. Return newest-first.
        rows.sort(key=lambda r: r["date"], reverse=True)
        return rows[:days]
    except Exception:
        logger.exception("get_yield_curve_daily failed")
        return None


# How the API is asked for each kind of security. TIPS and floating-rate notes
# are stored as notes and bonds with a flag, not as types of their own.
_AUCTION_FILTERS = {
    "bill": "security_type:eq:Bill",
    "note": "security_type:eq:Note",
    "bond": "security_type:eq:Bond",
    "tips": "inflation_index_security:eq:Yes",
    "frn": "floating_rate:eq:Yes",
}


def get_treasury_auctions(
    security_type: str | None = None,
    days: int = 30,
) -> list[dict] | None:
    """Treasury auctions from the last *days* days, plus announced ones.

    *security_type* is Bill, Note, Bond, TIPS or FRN. If the source has nothing
    that recent, the window ends at its latest auction instead, so check
    ``auction_date``.

    Returns a list of dicts with keys: auction_date, security_type,
    security_term, high_yield, high_discount_rate, bid_to_cover_ratio,
    total_accepted. None on failure. Raises ValueError for an unknown type.
    """
    clause = None
    if security_type:
        clause = _AUCTION_FILTERS.get(security_type.strip().lower())
        if clause is None:
            raise ValueError(
                f"Unknown security_type '{security_type}'. "
                "Use Bill, Note, Bond, TIPS or FRN."
            )
    try:
        url = (
            f"{_FISCAL_DATA_BASE}/v1/accounting/od/auctions_query"
            f"?sort=-auction_date&page[size]=1000"
        )
        if clause:
            url += f"&filter={clause}"

        resp = _fiscal_get(url)
        if resp is None:
            return None

        records = resp.json().get("data", [])
        if not records:
            return []

        latest = date.fromisoformat(records[0]["auction_date"])
        start = (min(date.today(), latest) - timedelta(days=max(days, 0))).isoformat()

        return [
            {
                "auction_date": rec.get("auction_date", ""),
                "security_type": rec.get("security_type", ""),
                "security_term": rec.get("security_term", ""),
                "high_yield": _safe_float(rec.get("high_yield")),
                # Bills are sold at a discount and report this instead.
                "high_discount_rate": _safe_float(rec.get("high_discnt_rate")),
                "bid_to_cover_ratio": _safe_float(rec.get("bid_to_cover_ratio")),
                "total_accepted": _safe_float(rec.get("total_accepted")),
            }
            for rec in records
            if rec.get("auction_date", "") >= start
        ]
    except Exception:
        logger.exception("get_treasury_auctions failed")
        return None
