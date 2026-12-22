"""Model 3.2: dated financials, independent scores and explicit peer evidence.

Weights and screening thresholds are provisional research rules, not validated
return forecasts. Analyst targets and momentum are context only.
"""
from datetime import datetime, timezone
import math
import statistics

MODEL_VERSION = '3.2'
MAX_ANNUAL_DAYS = 460
MAX_QUOTE_DAYS = 5
MIN_PEERS = 8
QUALITY = [
    ('Operating return on capital', 'operating_return_pct', 20, [0, 25]),
    ('Three-year operating margin', 'operating_margin_3y_pct', 15, []),
    ('Three-year free-cash-flow margin', 'fcf_margin_3y_pct', 15, []),
    ('Cash-flow consistency', 'fcf_positive_years_pct', 10, [0, 100]),
    ('Net debt / EBITDA', 'net_debt_to_ebitda', 15, [0, 4]),
    ('Annualized revenue growth', 'revenue_cagr_pct', 10, [-5, 20]),
    ('Annualized diluted EPS growth', 'eps_cagr_pct', 15, [0, 25]),
]
OPPORTUNITY = [
    ('Annual earnings yield', 'earnings_yield_pct', 35, []),
    ('Annual free-cash-flow yield', 'fcf_yield_pct', 35, []),
    ('Annual EBITDA / enterprise value', 'ebitda_yield_pct', 30, []),
]
PEER_KEYS = {'operating_margin_3y_pct', 'fcf_margin_3y_pct',
             'earnings_yield_pct', 'fcf_yield_pct', 'ebitda_yield_pct'}
YIELDS = {row[1] for row in OPPORTUNITY}
UNSUPPORTED = {'Financial Services', 'Real Estate'}


def utcnow():
    return datetime.now(timezone.utc)


def age_days(value, now=None):
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return ((now or utcnow()) - date).total_seconds() / 86400
    except (ValueError, TypeError, AttributeError):
        return math.inf


def valid(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def check_rubrics(quality, opportunity):
    keys = [key for _, key, _, _ in quality + opportunity]
    if len(set(keys)) != len(keys):
        raise ValueError('A metric can contribute to only one factor.')
    for rubric in (quality, opportunity):
        if sum(weight for _, _, weight, _ in rubric) != 100:
            raise ValueError('Each rubric must total 100 points.')


check_rubrics(QUALITY, OPPORTUNITY)


def meets_screen(quality, combined):
    return valid(quality) and valid(combined) and quality >= 60 and combined >= 150


def score_text(value):
    """Use display precision only after sorting and screening."""
    if not valid(value):
        return '—'
    label = f'{value:.2f}'
    if float(label) in (60, 70, 80, 90, 150) and float(label) > value:
        return '<' + label[:-3]
    return label


def linear(value, low, high):
    return max(0.0, min(1.0, (value - low) / (high - low)))


def current_quote(r, now):
    return (0 <= age_days(r.get("market_data_as_of"), now) <= MAX_QUOTE_DAYS
            and all(valid(r.get(k)) and r[k] > 0 for k in ("price", "market_cap")))


def period_for(r, key):
    if key in YIELDS:
        return r.get("valuation_period_end", r.get("annual_period_end"))
    return r.get("annual_period_end")


def recent_period(r, key, now):
    limit = 180 if key in YIELDS and r.get("valuation_basis") == "TTM" else MAX_ANNUAL_DAYS
    return 0 <= age_days(period_for(r, key), now) <= limit


def peer_reference(report, reports, now=None):
    now = now or utcnow()
    peers = [r for r in reports.values() if r.get("symbol") != report["symbol"]
             and r.get("sector") not in UNSUPPORTED]
    result = {}
    for key in sorted(PEER_KEYS):
        comparable = [r for r in peers if valid(r.get(key)) and recent_period(r, key, now)
                      and (key not in YIELDS or (current_quote(r, now) and r.get("currency_compatible")))]
        for category in ("industry", "sector"):
            label = report.get(category)
            if not label or label.startswith("Unknown"):
                continue
            selected = [r for r in comparable if r.get(category) == label]
            if len(selected) < MIN_PEERS:
                continue
            values = [r[key] for r in selected]
            median = statistics.median(values)
            if median <= 0:
                continue
            ref = {"median": median, "count": len(selected), "basis": category,
                   "group": label, "as_of": now.isoformat(),
                   "symbols": sorted(r["symbol"] for r in selected),
                   "oldest_period": min(period_for(r, key) for r in selected),
                   "newest_period": max(period_for(r, key) for r in selected)}
            if key in YIELDS:
                # Give high yields room to differ even in a skewed peer group.
                p90 = statistics.quantiles(values, n=10, method="inclusive")[-1]
                ref.update(p90=p90, full_credit=max(2 * median, p90),
                           ttm_count=sum(r.get("valuation_basis") == "TTM" for r in selected),
                           oldest_quote=min(r["market_data_as_of"] for r in selected))
            result[key] = ref
            break
    return result


def score_component(name, value, maximum, bounds, reference=None):
    if not valid(value):
        return None
    if name == 'Net debt / EBITDA':
        fraction = 1 - linear(value, *bounds)
    elif bounds:
        fraction = linear(value, *bounds)
    elif reference and reference.get('count', 0) >= MIN_PEERS and valid(reference.get('median')) and reference['median'] > 0:
        midpoint = reference['median']
        ceiling = reference.get('full_credit', 2 * midpoint)
        if not valid(ceiling) or ceiling <= midpoint:
            return None
        fraction = (.5 * linear(value, 0, midpoint) if value <= midpoint
                    else .5 + .5 * linear(value, midpoint, ceiling))
    else:
        return None
    return maximum * fraction


def sector_comparison(report, peers, now):
    """Recalculate only peer-based factors with the wider sector as a sensitivity check."""
    if not report.get("eligible_data") or not peers:
        return None
    if not any(ref["basis"] == "industry" for ref in report["peer_reference"].values()):
        return None
    references = peer_reference(dict(report, industry=""), peers, now)
    groups = {"quality": [], "opportunity": []}
    counts = []
    for row in report["score_evidence"]:
        points = row["score"]
        if row["key"] in PEER_KEYS:
            ref = references.get(row["key"])
            if not ref or ref["basis"] != "sector":
                return None
            counts.append(ref["count"])
            points = score_component(row["factor"], row["input"], row["maximum"], [], ref)
        if points is None:
            return None
        groups[row["group"]].append(points)
    quality = math.fsum(groups["quality"])
    opportunity = math.fsum(groups["opportunity"])
    combined = math.fsum([quality, opportunity])
    return {"quality": quality, "opportunity": opportunity, "combined": combined,
            "match": meets_screen(quality, combined), "minimum_peers": min(counts),
            "maximum_peers": max(counts)}


def gap_text(gap):
    return 'less than 0.01' if 0 < gap < .005 else f'{gap:.2f}'


def evaluate(report, now=None, peers=None):
    now = now or utcnow()
    references = peer_reference(report, peers, now) if peers is not None else report.get('peer_reference', {})
    # A saved reference is usable only with its original date, never silently freshened.
    references = {key: ref for key, ref in references.items() if 0 <= age_days(ref.get('as_of'), now) <= 5
                  and (not ref.get('oldest_quote') or 0 <= age_days(ref['oldest_quote'], now) <= MAX_QUOTE_DAYS)}
    report['peer_reference'] = references
    supported = report.get('sector') not in UNSUPPORTED
    statement_recent = recent_period(report, 'operating_return_pct', now)
    valuation_recent = recent_period(report, 'earnings_yield_pct', now)
    quote_ok = current_quote(report, now)
    groups, evidence, missing_groups, raw_missing = [], [], [], []
    for rubric, group_name in [(QUALITY, 'quality'), (OPPORTUNITY, 'opportunity')]:
        rows, missing = [], []
        for name, key, weight, bounds in rubric:
            value = report.get(key)
            if key in YIELDS and report.get('valuation_basis') == 'TTM':
                name = name.replace('Annual ', 'TTM ')
            note = None
            known_nonpositive = (key == 'eps_cagr_pct' and report.get('eps_growth_state') == 'nonpositive_history') or (key == 'net_debt_to_ebitda' and report.get('leverage_state') == 'nonpositive_ebitda')
            if known_nonpositive:
                score = 0.0
                note = ('Nonpositive diluted EPS in the measured period. Growth earns zero points.'
                        if key == 'eps_cagr_pct' else 'Nonpositive EBITDA. Leverage earns zero points.')
            else:
                score = score_component(name, value, weight, bounds, references.get(key))
            if score is None:
                if not valid(value):
                    missing.append(name)
                    raw_missing.append(name)
                else:
                    missing.append(name + ': at least 8 comparable peer observations required')
            rows.append((name, score, weight))
            evidence.append({'factor': name, 'key': key, 'group': group_name, 'input': value,
                             'score': score, 'maximum': weight, 'note': note,
                             'peer': references.get(key)})
        if group_name == "quality" and not statement_recent:
            missing.append('Recent aligned annual statements')
        if group_name == 'quality' and report.get('quality_window_years') is None:
            missing.append('Three consecutive annual statements')
        if group_name == 'opportunity':
            if not valuation_recent:
                missing.append('Recent four-quarter or fiscal-year financials')
            if not quote_ok:
                missing.append('Recent positive price and market capitalization')
            if not report.get('currency_compatible'):
                missing.append('Matching quote and financial currencies')
        groups.append(rows)
        missing_groups.append(list(dict.fromkeys(missing)))
    q_missing, o_missing = missing_groups
    q_ok = supported and not q_missing
    o_ok = supported and not o_missing
    q = math.fsum(row[1] for row in groups[0]) if q_ok else None
    o = math.fsum(row[1] for row in groups[1]) if o_ok else None
    combined = math.fsum((q, o)) if q_ok and o_ok else None
    screen_match = meets_screen(q, combined)
    if not supported:
        category, answer, reason = 'excluded', 'Not supported', 'Financial and real-estate businesses need separate models.'
    elif screen_match:
        category, answer, reason = 'screen', 'Meets research screen', f'Quality meets the 60-point minimum. The total is {gap_text(combined - 150)} points above 150.' if combined > 150 else 'Quality meets the minimum of 60 and the combined score meets 150 exactly.'
    elif q_ok and q >= 70:
        category, answer, reason = 'watchlist', 'Quality watchlist', 'Quality is at least 70. Review valuation, business risks and company filings before considering an investment.'
    elif q_ok or o_ok:
        category, answer, reason = 'research', 'Available for research', 'The company remains visible for research. A lower score or an incomplete second score is not a sell instruction.'
    else:
        category, answer, reason = 'excluded', 'Insufficient data', 'Scores are withheld until the required dated inputs and comparable peer data are available.'
    if combined is not None and not screen_match:
        gaps = []
        if q < 60:
            gaps.append(f"{gap_text(60 - q)} more Quality points")
        if combined < 150:
            gaps.append(f"{gap_text(150 - combined)} more combined points")
        reason = 'The screen requires ' + ' and '.join(gaps) + '.'
        if q < 60:
            reason += ' A lower price alone cannot close the Quality gap.'
    elif supported and combined is None:
        reason = "The screen needs both scores. Check the evidence for " + (q_missing or o_missing)[0] + "."
        if report.get("eps_conflict"):
            reason = "New EPS data conflicts with the archive and could not be verified. Quality is withheld."
    report.update(model_version=MODEL_VERSION, business_quality=q, opportunity=o,
                  business_breakdown=groups[0], opportunity_breakdown=groups[1],
                  business_label='Financial quality' if q_ok else 'Not rated',
                  opportunity_label='Relative valuation' if o_ok else 'Not rated',
                  score_evidence=evidence, quality_missing=q_missing, opportunity_missing=o_missing,
                  missing_data=list(dict.fromkeys(q_missing + o_missing)),
                  quality_complete=q_ok, opportunity_complete=o_ok, eligible_data=q_ok and o_ok,
                  fetch_complete=supported and not raw_missing and statement_recent and valuation_recent and quote_ok
                      and report.get('quality_window_years') is not None and bool(report.get('currency_compatible')),
                  screen_match=screen_match, category=category,
                  rating_source='Quantitative research · model ' + MODEL_VERSION + ' · provisional weights',
                  decision={'combined': combined, 'answer': answer, 'class': 'yes' if screen_match else 'maybe', 'reason': reason})
    report["sector_check"] = sector_comparison(report, peers, now)
    from research import explain
    explain(report, now=now)
    return report
