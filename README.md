# Thesis 1.5.2

A Flask company-research website with independent Quality and Opportunity scores, transparent annual evidence, a weekday saved research universe, a preference-based company finder, and private company suggestions.

Run the Flask app to view current data. The existing static preview is an older, offline example. Follow `RAILWAY_MIGRATION.md` for the full upload walkthrough. The website itself is the whole source folder, not the preview file.

## Evaluations in 1.5

- The saved universe includes 128 companies. Industry-based ratings get an additional sector comparison where coverage allows. The score and rank still use the original group. A change in screen status is flagged. Four-quarter windows older than 120 days get a separate notice.
- Visitors can enter an exact scenario price and select an earnings decline. Provider rate limits pause new live requests for five minutes per web worker while dated reports remain available.

- Annual Quality still uses three aligned years. Opportunity uses four consecutive quarters when newer and complete, with the most recent cash and debt balances. The fiscal-year fallback is labeled. See `valuation.py`.
- For valuation yields only, full credit starts at the higher of twice the peer median or the peer 90th percentile. Quality ≥60 and combined ≥150 remain the unrounded thresholds. A 20% stress case and company-specific flags are separate from scoring.
- `/search?q=MSFT&refresh=1` checks a single company. The five-minute cache and 30-second timeout bound provider requests. Saved and date-pinned ranking links never overwrite their snapshot. The peer universe remains the most recent usable publication.
- `eps_data.py` checks missing annual EPS using a separate dated provider series. The identifiers are documented in [yfinance issue 3083](https://github.com/ranaroussi/yfinance/issues/3083) and [the field mapping](https://github.com/ranaroussi/yfinance/pull/3086). Test them after changing provider versions. An unavailable series can use a matched, dated archive for 90 days. A conflicting series cannot silently fall back to the archive.
- The publishing job is scheduled for 22:37 UTC Monday through Friday. Check `/data-status` for the collection ID, quote range, four-quarter coverage, verified and archived EPS counts. Research older than five days is marked historical. A schedule does not guarantee delivery.
- Inputs and outputs are provisional research data. Neither a passing test nor a screen match establishes investment performance.

## What changed

- Model 3.2 uses annual Quality and aligned trailing valuation. Earnings growth appears once; analyst targets and momentum are context only.
- Dated industry/sector references require at least eight other comparable observations, with the group and tickers shown.
- The 128-company sample exposes all usable reports, strict screen matches, a Quality watchlist, partial scores and unrated reasons.
- `/discover` filters research candidates by sector, size, priority and minimum Quality.
- `/suggest-company` saves visitor requests privately. Only a company name is required; the ticker and expandable note are optional. `/admin/login` opens the owner review inbox; PostgreSQL is required in production.
- A weekday GitHub Actions job collects data, checks coverage, retains the last good snapshot on failure, and commits a successful snapshot for Railway autodeploy.

Weights, peer selection and thresholds are provisional. This is research software, not a backtested return forecast. See `/methodology` and `validation/MODEL_COMPARISON.md`.

## Run locally

Requires Python 3.12. In a terminal opened in this folder:

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
python -m pip install -r requirements.lock
python app.py
```

Open the local URL printed by Flask (normally `http://127.0.0.1:5000`). Local development stores suggestions in `instance/suggestions.sqlite3`, ignored by git. Set a local `ADMIN_PASSWORD` of at least 16 characters if testing the inbox. Set a persistent random `SECRET_KEY` to keep local sessions across restarts. Production needs the variables in the Railway guide and HTTPS.

## Validate and refresh

```bash
python -m pip install pytest beautifulsoup4
python -m pytest -q
node --test tests/test_search_ui.cjs
python refresh_recommendations.py
python validate_model.py
python export_preview.py
```

A manual refresh makes external provider requests and may take substantial time. Do not run overlapping scans. `validate_model.py` and `export_preview.py` use saved data; the preview export does not read the private inbox.

For PostgreSQL integration tests, set `DATABASE_TEST_URL` to a **disposable database named `thesis_test`**. The tests reset its tables. Never point that variable at a real inbox. The supplied GitHub Actions workflow creates and tests a temporary PostgreSQL service automatically.

Company search uses the bundled SEC name/ticker directory before contacting Yahoo. The weekday workflow refreshes this directory with `python refresh_company_directory.py`; a failed or incomplete directory download preserves the prior file. Directory entries only identify companies and do not add them to the scored research universe. Reports outside the saved universe still depend on Yahoo availability. Live report collection stops after 30 seconds, with one live collection per web worker to bound memory use. Node.js is needed only for the JavaScript regression tests, not for hosting.

## Files

- `app.py`, `templates/`, `static/`: public website and live report requests.
- `financials.py`, `scoring.py`: dated annual metrics and model 3.2 rules.
- `recommendations.py`, `refresh_recommendations.py`, `universe.json`: snapshot serving and refresh pipeline.
- `submissions.py`: private persisted inbox, owner access, validation and rate limits.
- `data/recommendations.json`, `data/history/`: public saved research data; never visitor submissions.
- `baseline/`: earlier scoring code and snapshot retained for comparison.
- `validation/`: recorded validation evidence, current model comparison and sensitivity output.
- `PREVIEW.html`: standalone preview; no backend or live form submission.
- `RAILWAY_MIGRATION.md`: complete deployment instructions.
- `Dockerfile`, `gunicorn.conf.py`, `requirements.lock`: production runtime.

No production secrets or visitor submissions are included. This package does not activate hosting, account billing or the GitHub schedule by itself.
