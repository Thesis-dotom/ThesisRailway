"""Recover missing fiscal EPS from the provider's dated income statement fields.

Yahoo field names documented in https://github.com/ranaroussi/yfinance/issues/3083
and https://github.com/ranaroussi/yfinance/pull/3086. Fail closed on schema changes.
"""
from urllib.parse import quote

from financials import _eps_metrics
from scoring import age_days, utcnow, valid

FIELDS = {"EQ4P8_12M": "eps", "EQAFC_12M": "shares", "EQ2CG_12M": "revenue",
          "annualNetIncomeCommonStockholders": "common", "annualNetIncome": "net"}


def parse_eps_series(payload, symbol):
    rows = {}
    for block in payload["timeseries"]["result"]:
        meta = block.get("meta", {})
        if meta.get("symbol") not in ([symbol], symbol):
            continue
        for field, key in FIELDS.items():
            for cell in block.get(field, []):
                if not cell or cell.get("periodType", "12M") != "12M":
                    continue
                value = (cell.get("restatedValue") or cell.get("reportedValue") or {}).get("raw")
                if not valid(value) or not cell.get("asOfDate"):
                    continue
                row = rows.setdefault(cell["asOfDate"], {})
                cur = cell.get("currencyCode")
                if cur and key != "shares":
                    if cur != row.setdefault("currency", cur):
                        return {}
                if row.setdefault(key, value) != value:
                    return {}
    return rows


def request_eps(ticker, symbol):
    """One bounded call using the same provider session and rate-limit guard."""
    try:
        stamp = int(utcnow().timestamp())
        url = ("https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/"
               + quote(symbol, safe=""))
        response = ticker._data.get(url=url, params={"symbol":symbol, "type":",".join(FIELDS),
                                    "period1":stamp-6*366*86400, "period2":stamp+86400}, timeout=6)
        response.raise_for_status()
        return {"symbol": symbol, "rows": parse_eps_series(response.json(), symbol),
                "as_of": utcnow().isoformat()}
    except Exception:
        return {}


def needs_eps(report):
    rows = (report.get("annual_periods") or [])[:3]
    return (report.get("eps_growth_state") == "missing" and bool(report.get("quality_window_years"))
            and len(rows) == 3 and all(r.get("diluted_eps") is None and
                                       r.get("diluted_shares") is None for r in rows))


def fill_eps(report, series, now):
    """Require the entire series, exact dates and corroborating statement amounts."""
    if not needs_eps(report) or not series or series.get("symbol") != report.get("symbol"):
        return False
    if not 0 <= age_days(series.get("as_of"), now) <= .25:
        return False
    rows = report["annual_periods"][:3]
    additional = []
    for row in rows:
        extra = series.get("rows", {}).get(row["period_end"], {})
        if not report.get("financial_currency") or extra.get("currency") != report["financial_currency"]:
            return False
        eps, shares = extra.get("eps"), extra.get("shares")
        income = extra.get("common", extra.get("net"))
        if not all(valid(x) for x in (eps, shares, income, extra.get("revenue"))) or shares <= 0:
            return False
        if row.get("net_income") != income or row.get("revenue") != extra["revenue"]:
            return False
        # Allow EPS rounding and small common-share attribution differences only.
        if abs(eps - income / shares) > .011 + .02 * abs(eps):
            return False
        additional.append((eps, shares))
    years = (age_days(rows[2]["period_end"], now) - age_days(rows[0]["period_end"], now)) / 365.25
    if not 1.6 <= years <= 2.4:
        return False
    for row, (eps, shares) in zip(rows, additional):
        row.update(diluted_eps=eps, diluted_shares=shares)
    report["eps_retrieved_at"] = series["as_of"]
    report["eps_method"] = "matched_annual_series"
    _eps_metrics(report, rows, years)
    return True

def verify_eps(report, series, now, prior):
    """A conflicting current value must never be hidden by the archive."""
    if not needs_eps(report) or fill_eps(report, series, now) or not prior:
        return
    if series.get("symbol") != report.get("symbol"):
        return
    for saved in (prior.get("annual_periods") or [])[:3]:
        candidate = series.get("rows", {}).get(saved["period_end"], {}).get("eps")
        previous = saved.get("diluted_eps")
        if valid(candidate) and valid(previous) and abs(candidate - previous) > .005:
            report["eps_conflict"] = True
            return
