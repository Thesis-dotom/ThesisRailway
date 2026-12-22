"""Company-specific, reproducible evidence and bounded valuation scenarios."""
from datetime import date
from math import fsum

from scoring import OPPORTUNITY, meets_screen, score_component, valid, score_text, age_days

CUSTOM_CASE = 1000  # UI key outside the preset range
PRICE_CHANGES = (-80, -50, -30, -20, -10, 0, 10, 20, 30, 50)
STRESSES = (0, 10, 20, 30, 40, 50, 75)


def scenario(r, price_change=0, stress=0, *, price=None):
    """Reprice the same business, leaving historical Quality and peer medians fixed."""
    window = r.get("valuation")
    if not r.get("eligible_data") or not window:
        return None
    if price is not None and (not valid(price) or price <= 0 or price > 10_000_000):
        return None
    ratio = price / r["price"] if price is not None else 1 + price_change / 100
    cap = r["market_cap"] * ratio
    ev = cap + window["debt"] - window["cash"]
    if cap <= 0 or ev <= 0:
        return None
    points = []
    for (name, key, weight, bounds), field in zip(OPPORTUNITY, ("net_income", "free_cash_flow", "ebitda")):
        original = window[field]
        flow = original - abs(original) * stress / 100
        base = ev if field == "ebitda" else cap
        pts = score_component(name, flow / base * 100, weight, bounds, r["peer_reference"][key])
        if pts is None:
            return None
        points.append(pts)
    opportunity = fsum(points)
    combined = fsum((r["business_quality"], opportunity))
    return {"opportunity": opportunity, "combined": combined,
            "match": meets_screen(r["business_quality"], combined)}


def scenario_matrix(r, *, price=None):
    """Only render precomputed results. The browser never reimplements scoring."""
    if not r.get("eligible_data") or not r.get("valuation") or r.get("legacy_model") or r.get("historical"):
        return None
    grid = {}
    steps = (*PRICE_CHANGES, CUSTOM_CASE) if price is not None else PRICE_CHANGES
    for change in steps:
        cases = {}
        for stress in STRESSES:
            outcome = (scenario(r, stress=stress, price=price) if change == CUSTOM_CASE
                       else scenario(r, change, stress))
            cases[stress] = None if not outcome else {
                "opportunity": score_text(outcome["opportunity"]),
                "combined": score_text(outcome["combined"]),
                "match": outcome["match"]}
        grid[change] = cases
    return grid


def quarter_comparison(r):
    rows = r.get("quarterly_periods") or []
    if len(rows) < 5:
        return []
    current, prior = rows[0], rows[4]
    try:
        gap = (date.fromisoformat(current["period_end"]) - date.fromisoformat(prior["period_end"])).days
    except (KeyError, TypeError, ValueError):
        return []
    if not 340 <= gap <= 385:
        return []
    result = []
    for key, label in (("revenue","Revenue"), ("net_income","Net income"),
                       ("free_cash_flow","Free cash flow")):
        a, b = current.get(key), prior.get(key)
        if not valid(a) or not valid(b):
            continue
        result.append({"label":label, "new":a, "old":b, "change":(a/b - 1)*100 if b > 0 and a >= 0 else None,
                       "new_date":current["period_end"], "old_date":prior["period_end"]})
    return result


def explain(r, now=None):
    positives, risks, questions = [], [], []
    flags = []
    window = r.get("valuation") or {}
    qtrs = quarter_comparison(r)
    r["quarter_comparison"] = qtrs
    for item in qtrs:
        pct = item["change"]
        if pct is not None and abs(pct) >= 1:
            line = (f"{item['label']} {'rose' if pct > 0 else 'fell'} {abs(pct):.1f}% "
                    f"from the same quarter a year earlier, through {item['new_date']}.")
            (positives if pct > 0 else risks).append(line)
            if pct <= -15:
                flags.append(f"{item['label']} down {abs(pct):.0f}% YoY")
        elif item["old"] >= 0 > item["new"]:
            risks.append(f"{item['label']} turned negative in the quarter ended {item['new_date']}.")
            flags.append(f"Negative quarterly {item['label'].lower()}")
    income, fcf = window.get("net_income"), window.get("free_cash_flow")
    if valid(income) and income <= 0:
        risks.append("The business did not earn a profit in the valuation period. Earnings yield earns zero points.")
        flags.append("No profit")
    if valid(fcf) and fcf <= 0:
        risks.append("Free cash flow was zero or negative. Check whether capital spending or working capital explains the shortfall.")
        flags.append("No positive free cash flow")
    elif valid(income) and income > 0 and valid(fcf) and fcf < .6 * income:
        risks.append(f"Free cash flow was only {fcf/income*100:.0f}% of net income. Check reinvestment and working capital.")
        flags.append("Cash flow trails profit")
        questions.append("Compare capital spending and working capital in the next filing with the current cash shortfall.")
    debt = r.get("net_debt_to_ebitda")
    if valid(debt) and debt >= 3:
        risks.append(f"Annual net debt is {debt:.2f}× EBITDA. Review interest costs and upcoming maturities.")
        flags.append("Leverage ≥3×")
    if valid(debt) and debt < 0:
        positives.append(f"At fiscal year-end, cash and short-term investments exceeded debt by {abs(debt):.2f}× annual EBITDA.")
    if valid(r.get("momentum_pct")) and r["momentum_pct"] <= -30:
        risks.append(f"The six-month return was {r['momentum_pct']:.1f}%. A falling price can lift yields even as expectations worsen.")
        flags.append("Large price decline")
        questions.append("Check recent guidance and customer demand for an explanation of the price decline.")
    for key, label in (("revenue_cagr_pct", "Revenue"), ("eps_cagr_pct", "Diluted EPS")):
        value = r.get(key)
        if valid(value) and r.get("quality_window_years"):
            line = f"{label} {'grew' if value >= 0 else 'fell'} {abs(value):.1f}% per year over the measured fiscal window."
            (positives if value > 0 else risks).append(line)
    if r.get("eps_growth_state") == "nonpositive_history":
        risks.append("At least one fiscal year had zero or negative EPS. The model gives no growth credit for a rebound from a loss.")
    comparisons = []
    for key, label in (("fcf_yield_pct","Free cash flow yield"), ("earnings_yield_pct","Earnings yield"),
                       ("ebitda_yield_pct","EBITDA yield")):
        ref = r["peer_reference"].get(key)
        value = r.get(key)
        if ref and valid(value) and r.get("opportunity_complete"):
            line = (f"{label} is {value:.2f}% versus {ref['median']:.2f}% "
                    f"for the median of {ref['count']} {ref['basis']} peers.")
            comparisons.append(line)
            if value != ref["median"]:
                (positives if value > ref["median"] else risks).append(line)
    stress = scenario(r, 0, 20)
    r["stress_case"] = stress
    if stress and r["screen_match"] and not stress["match"]:
        flags.append("Sensitive to profit declines")
        risks.append(f"A 20% deterioration in the three valuation inputs lowers the total to {score_text(stress['combined'])}, below the screen.")
    if r.get("valuation_basis") == "FY":
        annual_end = r.get("annual_period_end")
        recent = r.get("quarterly_periods") or []
        if not recent or recent[0]["period_end"] > annual_end:
            risks.append(f"Valuation uses the fiscal year ended {annual_end}. A newer complete four-quarter set was unavailable.")
            flags.append("Annual fallback")
    if r.get("valuation_basis") == "TTM" and age_days(r.get("valuation_period_end"), now) > 120:
        flags.insert(0, "Check for a newer quarter")
        risks.insert(0, f"The four-quarter period ends {r['valuation_period_end']}, more than 120 days before this evaluation. Check for a newer filing before relying on the yields.")
    comparison = r.get("sector_check")
    if comparison and comparison["match"] != r["screen_match"]:
        flags.insert(0, "Result depends on peer group")
        risks.insert(0, f"Using the wider sector changes the combined score to {score_text(comparison['combined'])} and reverses the screen result.")
        questions.insert(0, "Compare growth, customer mix and capital intensity with both peer groups before relying on the ranking.")
    if r.get("eps_conflict"):
        flags.append("EPS conflict")
        risks.append("Thesis could not verify the revised earnings per share. Check for stock splits or restatements.")
    if r.get("missing_data"):
        risks.append("Incomplete evidence includes " + ", ".join(r["missing_data"][:2]) + ".")
    if not questions:
        questions.append("Compare the next quarter’s free cash flow with net income to see whether earnings turn into cash.")
    if comparisons:
        questions.append("Check whether differences in growth, investment needs or debt explain the gap with peers.")
    if not r.get("eligible_data"):
        questions.insert(0, "Check the missing inputs and business type before comparing this company with fully rated peers.")
    r["review_flags"] = flags
    r["why_like"] = positives or ["The available figures show no clear strength on these measures."]
    r["risks"] = risks or ["These figures do not measure competition, customer concentration or management execution."]
    r["change_opinion"] = questions
    lead = (comparisons or positives or [r["decision"]["reason"]])[0]
    other = next((item for item in risks if item != lead), None)
    if not other or (lead in risks and positives):
        other = next((item for item in positives if item != lead), "")
    r["thesis"] = " ".join(x for x in [lead, other] if x)
    r["full_report"] = {
        "overview":r.get("business_summary") or f"{r['name']} operates in {r.get('industry', 'an unverified industry')}.",
        "bull_case":r["why_like"], "bear_case":r["risks"], "watching":questions}
