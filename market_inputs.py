"""Capture the actual price date and comparable quarterly statement rows."""
from datetime import datetime, timezone
import pandas as pd

from financials import extract_annual
from scoring import age_days, valid


def quote_time(info, history, now):
    # A history row and the quote in get_info can be from different sessions.
    if valid(info.get("regularMarketPrice")) and valid(info.get("regularMarketTime")):
        try:
            stamp = datetime.fromtimestamp(info["regularMarketTime"], timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
        return stamp.isoformat() if stamp <= now else None
    if history is None or history.empty or "Close" not in history:
        return None
    closes = history["Close"].dropna()
    if closes.empty or not isinstance(closes.index, pd.DatetimeIndex):
        return None
    if info.get("regularMarketPrice") is not None:
        # Only date the price with a historical close if the amounts agree.
        if not valid(info["regularMarketPrice"]) or abs(float(closes.iloc[-1]) - info["regularMarketPrice"]) > 0.005:
            return None
    stamp = closes.index[-1].isoformat()
    return stamp if age_days(stamp, now) >= 0 else None


def quarterly_rows(ticker):
    """Keep only financial line items. A missing statement leaves an annual fallback."""
    try:
        income = ticker.quarterly_income_stmt
        cash = ticker.quarterly_cashflow
        balance = ticker.quarterly_balance_sheet
        # Reuse the line-item mapping only. Never annualize quarterly EPS or debt.
        return extract_annual(income, cash, balance, None, None, None)["annual_periods"][:5]
    except Exception:
        return []
