from copy import deepcopy
from datetime import timedelta

import pytest

from financials import reuse_filed_eps
from scoring import QUALITY, OPPORTUNITY, check_rubrics, evaluate, score_text, utcnow
from test_refresh import report


@pytest.mark.parametrize("growth,points", [(-1, 0), (0, 0), (14.9, 8.94), (15, 9),
                                           (15.1, 9.06), (25, 15), (29, 15)])
def test_growth_affects_quality_once(growth, points):
    r = report()
    r["eps_cagr_pct"] = growth
    evaluate(r)
    assert r["business_quality"] == pytest.approx(85 + points)
    assert r["opportunity"] == 100
    assert r["decision"]["combined"] == pytest.approx(185 + points)


def test_duplicate_factor_rejected():
    duplicate = [('Growth', 'eps_cagr_pct', 35, [])] + OPPORTUNITY[1:]
    with pytest.raises(ValueError, match="only one"):
        check_rubrics(QUALITY, duplicate)
    with pytest.raises(ValueError, match="100"):
        check_rubrics(QUALITY[:-1], OPPORTUNITY)


def test_rounding_cannot_qualify_a_company():
    r = report()
    r.update(earnings_yield_pct=4.999, fcf_yield_pct=5, ebitda_yield_pct=10)
    evaluate(r)
    assert r["decision"]["combined"] == pytest.approx(149.9965)
    assert score_text(r["decision"]["combined"]) == "<150"
    assert not r["screen_match"]
    r.update(earnings_yield_pct=5)
    assert evaluate(r)["screen_match"]
    r = report()
    r.update(operating_return_pct=0, eps_cagr_pct=0, revenue_cagr_pct=7.499)
    evaluate(r)
    assert r["business_quality"] == pytest.approx(59.9996)
    assert score_text(r["business_quality"]) == "<60"
    assert not r["screen_match"]
    r["revenue_cagr_pct"] = 7.5
    assert evaluate(r)["screen_match"]


def statements(now):
    current = report()
    current.update(financial_currency="USD", eps_growth_state="missing", eps_cagr_pct=None,
                   annual_periods=[dict(period_end=f"{year}-12-31", revenue=120, net_income=20,
                                        operating_income=30, equity=50, free_cash_flow=15,
                                        cash=12, debt=7, diluted_eps=None, diluted_shares=None)
                                   for year in (2025, 2024, 2023)])
    saved = deepcopy(current)
    saved["retrieved_at"] = (now - timedelta(days=7)).isoformat()
    for row, value in zip(saved["annual_periods"], (1.44, 1.2, 1)):
        row["diluted_eps"] = value
    return current, saved


def test_original_download_date_survives_another_outage():
    now = utcnow()
    current, saved = statements(now)
    assert reuse_filed_eps(current, saved, now)
    assert current["eps_cagr_pct"] == pytest.approx(20, abs=0.05)
    assert current["eps_source_at"] == saved["retrieved_at"]
    fresh, _ = statements(now)
    assert not reuse_filed_eps(fresh, current, now + timedelta(days=84))
    assert reuse_filed_eps(fresh, current, now + timedelta(days=7))
    assert fresh["eps_source_at"] == saved["retrieved_at"]


@pytest.mark.parametrize("field", ["revenue", "net_income", "operating_income", "equity",
                                   "free_cash_flow", "cash", "debt", "period_end",
                                   "diluted_eps", "diluted_shares"])
def test_no_reuse_after_changes_or_partial_downloads(field):
    now = utcnow()
    current, saved = statements(now)
    current["annual_periods"][2][field] = 99
    unchanged = deepcopy(current)
    assert not reuse_filed_eps(current, saved, now)
    assert current == unchanged


@pytest.mark.parametrize("field", ["name", "symbol", "exchange", "financial_currency", "retrieved_at"])
def test_prior_identity_and_source_date_must_match(field):
    now = utcnow()
    current, saved = statements(now)
    saved[field] = "different"
    assert not reuse_filed_eps(current, saved, now)


def test_losses_still_earn_zero():
    now = utcnow()
    current, saved = statements(now)
    saved["annual_periods"][1]["diluted_eps"] = -1
    assert reuse_filed_eps(current, saved, now)
    assert current["eps_growth_state"] == "nonpositive_history"
    assert current["eps_cagr_pct"] is None
    assert evaluate(current)["business_quality"] == 85


def test_methodology_uses_live_rubric():
    import app
    page = app.app.test_client().get("/methodology").get_data(as_text=True)
    for expected in ("14.9%", "8.94 / 15", "9.00 / 15", "9.06 / 15", "15.00 / 15"):
        assert expected in page
