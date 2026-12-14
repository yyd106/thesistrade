"""Verify historical US close-to-close score windows against the exchange calendar."""
import json
from datetime import date, timedelta
from functools import lru_cache

from .storage import normalize_time
from .us_calendar import session_bounds


@lru_cache(maxsize=2048)
def _sessions(anchor, periods):
    # A five-period close-to-close return needs six consecutive session closes.
    dates = []
    while len(dates) <= periods:
        anchor += timedelta(days=1)
        if session_bounds(anchor):
            dates.append(anchor.isoformat())
    return tuple(dates)


def expected_window(row):
    """Preserve the registered UTC day cutoff, independent of the available bars."""
    days = row['horizon_days']
    if type(days) is not int or days <= 0:
        return None
    try:
        decision = date.fromisoformat(normalize_time(row['created_at'])[:10])
        anchor = max(decision, date.fromisoformat(row['as_of_day']))
        return _sessions(anchor, days)
    except (TypeError, ValueError, OverflowError):
        return None  # Unusable registry dates or calendar coverage gap.


def audit(store, at):
    """Read-only v2 screen. Matching endpoints cannot prove intermediate data quality."""
    from .evaluation import (SCORE_METHOD, QUICK_SCORE_METHOD, QUICK_HORIZON_DAYS,
                             US_SCORE_METHOD, US_QUICK_SCORE_METHOD)
    at = normalize_time(at)
    result = {'version': 'us-window-audit-v1', 'as_of': at,
              'target_methods': [US_SCORE_METHOD, US_QUICK_SCORE_METHOD],
              'screened': 0, 'shifted': 0, 'unknown': 0, 'endpoints_match': 0, 'examples': []}
    rows = store.db.execute("""
        SELECT r.id,r.created_at,r.as_of_day,r.horizon_days,s.method,s.score_json
        FROM signal_registry r JOIN signal_scores s ON s.signal_id=r.id
        WHERE r.symbol GLOB 'US:*' AND s.method IN (?,?) AND s.status='SCORED'
        AND r.created_at<=? AND s.scored_at<=? ORDER BY r.created_at,r.id,s.method
        """, (SCORE_METHOD, QUICK_SCORE_METHOD, at, at))
    for row in rows:
        result['screened'] += 1
        if row['method'] == QUICK_SCORE_METHOD:
            row = {**dict(row), 'horizon_days': QUICK_HORIZON_DAYS}
        dates = expected_window(row)
        try:
            score = json.loads(row['score_json'])
            actual = [date.fromisoformat(score[k]).isoformat() for k in ('entry_date', 'exit_date')]
        except (TypeError, ValueError, KeyError):
            actual = None
        expected = [dates[0], dates[-1]] if dates else None
        if not expected or not actual:
            status = 'unknown'
        elif expected != actual:
            status = 'shifted'
        else:
            status = 'endpoints_match'
        result[status] += 1
        if status != 'endpoints_match' and len(result['examples']) < 20:
            result['examples'].append({'id': row['id'], 'method': row['method'], 'status': status,
                                       'actual': actual, 'expected': expected})
    return result
