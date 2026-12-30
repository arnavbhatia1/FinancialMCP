# Changelog

All notable changes to **financial-mcp-server** are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/).

## [0.1.16] - 2026-12-29

### Changed
- `get_sec_filings` and `get_insider_trades` work without `SEC_USER_AGENT`;
  the package identifies itself to SEC with the project's own contact.
- `search_fred_series` works without a FRED key, over a built-in list of common
  series. With a key it still searches all of FRED.

## [0.1.15] - 2026-12-29

### Changed
- `get_economic_indicator`, `get_yield_curve` and `get_economic_snapshot` work
  without a FRED key, using FRED's public CSV download. Without a key, series
  titles and units are empty.

### Fixed
- With debug logging on, the FRED API key appeared in the logs.
- A FRED outage returned a yield curve or snapshot of blanks instead of an error.

## [0.1.14] - 2026-12-29

### Changed — check these before upgrading
- Network transports listen on `127.0.0.1`; set `FINANCIAL_MCP_HOST` to expose.
- `get_sec_filings` and `get_insider_trades` need `SEC_USER_AGENT`
  (`Your Name you@example.com`); the package no longer ships a contact.
- Scores differ: see the scoring fixes below. `relative_strength` is now excess
  return over SPY, not a ratio.
- `config.yaml` in the working directory is no longer read.
- Requires `mcp>=1.23` and `yfinance>=1.0`.

### Added
- `list_portfolios` tool; `streamable-http` transport.
- Fractional shares; any positive starting capital.
- Splits and dividends are applied to holdings and listed in `get_trades`.

### Fixed
- **Paper trading:** a negative buy added cash; concurrent trades could
  overspend; non-USD symbols were charged as dollars; risk and rebalance used
  cost instead of market value; the sector risk penalty was always zero.
- **Scoring:** single-ticker momentum was always 50; negative multiples scored
  as bargains; JSON `sentiment` crashed; unknown tickers scored 50.
- **Market tools:** today's bar was excluded; scanner outages looked like
  "nothing found"; an unlisted option expiry silently used another.
- **Sources:** FRED failures logged the API key; "GDP Growth" was the GDP level;
  TIPS auction filter returned nothing.
- **Inputs:** an empty market name returned a signal for an unrelated future;
  malformed symbols and empty searches now error, and counts are bounded.
- **Server:** one slow tool stalled all others; output could contain `NaN`.
- **Long-running portfolios:** a split looked like a crash; dividends were
  never paid; bond funds were stress-tested as stocks; Sharpe treated gaps
  between snapshots as single days.
- **Regime:** `HIGH_VOLATILITY` now requires an elevated VIX.
- CFTC tools could answer for the wrong contract or mix several contracts in
  one signal. Names now match in any case and resolve to a single contract.
- `search_sec_filings` returned broken links, the file number as `cik`, and an
  empty `filing_type`.
- `get_trending_searches` failed: the endpoint it used returns 404. It now
  reads Google Trends' RSS feed.
- `get_treasury_auctions` showed no rate for bills; added `high_discount_rate`.
- `search_fred_series` without a key now returns an error, not a result row.

## [0.1.13] - 2026-12-29

### Fixed
- Server crashed on startup on fresh installs: `mcp` 2.0 removed
  `mcp.server.fastmcp`. The dependency is now pinned to `mcp[cli]>=1.0.0,<2`.

## [0.1.12] - 2026-06-10

### Added
Nine new tools (33 → 42) so agents can see price action, events, and
positioning — not just fundamentals:

- **Price action & technicals** (`financial_mcp/technicals.py`):
  - `get_price_history` — raw OHLCV bars for any period/interval.
  - `get_technical_indicators` — RSI(14), MACD(12/26/9), SMA 20/50/200,
    Bollinger Bands, ATR, 52-week levels, volume ratio, golden/death cross,
    plus a plain-English `summary` an LLM can read at a glance.
  - `get_sector_performance` — the 11 SPDR sector ETFs vs SPY over
    1d/5d/1mo/3mo, ranked, with leaders/laggards (one batched download).
- **Company intelligence** (`financial_mcp/company.py`):
  - `get_ticker_news` — latest headlines (handles both yfinance news shapes).
  - `get_earnings_info` — next earnings date, EPS estimates, recent surprises.
  - `get_analyst_ratings` — price targets, upside %, recommendation trend.
  - `get_options_snapshot` — put/call volume & OI ratios, ATM implied
    volatility, max pain, sentiment hint.
- **Macro & market**:
  - `search_fred_series` — find FRED series IDs by keyword (the FRED search
    API existed in the client but was never exposed as a tool).
  - `get_market_brief` — one-call situational awareness composing regime,
    VIX, sector rotation, and the Treasury yield curve; each part degrades
    independently so one upstream outage can't blank the brief.
- `market_data.get_history` — public TTL-cached OHLCV accessor shared by the
  new technical layer.
- Offline unit tests for all new computation/parsing logic (indicator math,
  news/earnings/recommendation parsers, options metrics, max pain).

## [0.1.11] - 2026-06-01

### Added
- `scan_universe` now returns the latest `price` for each scored symbol, fetched
  in a single batched `yf.download` (`market_data.get_batch_prices`). Callers
  (e.g. an autonomous trading bot) can rank a universe *and* size positions from
  one tool call instead of issuing a separate price lookup per ticker.

## [0.1.10] - 2026-06-01

### Fixed
- **Market data now works from cloud / datacenter hosts** (Streamlit Cloud, AWS,
  GCP). Yahoo blocks requests with a non-browser TLS fingerprint, so `yfinance`
  worked on a laptop but returned empty prices/fundamentals/momentum on cloud.
  All yfinance access now goes through a `curl_cffi` session impersonating Chrome
  (`market_data`, `anomaly`, `regime`), which presents a real browser fingerprint.
- `get_current_price` now reads from price history first (reachable on cloud even
  when the `.info`/quote endpoint is throttled) before falling back to `.info`.

### Added
- Short in-process TTL cache for `.info` / history lookups, cutting yfinance call
  volume (and thus rate-limiting) when the same tickers are scanned repeatedly.
- `curl_cffi` is now an explicit dependency.

## [0.1.9] - 2026-06-01

### Fixed
- Corrected the PyPI project links (Homepage / Repository / Issues), which
  pointed at a non-existent `arnavbhat1/financial-mcp` repo and 404'd. They now
  point to `arnavbhatia1/FinancialMCP`.

### Added
- `Changelog` project link, so the changelog is reachable from the PyPI sidebar.
- Automated release notes: every PyPI publish now also creates a matching
  GitHub Release populated with that version's changelog entry.

## [0.1.8] - 2026-06-01

### Fixed
- **Treasury interest-rate tool** (`get_treasury_rates`) returned no data — it
  filtered on `security_type_desc` (which only holds *Marketable* /
  *Non-marketable*) instead of `security_desc` (*Treasury Bills/Notes/Bonds/
  TIPS*). Now returns rates, and the fetch window widens for small day counts.
- **Treasury daily yield curve** (`get_treasury_yield_curve`) returned no data —
  the legacy `data.treasury.gov` OData feed was retired and now serves HTML.
  Switched to Treasury's daily-yield-curve XML feed (parsed with the standard
  library; no new dependencies).
- **Scoring**: a ticker with no fundamentals/momentum/sentiment now scores a
  neutral **50** instead of a misleading **100** (risk is a penalty, not
  evidence of value, so a zero penalty no longer inverts into a top score).

### Added
- Opt-in live data tests (`pytest -m network`) covering price, Treasury rates,
  Treasury yield curve, market regime, and SEC EDGAR. CI runs them
  **non-blocking**, so upstream API outages surface without blocking a release.
- README rewritten as a step-by-step setup guide (quick start, per-app config
  for Claude Desktop / Claude Code / Cursor / generic MCP, troubleshooting).

### Removed
- Dead code from the retired Treasury OData path.

## [0.1.7] - 2026-06-01

### Fixed
- **stdio transport is now the default** — the entry point hardcoded SSE, so the
  documented `uvx` / Claude Desktop / Claude Code integration never responded.
  Use `--transport sse` (or `FINANCIAL_MCP_TRANSPORT=sse`) for the network
  server. All logging goes to stderr so it can't corrupt the stdio channel.
- **Works when pip-installed** — config now falls back to built-in defaults (no
  `config.yaml` required), and the SQLite database resolves to a writable path
  (`~/.financial-mcp/`, overridable via `FINANCIAL_MCP_DB_PATH`) instead of a
  read-only location under `site-packages`. Database init is guarded so the
  read-only market/macro tools still load even if the DB path is unwritable.

### Added
- Configuration via environment variables: `FRED_API_KEY`,
  `FINANCIAL_MCP_DB_PATH`, `FINANCIAL_MCP_CONFIG`, `FINANCIAL_MCP_TRANSPORT`.
- Offline test suite plus a CI gate: tests must pass before publishing, and
  docs-only pushes no longer consume a version number.
- Documented all 33 tools (the 8 portfolio / paper-trading tools were missing).

### Removed
- Broken packaging reference to a `config.yaml` outside the package.
