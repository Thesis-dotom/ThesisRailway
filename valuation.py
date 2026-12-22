"""Build one auditable 12-month valuation window per company."""
from datetime import date
from math import fsum

from financials import divide, annual_metrics
from scoring import age_days, valid, MAX_ANNUAL_DAYS

FLOWS = ("revenue", "net_income", "free_cash_flow", "ebitda")
BALANCES = ("cash", "debt")


def trailing_window(rows, annual_end, now):
    """Use all four quarters or none. Balance-sheet amounts are point-in-time."""
    if len(rows) < 4:
        return None
    rows = rows[:4]
    try:
        dates = [date.fromisoformat(r["period_end"]) for r in rows]
        if annual_end and dates[0] <= date.fromisoformat(annual_end):
            return None
    except (TypeError, ValueError, KeyError):
        return None
    if not 0 <= age_days(rows[0]["period_end"], now) <= 180:
        return None
    if not all(70 <= (a-b).days <= 112 for a, b in zip(dates, dates[1:])):
        return None
    if not 255 <= (dates[0] - dates[-1]).days <= 300:
        return None
    if not all(valid(r.get(key)) for r in rows for key in FLOWS):
        return None
    if not all(valid(rows[0].get(k)) and rows[0][k] >= 0 for k in BALANCES):
        return None
    if any(r["revenue"] <= 0 for r in rows):
        return None
    totals = {k: fsum(r[k] for r in rows) for k in FLOWS}
    totals.update({k: rows[0][k] for k in BALANCES})
    totals.update(period_end=rows[0]["period_end"], basis="TTM",
                  periods=[r["period_end"] for r in rows])
    return totals


def rebuild_inputs(report, now):
    """Recompute ratios from dated amounts before evaluating any peers."""
    annual = report.get("annual_periods") or []
    quarters = report.get("quarterly_periods") or []
    if not annual and not quarters and 'quarterly_periods' not in report:
        return
    for rows in (annual, quarters):
        dates = [date.fromisoformat(r["period_end"]) for r in rows]
        if dates != sorted(set(dates), reverse=True) or any(d > now.date() for d in dates):
            raise ValueError("Invalid sequence of fiscal periods.")
        for row in rows:
            inc, rev, fcf = (row.get(k) for k in ("operating_income", "revenue", "free_cash_flow"))
            debt, equity = row.get("debt"), row.get("equity")
            row.update(operating_margin_pct=divide(inc, rev, 100), fcf_margin_pct=divide(fcf, rev, 100),
                       capital=debt + equity if valid(debt) and valid(equity) else None)
    cap = report.get("market_cap")
    report.update(annual_metrics(annual, cap, report.get("currency"), report.get("financial_currency")))
    if report.get("eps_conflict"):
        report["metric_notes"].append("The latest EPS series disagrees with the saved amounts and failed verification. Quality is withheld.")
    end = report.get("annual_period_end")
    window = trailing_window(quarters, end, now)
    if not window and annual:
        window = {k: annual[0].get(k) for k in FLOWS + BALANCES}
        window.update(period_end=end, basis="FY", periods=[end])
    report["valuation"] = window
    report["valuation_period_end"] = window["period_end"] if window else None
    report["valuation_basis"] = window["basis"] if window else None
    report.update(earnings_yield_pct=None, fcf_yield_pct=None, ebitda_yield_pct=None,
                  simplified_enterprise_value=None)
    if not window:
        return
    if window["basis"] == "FY" and age_days(end, now) > MAX_ANNUAL_DAYS:
        report["metric_notes"].append("The latest complete fiscal year is too old to score.")
        return
    if not report.get("currency_compatible") or not valid(cap) or cap <= 0:
        return
    ev = None
    if all(valid(window.get(k)) and window[k] >= 0 for k in BALANCES):
        ev = cap + window["debt"] - window["cash"]
    report.update(earnings_yield_pct=divide(window["net_income"], cap, 100),
                  fcf_yield_pct=divide(window["free_cash_flow"], cap, 100),
                  ebitda_yield_pct=divide(window["ebitda"], ev, 100), simplified_enterprise_value=ev)
