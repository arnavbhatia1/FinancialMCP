"""Common FRED series, searchable when no API key is set."""

import re

# id | frequency | units | title | other words people search for
_ROWS = """
GDPC1|Quarterly|Billions of chained dollars|Real GDP (Gross Domestic Product)|gdp economy output
A191RL1Q225SBEA|Quarterly|Percent change, annualized|Real GDP Growth Rate|economy growth
GDP|Quarterly|Billions of dollars|Nominal GDP (Gross Domestic Product)|economy
CPIAUCSL|Monthly|Index|Consumer Price Index, All Items|cpi inflation prices
CPILFESL|Monthly|Index|Consumer Price Index Less Food and Energy|core cpi inflation
PCEPI|Monthly|Index|PCE Price Index|inflation prices
PCEPILFE|Monthly|Index|Core PCE Price Index|inflation fed target
PPIACO|Monthly|Index|Producer Price Index, All Commodities|ppi wholesale inflation
T10YIE|Daily|Percent|10-Year Breakeven Inflation Rate|expected inflation expectations
MICH|Monthly|Percent|University of Michigan Inflation Expectation|consumer expected
UNRATE|Monthly|Percent|Unemployment Rate|jobs labor
PAYEMS|Monthly|Thousands of persons|All Employees, Total Nonfarm|jobs payrolls employment labor
ICSA|Weekly|Number|Initial Jobless Claims|unemployment labor
CIVPART|Monthly|Percent|Labor Force Participation Rate|jobs employment
JTSJOL|Monthly|Thousands|Job Openings, Total Nonfarm|jolts labor
CES0500000003|Monthly|Dollars per hour|Average Hourly Earnings, Private|wages pay
FEDFUNDS|Monthly|Percent|Federal Funds Effective Rate|fed funds interest rate policy
DFF|Daily|Percent|Federal Funds Effective Rate, Daily|fed funds interest
SOFR|Daily|Percent|Secured Overnight Financing Rate|interest rate
DPRIME|Daily|Percent|Bank Prime Loan Rate|interest
DGS3MO|Daily|Percent|3-Month Treasury Yield|t-bill interest rate
DGS2|Daily|Percent|2-Year Treasury Yield|bond interest rate
DGS10|Daily|Percent|10-Year Treasury Yield|bond interest rate
DGS30|Daily|Percent|30-Year Treasury Yield|bond interest rate
T10Y2Y|Daily|Percent|10-Year minus 2-Year Treasury Spread|yield curve inversion recession
T10Y3M|Daily|Percent|10-Year minus 3-Month Treasury Spread|yield curve inversion recession
DFII10|Daily|Percent|10-Year Real Treasury Yield (TIPS)|real interest rate
MORTGAGE30US|Weekly|Percent|30-Year Fixed Mortgage Rate|housing home loan
MORTGAGE15US|Weekly|Percent|15-Year Fixed Mortgage Rate|housing home loan
BAMLH0A0HYM2|Daily|Percent|High Yield Bond Spread|credit junk oas
BAMLC0A0CM|Daily|Percent|Investment Grade Corporate Bond Spread|credit oas
BAA10Y|Daily|Percent|Baa Corporate Yield minus 10-Year Treasury|credit spread
VIXCLS|Daily|Index|CBOE Volatility Index (VIX)|fear stock market
SP500|Daily|Index|S&P 500|stock market equities
NASDAQCOM|Daily|Index|NASDAQ Composite|stock market equities
NFCI|Weekly|Index|Chicago Fed National Financial Conditions Index|stress
M2SL|Monthly|Billions of dollars|M2 Money Supply|money stock liquidity
WALCL|Weekly|Millions of dollars|Federal Reserve Total Assets|balance sheet liquidity qe
HOUST|Monthly|Thousands of units|Housing Starts|home construction
PERMIT|Monthly|Thousands of units|Building Permits|housing construction
CSUSHPISA|Monthly|Index|Case-Shiller US Home Price Index|housing house prices
INDPRO|Monthly|Index|Industrial Production|manufacturing output
RSAFS|Monthly|Millions of dollars|Retail Sales|consumer spending
PCE|Monthly|Billions of dollars|Personal Consumption Expenditures|consumer spending
PSAVERT|Monthly|Percent|Personal Saving Rate|savings consumer
UMCSENT|Monthly|Index|University of Michigan Consumer Sentiment|confidence
USREC|Monthly|0 or 1|US Recession Indicator|nber
SAHMREALTIME|Monthly|Percentage points|Sahm Rule Recession Indicator|unemployment
DTWEXBGS|Daily|Index|Trade Weighted US Dollar Index|currency fx
DEXUSEU|Daily|US dollars per euro|US Dollar to Euro Exchange Rate|currency fx
DEXJPUS|Daily|Yen per US dollar|Japanese Yen Exchange Rate|currency fx
DCOILWTICO|Daily|Dollars per barrel|Crude Oil Price, WTI|energy
DCOILBRENTEU|Daily|Dollars per barrel|Crude Oil Price, Brent|energy
GASREGW|Weekly|Dollars per gallon|US Regular Gasoline Price|gas energy
GFDEBTN|Quarterly|Millions of dollars|Total Federal Public Debt|government national debt
GFDEGDQ188S|Quarterly|Percent of GDP|Federal Debt to GDP|government national
FYFSD|Annual|Millions of dollars|Federal Surplus or Deficit|government budget
"""


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def search(query: str, limit: int) -> list[dict]:
    """Series whose id, title or keywords contain every word of *query*."""
    wanted = _words(query)
    if not wanted:
        return []
    matches = []
    for order, line in enumerate(_ROWS.strip().splitlines()):
        series_id, frequency, units, title, keywords = line.split("|")
        if not wanted <= _words(f"{series_id} {title} {keywords}"):
            continue
        # An exact id wins, then title matches, then the order of the list.
        rank = (series_id.lower() != query.strip().lower(), -len(wanted & _words(title)), order)
        matches.append((rank, {
            "series_id": series_id, "title": title,
            "frequency": frequency, "units": units,
        }))
    return [row for _, row in sorted(matches, key=lambda m: m[0])][:limit]
