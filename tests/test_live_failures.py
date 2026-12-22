import pytest
import app
import refresh_recommendations as refresh


@pytest.mark.parametrize("data,explanation", [
    ({"requests": [{"http_status": 403}]}, "declined"),
    ({"requests": [{"http_status": 503}]}, "temporarily unavailable"),
    ({"error_type": "TimeoutExpired"}, "timed out"),
    ({"error_type": "CalledProcessError"}, "worker stopped"),
    ({"error_type": "ValueError"}, "usable quote"),
    ({"error_type": "SecretProviderDetail"}, "could not be calculated"),
])
def test_visitor_sees_safe_failure_reason(data, explanation):
    message = app.live_failure_message(data)
    assert explanation in message
    assert "SecretProviderDetail" not in message


def test_rate_limit_pauses_live_lookups_but_saved_reports_work(monkeypatch):
    calls = []
    def throttle(symbol, *args):
        calls.append(symbol)
        return {"rate_limited": True, "report": {"symbol": symbol}}
    monkeypatch.setattr(refresh, "fetch_company", throttle)
    monkeypatch.setattr(app, "PROVIDER_PAUSE_UNTIL", 0)
    for symbol in ("ONE", "TWO"):
        with pytest.raises(app.SearchUnavailable, match="paused"):
            app.build_live_report(symbol)
    assert calls == ["ONE"]
    assert app.get_cached_report("Microsoft")["symbol"] == "MSFT"
