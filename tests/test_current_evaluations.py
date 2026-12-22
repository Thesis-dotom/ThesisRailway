"""Integrity checks for fiscal dates, refreshes and scenario reporting."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import app
import recommendations as rec
from eps_data import fill_eps, parse_eps_series, verify_eps
from financials import reuse_filed_eps
from market_inputs import quote_time
from refresh_recommendations import prepare_snapshot, publish
from research import scenario, scenario_matrix
from scoring import evaluate, peer_reference, score_component, utcnow
from test_refresh import report, save
from valuation import trailing_window, rebuild_inputs


def dated(symbol="ABC"):
    r = report(symbol)
    now = utcnow()
    r.update(financial_currency="USD", market_cap=1000, price=25)
    def row(days, scale=1):
        return dict(period_end=(now-timedelta(days=days)).date().isoformat(),
                    revenue=100*scale, net_income=10*scale, operating_income=17*scale,
                    free_cash_flow=12*scale, ebitda=21*scale, debt=90, cash=40, equity=200,
                    diluted_eps=1.0*scale, diluted_shares=10)
    r["annual_periods"] = [row(140+365*i,3) for i in range(3)]
    r["quarterly_periods"] = [row(49+91*i) for i in range(5)]
    rebuild_inputs(r, now)
    return evaluate(r, now)


def test_four_quarters_use_latest_balance_only():
    r = dated()
    assert r["valuation_basis"]=="TTM"
    assert r["earnings_yield_pct"]==4
    assert r["fcf_yield_pct"]==4.8
    assert r["ebitda_yield_pct"]==8
    assert r["simplified_enterprise_value"]==1050
    assert r["net_debt_to_ebitda"]==pytest.approx(50/63)
    assert r["quarter_comparison"][0]["change"]==0
    assert "TTM" in r["opportunity_breakdown"][0][0]


@pytest.mark.parametrize("key",["free_cash_flow","net_income","ebitda","revenue","cash","debt"])
def test_missing_quarter_field_falls_back_as_one_window(key):
    r=dated()
    r["quarterly_periods"][0][key]=None
    rebuild_inputs(r,utcnow())
    assert r["valuation_basis"]=="FY"
    assert r["earnings_yield_pct"]==3
    assert r["fcf_yield_pct"]==pytest.approx(3.6)
    assert r["ebitda_yield_pct"]==6


def test_seasonality_and_date_checks():
    r=dated()
    q=r["quarterly_periods"]
    assert not trailing_window(q[:3],None,utcnow())
    assert not trailing_window(q,q[0]["period_end"],utcnow())
    assert not trailing_window(q,None,utcnow()+timedelta(days=150))
    assert not trailing_window(q[:2]+q[3:],None,utcnow())
    q[0]["period_end"]=(utcnow()+timedelta(days=1)).date().isoformat()
    assert not trailing_window(q,None,utcnow())
    with pytest.raises(ValueError,match="fiscal"):
        rebuild_inputs(r,utcnow())


def test_losses_and_currency_are_not_masked_by_annual_fallback():
    r=dated()
    r["quarterly_periods"][0]["net_income"]=-100
    rebuild_inputs(r,utcnow())
    evaluate(r)
    assert r["valuation_basis"]=="TTM" and r["earnings_yield_pct"]<0
    assert r["opportunity_breakdown"][0][1]==0
    assert "No profit" in r["review_flags"]
    r["currency"]="CAD"
    rebuild_inputs(r,utcnow())
    assert evaluate(r)["opportunity"] is None
    assert r["business_quality"] is not None


def test_scenarios_rescore_without_writing_to_report():
    r=dated()
    saved=deepcopy(r)
    base=scenario(r)
    assert base["combined"]==r["decision"]["combined"]
    assert scenario(r,-30)["opportunity"]>base["opportunity"]>scenario(r,0,20)["opportunity"]
    assert scenario_matrix(r)[0][0]["match"]==r["screen_match"]
    assert r==saved
    r["valuation"]["cash"]=800
    assert scenario(r,-80) is None
    r["historical"]=True
    assert scenario_matrix(r) is None


def test_skewed_peer_group_has_room_above_double_median():
    r=report("SELF")
    values=[1,2,3,3,3,3,9,9,12,12]
    peers={str(i):dict(report(str(i)),earnings_yield_pct=x) for i,x in enumerate(values)}
    peers["STALE"]=dict(report("STALE"), market_data_as_of=(utcnow()-timedelta(days=6)).isoformat())
    peers["BAD"]=dict(report("BAD"),currency_compatible=False)
    ref=peer_reference(r,peers)["earnings_yield_pct"]
    assert ref["count"]==10 and ref["median"]==3 and ref["full_credit"]==12
    points=lambda v:score_component("TTM earnings yield",v,35,[],ref)
    assert points(3)==17.5 and points(12)==35 and points(-1)==0
    assert points(6)<points(8)<points(12)


def test_price_date_is_the_observation_not_the_download():
    now=utcnow()
    stamp=int((now-timedelta(hours=1)).timestamp())
    history=pd.DataFrame({"Close":[21, None]},index=pd.to_datetime(["2025-01-02","2025-01-03"]))
    info={"regularMarketTime":stamp,"regularMarketPrice":30}
    assert quote_time(info,history,now)==datetime.fromtimestamp(stamp,timezone.utc).isoformat()
    assert quote_time(dict(info,regularMarketTime=stamp+7200),history,now) is None
    assert quote_time({"regularMarketPrice":30},history,now) is None
    assert quote_time({},history,now).startswith("2025-01-02")


def missing_eps():
    r=dated()
    s={"symbol":r["symbol"],"rows":{},"as_of":utcnow().isoformat()}
    for row in r["annual_periods"]:
        row.update(diluted_eps=None,diluted_shares=None)
        s["rows"][row["period_end"]]={"eps":3.0,"shares":10,"currency":"USD","common":30,"revenue":300}
    rebuild_inputs(r,utcnow())
    return r,s


def test_whole_eps_series_is_verified():
    r,s=missing_eps()
    assert fill_eps(r,s,utcnow())
    assert r["eps_cagr_pct"]==0 and r["eps_retrieved_at"]==s["as_of"]
    assert r["annual_periods"][0]["diluted_shares"]==10
    assert not fill_eps(r,s,utcnow())


@pytest.mark.parametrize("key,bad",[("eps",30),("currency","EUR"),("revenue",301),("shares",0),("common",29)])
def test_inconsistent_eps_series_is_rejected_as_a_unit(key,bad):
    r,s=missing_eps()
    old=deepcopy(r)
    s["rows"][r["annual_periods"][2]["period_end"]][key]=bad
    assert not fill_eps(r,s,utcnow()) and r==old


def test_conflicting_data_does_not_silently_revert_to_archive():
    r,s=missing_eps()
    old=dated()
    s["rows"][r["annual_periods"][1]["period_end"]]["eps"]=2
    verify_eps(r,s,utcnow(),old)
    assert r["eps_conflict"]
    assert not reuse_filed_eps(r,old,utcnow())
    assert evaluate(r)["business_quality"] is None


def test_wrong_symbol_or_period_ignored_in_provider_response():
    cell={"asOfDate":"2026-01-01","currencyCode":"USD","periodType":"12M","restatedValue":{"raw":1.2}}
    b={"meta":{"symbol":["AAA"]},"EQ4P8_12M":[cell,dict(cell,periodType="3M",asOfDate="2026-04-01")]}
    response={"timeseries":{"result":[b]}}
    assert parse_eps_series(response,"AAA")=={"2026-01-01":{"currency":"USD","eps":1.2}}
    assert parse_eps_series(response,"BBB")=={}


def test_refresh_keeps_ranking_fixed_and_handles_outage(tmp_path,monkeypatch):
    monkeypatch.setattr(rec,"DATA_DIR",tmp_path)
    r=dated()
    saved=publish({"ABC":r},["ABC"])
    save(tmp_path,saved)
    calls=[]
    def collect(symbol):
        calls.append(symbol)
        return dict(r,price=21,market_data_as_of=utcnow().isoformat())
    monkeypatch.setattr(app,"build_live_report",collect)
    monkeypatch.setattr(app,"REPORT_CACHE",{})
    client=app.app.test_client()
    for _ in range(2):
        res=client.get("/search?q=ABC&refresh=1")
        assert res.status_code==200 and b"$21.00" in res.data and b"On-demand" in res.data
    assert calls==["ABC"]
    pinned=client.get("/search?q=ABC&refresh=1&snapshot="+saved["id"])
    assert b"$25.00" in pinned.data and b"On-demand" not in pinned.data
    assert b"$25.00" in client.get("/search?q=ABC").data
    def fail(symbol):
        raise app.SearchUnavailable("No quote.")
    app.REPORT_CACHE.clear()
    monkeypatch.setattr(app,"build_live_report",fail)
    res=client.get("/search?q=ABC&refresh=1")
    assert b"Showing the last saved report" in res.data and b"$25.00" in res.data
    assert rec.load_snapshot()["reports"]["ABC"]["price"]==25


def test_recompute_inputs_before_scoring_and_guard_coverage():
    reports={str(i):dated(str(i)) for i in range(11)}
    reports["1"]["earnings_yield_pct"]=400
    snapshot=prepare_snapshot(reports,list(reports))
    assert snapshot["ttm_count"]==11
    assert snapshot["reports"]["1"]["earnings_yield_pct"]==4
    assert snapshot["rankings"][0]["combined"]==snapshot["reports"]["0"]["decision"]["combined"]
    for r in reports.values():
        r["quarterly_periods"]=[]
        for row in r["annual_periods"]:
            row["period_end"]=(datetime.fromisoformat(row["period_end"])-timedelta(days=50)).date().isoformat()
    with pytest.raises(ValueError,match="drop in recent financial"):
        prepare_snapshot(reports,list(reports),snapshot)


def test_exact_price_uses_the_same_model_without_changing_published_data(tmp_path,monkeypatch):
    import json
    from bs4 import BeautifulSoup
    from research import CUSTOM_CASE
    from scoring import score_text
    monkeypatch.setattr(rec, "DATA_DIR", tmp_path)
    r=dated()
    snap=publish({"ABC":r},["ABC"])
    save(tmp_path,snap)
    client=app.app.test_client()
    for price in [25, 12.50, 18.37]:
        page=client.get("/search",query_string={"q":"ABC","snapshot":snap["id"],"test_price":price,"stress":"0"})
        doc=BeautifulSoup(page.data, "html.parser")
        matrix=json.loads(doc.select_one("#scenario-data").string)
        assert doc.select_one("#price-shift option[selected]")["value"]==str(CUSTOM_CASE)
        assert doc.select_one("#earnings-shift option[selected]")["value"]=="0"
        expected=score_text(scenario(r,stress=0,price=price)["combined"])
        assert doc.select_one("#case-total").text==expected+"/200"
        if price==25:
            assert matrix["0"]==matrix[str(CUSTOM_CASE)]
        if price==12.50:
            assert matrix["-50"]==matrix[str(CUSTOM_CASE)]
    for value in ["-20","not-a-price","inf","NaN","1e10"]:
        page=client.get("/search",query_string={"q":"ABC","test_price":value})
        assert page.status_code==200 and b"Enter a price from" in page.data
    assert rec.load_snapshot()["reports"]["ABC"]["price"]==25


def test_sector_comparison_matches_a_separate_calculation():
    reports={str(i): dated(str(i)) for i in range(20)}
    now=utcnow()
    for i, r in enumerate(reports.values()):
        r.update(industry="Specialty" if i < 9 else "Other", sector="Manufacturing")
        for k in ["operating_margin_3y_pct","fcf_margin_3y_pct","earnings_yield_pct","fcf_yield_pct","ebitda_yield_pct"]:
            r[k]=8 if i==0 else 2 if i < 9 else 16
    original=evaluate(reports["0"],now,peers=reports)
    wider=evaluate(dict(original,industry=""),now,peers=reports)
    assert original["peer_reference"]["fcf_yield_pct"]["count"]==8
    assert original["sector_check"]["minimum_peers"]==19
    assert original["sector_check"]["combined"]==wider["decision"]["combined"]
    assert original["sector_check"]["quality"]==wider["business_quality"]
    assert original["sector_check"]["match"]==wider["screen_match"]
    assert original["screen_match"] and not wider["screen_match"]
    assert "Result depends on peer group" in original["review_flags"]
    assert wider["sector_check"] is None


def test_slow_quarter_warning_does_not_change_score():
    r=dated()
    score=r["decision"]["combined"]
    r["valuation_period_end"]=(utcnow()-timedelta(days=125)).date().isoformat()
    evaluate(r)
    assert r["decision"]["combined"]==score
    assert "Check for a newer quarter" in r["review_flags"]
