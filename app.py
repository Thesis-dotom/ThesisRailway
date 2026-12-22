from __future__ import annotations

from typing import Any, Optional
from urllib.parse import quote_plus
import math
import os
import time
import secrets
import hmac
import hashlib
import re
import tempfile
import threading
from pathlib import Path
import pandas as pd
import yfinance as yf
from flask import Flask, render_template, request, jsonify
from scoring import evaluate, utcnow, QUALITY, OPPORTUNITY, MODEL_VERSION, score_text, score_component
from recommendations import load_snapshot, saved_report, page_data, is_stale
from company_lookup import company_catalog, matching_companies, resolve_company
from financials import extract_annual, reuse_filed_eps
from market_inputs import quote_time, quarterly_rows
from eps_data import verify_eps, needs_eps, request_eps
from research import scenario_matrix, PRICE_CHANGES, STRESSES, CUSTOM_CASE
from scoring import current_quote, age_days
from valuation import rebuild_inputs
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash
from submissions import bp as submissions_bp


app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False
production = os.getenv("THESIS_ENV") == "production" or bool(os.getenv("RAILWAY_ENVIRONMENT_NAME"))
secret_key = os.getenv("SECRET_KEY", "")
admin_password = os.getenv("ADMIN_PASSWORD", "")
app.config.update(PRODUCTION=production,
    SECRET_KEY=secret_key if len(secret_key) >= 32 else (None if production else secrets.token_hex(32)),
    DATABASE_URL=os.getenv("DATABASE_URL", ""),
    SUGGESTIONS_DB_PATH=os.getenv("SUGGESTIONS_DB_PATH", os.path.join(app.instance_path, "suggestions.sqlite3")),
    ADMIN_PASSWORD_HASH=generate_password_hash(admin_password) if len(admin_password) >= 16 else "",
    ADMIN_AUTH_VERSION=hmac.new(secret_key.encode(), admin_password.encode(), hashlib.sha256).hexdigest(),
    SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=production,
    MAX_CONTENT_LENGTH=16384)
if production:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.register_blueprint(submissions_bp)

app.add_template_filter(score_text, "score_text")
app.jinja_env.globals["current_model"] = MODEL_VERSION

APP_VERSION = "1.5.2"
LAST_REVIEWED = "December 22, 2026"
REPORT_CACHE_TTL_SECONDS = 300
REPORT_CACHE: dict[str, tuple[float, dict]] = {}
SUGGESTION_CACHE: dict[str, tuple[float, list[dict]]] = {}


LIVE_REPORT_TIMEOUT_SECONDS = 30
LIVE_REPORT_SLOTS = threading.BoundedSemaphore(1)
PROVIDER_PAUSE_UNTIL = 0.0
RATE_MESSAGE = "The data provider has paused new requests. Try again in five minutes."
MAX_QUERY_LENGTH = 100


class SearchUnavailable(Exception):
    """The provider could not complete the request within the search budget."""


def clean_number(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except Exception:
        return None


def pct(value: Optional[float]) -> Optional[float]:
    return None if value is None else value * 100


def growth_rate(latest: Optional[float], previous: Optional[float]) -> Optional[float]:
    if latest is None or previous in (None, 0):
        return None
    return (latest - previous) / abs(previous)


def known_companies(version=None):
    snapshot = load_snapshot(version)
    return company_catalog((snapshot or {}).get("reports", {}).values())


def resolve_known_company(query: str, version=None) -> str | None:
    return resolve_company(query, known_companies(version), allow_prefix=True)


def get_info(ticker: yf.Ticker) -> dict:
    try:
        info = ticker.get_info()
        return info if isinstance(info, dict) else {}
    except Exception:
        try:
            return ticker.info if isinstance(ticker.info, dict) else {}
        except Exception:
            return {}


def get_df_row(df: pd.DataFrame, possible_names: list[str]) -> list[float]:
    if df is None or df.empty:
        return []

    normalized = {str(idx).strip().lower(): idx for idx in df.index}

    for name in possible_names:
        key = name.strip().lower()
        if key in normalized:
            series = df.loc[normalized[key]]
            return [clean_number(x) for x in series.tolist()]

    for row_name in df.index:
        row_lower = str(row_name).strip().lower()
        for name in possible_names:
            if name.strip().lower() in row_lower:
                series = df.loc[row_name]
                return [clean_number(x) for x in series.tolist()]

    return []


def get_cached_suggestions(query: str) -> list[dict]:
    key = query.strip().lower()
    now = time.time()
    cached = SUGGESTION_CACHE.get(key)
    if cached and now - cached[0] < REPORT_CACHE_TTL_SECONDS:
        return cached[1]

    suggestions = lookup_company_suggestions(query)
    if len(SUGGESTION_CACHE) >= 256:
        SUGGESTION_CACHE.pop(next(iter(SUGGESTION_CACHE)))
    SUGGESTION_CACHE[key] = (now, suggestions)
    return suggestions


def provider_search(query):
    # yfinance uses Yahoo's cookie/consent handling and supported HTTP session.
    # Plain requests.get against this endpoint was returning HTTP 429.
    result = yf.Search(query, max_results=8, news_count=0, lists_count=0,
                       include_cb=False, recommended=0, timeout=4)
    return [item for item in result.quotes
            if item.get("symbol") and item.get("quoteType") in {"EQUITY", "ETF"}]


def lookup_company_suggestions(query: str) -> list[dict]:
    q = query.strip()
    if not q or len(q) > MAX_QUERY_LENGTH:
        return []
    local = matching_companies(q, known_companies())
    if local:
        return local
    if len(q) < 2:
        return []
    try:
        quotes = provider_search(q)
    except Exception:
        return []
    results, seen = [], set()
    for item in quotes:
        symbol = item["symbol"].upper()
        if symbol not in seen:
            results.append({"name": item.get("longname") or item.get("shortname") or symbol,
                            "symbol": symbol})
            seen.add(symbol)
    return results[:8]


def lookup_symbol(query: str) -> tuple[str, Optional[str]]:
    q = query.strip()
    if not q or len(q) > MAX_QUERY_LENGTH:
        raise ValueError("Enter a company name or ticker using 100 characters or fewer.")
    known_symbol = resolve_known_company(q)
    if known_symbol:
        return known_symbol, None
    ticker = q.lstrip("$").upper()
    is_ticker = bool(re.fullmatch(r"[A-Z][A-Z0-9]{0,5}(?:[.-][A-Z0-9]{1,3})?", ticker))
    if is_ticker and q.lstrip("$") == ticker:
        return ticker, None
    try:
        quotes = provider_search(q)
    except Exception as exc:
        # Lowercase tickers can still be fetched directly when name lookup fails.
        if is_ticker and q == q.lower():
            return ticker, None
        raise SearchUnavailable("Company lookup is temporarily unavailable. Try the stock ticker, or open a saved report from Top Opportunities.") from exc
    if quotes:
        item = quotes[0]
        return item["symbol"].upper(), item.get("longname") or item.get("shortname")
    if is_ticker and q == q.lower():
        return ticker, None
    raise ValueError("No matching company was found. Check the spelling or enter its stock ticker.")


def build_source_links(symbol: str, name: str, website: str | None = None) -> list[dict]:
    encoded_name = quote_plus(name)
    links = [
        {
            "label": "Yahoo Finance company page",
            "url": f"https://finance.yahoo.com/quote/{symbol}",
            "type": "Market data",
            "covers": "Market prices, annual and quarterly statements, company details and analyst estimates.",
        },
        {
            "label": "SEC EDGAR company filings",
            "url": f"https://www.sec.gov/edgar/browse/?CIK={symbol}&owner=exclude&action=getcompany",
            "type": "Primary source",
            "covers": "10-K annual reports, 10-Q quarterly reports, 8-K current reports, and other official company filings.",
        },
        {
            "label": "SEC company search",
            "url": f"https://www.sec.gov/edgar/search/#/q={encoded_name}",
            "type": "Primary source",
            "covers": "Alternative SEC search by company name if ticker lookup does not resolve correctly.",
        },
        {
            "label": "Thesis methodology",
            "url": "/methodology",
            "type": "Calculation reference",
            "covers": "How Thesis converts financial and market inputs into Business Quality, Opportunity, and research screen results.",
        },
    ]
    if website:
        links.insert(1, {
            "label": "Official company website",
            "url": website,
            "type": "Company source",
            "covers": "Corporate information, products, investor materials, earnings releases, and management commentary when available.",
        })
    return links


def get_cached_report(query: str) -> dict:
    snapshot_report = saved_report(query)
    if snapshot_report:
        return snapshot_report
    key, _ = lookup_symbol(query)
    # A remote name lookup may resolve to a company we already have saved.
    snapshot_report = saved_report(key)
    if snapshot_report:
        return snapshot_report
    return live_or_cached(key)


def live_or_cached(key):
    now = time.time()
    cached = REPORT_CACHE.get(key)
    if cached and now - cached[0] < REPORT_CACHE_TTL_SECONDS:
        return cached[1]

    report = build_live_report(key)
    report["on_demand"] = True
    if len(REPORT_CACHE) >= 128:
        REPORT_CACHE.pop(next(iter(REPORT_CACHE)))
    REPORT_CACHE[key] = (time.time(), report)
    return report


def refresh_report(query):
    """Compare a current provider request with the saved report without rewriting it."""
    symbol, _ = lookup_symbol(query)
    saved = saved_report(symbol)
    try:
        fresh = live_or_cached(symbol)
        now = utcnow()
        if not current_quote(fresh, now):
            raise SearchUnavailable("The provider returned no recent, dated quote.")
        if saved and age_days(fresh["market_data_as_of"], now) > age_days(saved.get("market_data_as_of"), now):
            raise SearchUnavailable("The provider returned an older price.")
        if saved and saved.get("opportunity_complete") and not fresh.get("valuation"):
            raise SearchUnavailable("The provider returned incomplete financial statements.")
    except (SearchUnavailable, ValueError) as exc:
        if not saved:
            raise
        saved["refresh_notice"] = str(exc) + " Showing the last saved report."
        return saved
    if saved:
        return dict(fresh, saved_id=saved["snapshot_id"], saved_total=saved["decision"].get("combined"),
                    saved_date=saved.get("market_data_as_of"), saved_model=saved.get("model_version"))
    return fresh


def live_failure_message(result):
    """Only disclose actionable failure categories, never raw provider errors."""
    events = result.get("requests") or []
    codes = {e.get("http_status") for e in events}
    errors = {e.get("error_type") for e in events} | {result.get("error_type")}
    if result.get("rate_limited") or 429 in codes:
        return RATE_MESSAGE
    if errors & {"TimeoutExpired", "Timeout", "ConnectTimeout", "ReadTimeout"}:
        return "The market data request timed out. Try again shortly."
    if "CalledProcessError" in errors:
        return "The report worker stopped before it could finish. Try again shortly."
    if codes & {401, 403}:
        return "The market data provider declined this request. Try again later."
    if 404 in codes:
        return "The provider could not find a quote for this listing. Check the ticker."
    if any(c and c >= 500 for c in codes):
        return "The market data service is temporarily unavailable."
    if errors & {"ConnectionError", "SSLError", "DNSError", "HTTPError", "RequestsError", "CurlError"}:
        return "Thesis could not connect to the market data provider. Try again later."
    if "ValueError" in errors:
        return "The provider did not return a usable quote for this ticker."
    return "The report could not be calculated with the available market data."


def build_live_report(symbol: str) -> dict:
    # Isolate provider calls so slow calls can be stopped instead of occupying
    # the web worker indefinitely. One child per worker also bounds memory use.
    global PROVIDER_PAUSE_UNTIL
    from refresh_recommendations import fetch_company
    if time.monotonic() < PROVIDER_PAUSE_UNTIL:
        raise SearchUnavailable(RATE_MESSAGE + " Saved reports in Top Opportunities are still available.")
    if not LIVE_REPORT_SLOTS.acquire(blocking=False):
        raise SearchUnavailable("Another live report is loading. Please try again shortly, or open a saved report from Top Opportunities.")
    try:
        with tempfile.TemporaryDirectory(prefix="thesis-search-") as directory:
            result = fetch_company(symbol, LIVE_REPORT_TIMEOUT_SECONDS,
                                   Path(directory) / "report.json", 0)
        reason = live_failure_message(result)
        if reason == RATE_MESSAGE:
            PROVIDER_PAUSE_UNTIL = time.monotonic() + 300
        if result.get("report") and reason != RATE_MESSAGE:
            return result["report"]
        app.logger.warning("Live report unavailable: symbol=%s error=%s requests=%s",
                           symbol, result.get("error_type"), result.get("requests", []))
        raise SearchUnavailable(reason + " Saved reports in Top Opportunities are still available.")
    finally:
        LIVE_REPORT_SLOTS.release()


def build_report(query: str) -> dict:
    symbol, lookup_name = lookup_symbol(query)
    ticker = yf.Ticker(symbol)
    info = get_info(ticker)

    try:
        history = ticker.history(period="1y", auto_adjust=True)
    except Exception:
        history = pd.DataFrame()

    if (history is None or history.empty) and not info:
        raise ValueError(f"No usable market data found for '{query}'.")

    try:
        financials = ticker.financials
    except Exception:
        financials = pd.DataFrame()

    try:
        cashflow = ticker.cashflow
    except Exception:
        cashflow = pd.DataFrame()

    try:
        balance = ticker.balance_sheet
    except Exception:
        balance = pd.DataFrame()

    name = info.get("longName") or info.get("shortName") or lookup_name or symbol
    sector = info.get("sector") or "Unknown sector"
    industry = info.get("industry") or "Unknown industry"
    website = info.get("website")
    exchange = info.get("exchange") or info.get("fullExchangeName") or "Unknown exchange"

    price = clean_number(info.get("regularMarketPrice"))
    if price is None and history is not None and not history.empty:
        closes = history["Close"].dropna()
        if not closes.empty:
            price = clean_number(closes.iloc[-1])

    previous_close = clean_number(info.get("previousClose"))
    day_change_pct = pct(growth_rate(price, previous_close)) if price is not None and previous_close else None

    market_cap = clean_number(info.get("marketCap"))
    trailing_pe = clean_number(info.get("trailingPE"))
    forward_pe = clean_number(info.get("forwardPE"))
    peg = clean_number(info.get("pegRatio"))
    beta = clean_number(info.get("beta"))
    target_mean = clean_number(info.get("targetMeanPrice"))

    profit_margin = clean_number(info.get("profitMargins"))
    roe = clean_number(info.get("returnOnEquity"))
    debt_to_equity = clean_number(info.get("debtToEquity"))
    revenue_growth = clean_number(info.get("revenueGrowth"))
    earnings_growth = clean_number(info.get("earningsGrowth"))

    revenue_values = get_df_row(financials, ["Total Revenue", "Operating Revenue"])
    net_income_values = get_df_row(financials, ["Net Income", "Net Income Common Stockholders"])
    fcf_values = get_df_row(cashflow, ["Free Cash Flow"])
    operating_cf_values = get_df_row(cashflow, ["Operating Cash Flow", "Total Cash From Operating Activities"])
    capex_values = get_df_row(cashflow, ["Capital Expenditure", "Capital Expenditures"])

    if revenue_growth is None and len(revenue_values) >= 2:
        revenue_growth = growth_rate(revenue_values[0], revenue_values[1])

    if earnings_growth is None and len(net_income_values) >= 2:
        earnings_growth = growth_rate(net_income_values[0], net_income_values[1])

    latest_fcf = fcf_values[0] if fcf_values else None
    previous_fcf = fcf_values[1] if len(fcf_values) >= 2 else None

    if latest_fcf is None and operating_cf_values:
        latest_ocf = operating_cf_values[0]
        latest_capex = capex_values[0] if capex_values else None
        if latest_ocf is not None and latest_capex is not None:
            latest_fcf = latest_ocf - abs(latest_capex)

    fcf_growth = growth_rate(latest_fcf, previous_fcf)

    target_upside = growth_rate(target_mean, price) if target_mean is not None and price else None
    def period_end(frame):
        try:
            return pd.Timestamp(frame.columns[0]).isoformat() if not frame.empty else None
        except (ValueError, TypeError):
            return None
    market_date = quote_time(info, history, utcnow())
    momentum = None
    if history is not None and not history.empty:
        closes = history["Close"].dropna()
        if len(closes) >= 127:
            momentum = pct(growth_rate(float(closes.iloc[-1]), float(closes.iloc[-127])))
    quarters = quarterly_rows(ticker)
    report = {
        "quarterly_periods": quarters,
        "symbol": symbol,
        "name": name,
        "sector": sector,
        "industry": industry,
        "exchange": exchange,
        "website": website,
        "sources": build_source_links(symbol, name, website),
        "price": price,
        "day_change_pct": day_change_pct,
        "market_cap": market_cap,
        "trailing_pe": trailing_pe,
        "forward_pe": forward_pe,
        "peg": peg,
        "beta": beta,
        "target_mean": target_mean,
        "target_upside_pct": pct(target_upside) if target_upside is not None else None,
        "revenue_growth_pct": pct(revenue_growth) if revenue_growth is not None else None,
        "earnings_growth_pct": pct(earnings_growth) if earnings_growth is not None else None,
        "profit_margin_pct": pct(profit_margin) if profit_margin is not None else None,
        "roe_pct": pct(roe) if roe is not None else None,
        "free_cash_flow": latest_fcf,
        "debt_to_equity": debt_to_equity,
        "momentum_pct": momentum,
        "currency": info.get("currency") or "reported currency",
        "business_summary": info.get("longBusinessSummary"),
        "market_data_as_of": market_date,
        "financial_period_end": period_end(financials),
        "cashflow_period_end": period_end(cashflow),
        "retrieved_at": utcnow().isoformat(),
        "editorial_reviewed_at": None,
        "change_opinion": ["Changes in the displayed financial inputs or price can change this screen.",
                           "A company-specific investment thesis must be checked against filings."],
        "app_version": APP_VERSION,
        "last_reviewed": LAST_REVIEWED,
        "data_warning": "Quantitative research estimates from Yahoo Finance via yfinance; not a validated return prediction. Verify figures against company filings before making an investment decision.",
    }

    report.update(extract_annual(financials, cashflow, balance, market_cap,
                                 info.get("currency"), info.get("financialCurrency")))
    snapshot = load_snapshot()
    prior = snapshot["reports"].get(symbol) if snapshot else None
    if needs_eps(report):
        verify_eps(report, request_eps(ticker, symbol), utcnow(), prior)
    report["retrieved_at"] = utcnow().isoformat()
    rebuild_inputs(report, utcnow())
    reuse_filed_eps(report, prior, utcnow())
    peers = snapshot["reports"] if snapshot and snapshot.get("model_version") == MODEL_VERSION and not is_stale(snapshot) else None
    if peers:
        report["peer_snapshot_at"] = snapshot["generated_at"]
        report["peer_snapshot_id"] = snapshot["id"]
    return evaluate(report, peers=peers)


@app.template_filter("fmt_money")
def fmt_money(value, currency="USD"):
    value = clean_number(value)
    if value is None:
        return "N/A"
    prefix = "$" if currency == "USD" else f"{currency} "
    abs_v = abs(value)
    if abs_v >= 1_000_000_000_000:
        return f"{prefix}{value/1_000_000_000_000:.2f}T"
    if abs_v >= 1_000_000_000:
        return f"{prefix}{value/1_000_000_000:.2f}B"
    if abs_v >= 1_000_000:
        return f"{prefix}{value/1_000_000:.2f}M"
    return f"{prefix}{value:,.2f}"


@app.template_filter("fmt_num")
def fmt_num(value):
    value = clean_number(value)
    return "N/A" if value is None else f"{value:,.2f}"


@app.template_filter("fmt_pct")
def fmt_pct(value):
    value = clean_number(value)
    return "N/A" if value is None else f"{value:+.2f}%"


@app.template_filter("date_label")
def date_label(value):
    from datetime import datetime, timezone
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.astimezone(timezone.utc).strftime('%d %b %Y, %H:%M UTC')
    except (ValueError, TypeError, AttributeError):
        return 'Unavailable'


@app.route("/top-opportunities")
def top_opportunities():
    version = request.args.get("snapshot")
    try:
        snapshot = load_snapshot(version)
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        return "Invalid page or snapshot.", 400
    if version and not snapshot:
        return "This snapshot is unavailable. Open /top-opportunities to restart.", 410
    sector = request.args.get("sector", "")
    size = request.args.get("size", "")
    if size not in ("", "small", "mid", "large"):
        return "Invalid size filter.", 400
    try:
        data = page_data(snapshot, page, sector, size, request.args.get("view", "all"), request.args.get("sort", "combined"))
    except ValueError:
        return "Invalid research filter.", 400
    return render_template("top_opportunities.html", **data)


@app.route("/discover")
def discover():
    try:
        snapshot = load_snapshot(request.args.get("snapshot"))
        page = max(1, int(request.args.get("page", "1")))
        minimum = int(request.args.get("minimum_quality", "0"))
        if minimum not in (0, 60, 70, 80):
            raise ValueError("Invalid quality preference")
        data = page_data(snapshot, page, request.args.get("sector", ""), request.args.get("size", ""),
                         "all", request.args.get("sort", "combined"), minimum)
    except ValueError:
        return "Invalid research preference.", 400
    if request.args.get("snapshot") and not snapshot:
        return "This snapshot is unavailable. Open /discover to restart.", 410
    return render_template("discover.html", **data, searched=bool(request.args))


@app.route("/api/suggest")
def suggest():
    query = request.args.get("q", "")
    if not query.strip() or len(query.strip()) > MAX_QUERY_LENGTH:
        return jsonify([])
    return jsonify(get_cached_suggestions(query))


@app.route("/health")
def health():
    return jsonify({"status": "ok", "version": APP_VERSION, "model_version": MODEL_VERSION})


@app.route("/data-status")
def data_status():
    snapshot = load_snapshot()
    if not snapshot:
        return jsonify({"status": "missing", "version": APP_VERSION}), 503
    stale = is_stale(snapshot)
    return jsonify({"status": "stale" if stale else "ready", "version": APP_VERSION,
                    "snapshot_id": snapshot["id"], "generated_at": snapshot["generated_at"],
                    "archived_eps_count": snapshot.get("archived_eps_count", 0),
                    "matched_eps_count": snapshot.get("matched_eps_count", 0),
                    "ttm_count": snapshot.get("ttm_count", 0),
                    "oldest_quote": snapshot.get("oldest_quote"),
                    "newest_quote": snapshot.get("newest_quote"),
                    "universe_count": snapshot["universe_count"],
                    "fetched_count": snapshot["fetched_count"],
                    "complete_count": snapshot["complete_count"],
                    "model_version": snapshot["model_version"],
                    "rated_count": len(snapshot.get("rankings", [])),
                    "quality_count": snapshot.get("quality_count", 0),
                    "opportunity_count": snapshot.get("opportunity_count", 0),
                    "recommendation_count": len(snapshot["recommendations"])}), 503 if stale else 200



@app.route("/sources/<symbol>")
def company_sources(symbol):
    try:
        version = request.args.get("snapshot")
        if version:
            report = saved_report(symbol.upper(), version)
        elif request.args.get("refresh") == "1":
            report = refresh_report(symbol.upper())
        else:
            report = get_cached_report(symbol.upper())
        if not report:
            return "Report snapshot unavailable. Open /top-opportunities to restart.", 410
        return render_template("sources.html", report=report)
    except Exception as exc:
        return render_template("sources.html", report=None, error=f"Sources could not be loaded: {exc}", symbol=symbol.upper()), 404

@app.route("/methodology")
def methodology():
    name, _, weight, bounds = next(row for row in QUALITY if row[1] == 'eps_cagr_pct')
    examples = [(x, score_component(name, x, weight, bounds)) for x in (14.9, 15, 15.1, 25, 29)]
    return render_template("methodology.html", last_reviewed=LAST_REVIEWED, quality=QUALITY,
                           opportunity=OPPORTUNITY, growth_examples=examples)


@app.route("/disclosures")
def disclosures():
    return render_template("disclosures.html", last_reviewed=LAST_REVIEWED)


@app.route("/")
def home():
    return render_template("index.html", report=None, error=None, query="")


@app.route("/search")
def search():
    query = request.args.get("q", "").strip()
    if not query:
        return render_template("index.html", report=None, error="Enter a company name or ticker.", query=query)
    if len(query) > MAX_QUERY_LENGTH:
        return render_template("index.html", report=None, error="Use 100 characters or fewer for your search.", query=query[:MAX_QUERY_LENGTH]), 400

    try:
        version = request.args.get("snapshot")
        if version:
            report = saved_report(resolve_known_company(query, version) or query, version)
            if not report:
                return "Report snapshot unavailable. Open /top-opportunities to restart.", 410
        elif request.args.get("refresh") == "1":
            report = refresh_report(query)
        else:
            report = get_cached_report(query)
        test_price = clean_number(request.args.get("test_price"))
        stress = request.args.get("stress", default=20, type=int)
        invalid_price = "test_price" in request.args and not (test_price and .01 <= test_price <= 10_000_000)
        if invalid_price:
            test_price = None
        return render_template("index.html", report=report, error=None, query=query,
                               scenarios=scenario_matrix(report, price=test_price), price_steps=PRICE_CHANGES,
                               stresses=STRESSES, test_price=test_price, custom_case=CUSTOM_CASE,
                               invalid_price=invalid_price, selected_stress=stress if stress in STRESSES else 20)
    except SearchUnavailable as exc:
        return render_template("index.html", report=None, error=str(exc), query=query), 503
    except ValueError as exc:
        return render_template("index.html", report=None, error=str(exc), query=query), 400
    except Exception:
        app.logger.exception("Company search failed")
        return render_template("index.html", report=None, error="This report could not be loaded. Try another company or open a saved report from Top Opportunities.", query=query), 503


@app.route("/how-to-invest")
def how_to_invest():
    return render_template("how_to_invest.html")


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=os.getenv("FLASK_DEBUG") == "1",
    )
