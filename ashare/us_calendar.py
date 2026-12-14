"""US equity regular sessions in Eastern time, verified 2026-12-13.

https://www.nyse.com/trade/hours-calendars
https://ir.theice.com/press/news-details/2024/NYSE-Group-Announces-2025-2026-and-2027-Holiday-and-Early-Closings-Calendar/default.aspx
https://ir.theice.com/press/news-details/2024/The-New-York-Stock-Exchange-Will-Close-Markets-on-January-9-to-Honor-the-Passing-of-Former-President-Jimmy-Carter-on-National-Day-of-Mourning/default.aspx
https://ir.theice.com/press/news-details/2025/NYSE-Group-Announces-2026-2027-and-2028-Holiday-and-Early-Closings-Calendar/

Maintain the explicit dates for announced closures. Unknown years fail closed.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo('America/New_York')
_CLOSED = {
    2025: '0101 0109 0120 0217 0418 0526 0619 0704 0901 1127 1225'.split(),
    2026: '0101 0119 0216 0403 0525 0619 0703 0907 1126 1225'.split(),
    2027: '0101 0118 0215 0326 0531 0618 0705 0906 1125 1224'.split(),
    2028: '0117 0221 0414 0529 0619 0704 0904 1123 1225'.split(),
}
_EARLY = {2025: ('0703', '1128', '1224'), 2026: ('1127', '1224'),
          2027: ('1126',), 2028: ('0703', '1124')}


def eastern(at):
    t = datetime.fromisoformat(at) if isinstance(at, str) else at
    if not isinstance(t, datetime) or t.utcoffset() is None:
        raise ValueError('美股时间缺少时区')
    return t.astimezone(NY)


def session_bounds(day):
    d = date.fromisoformat(day) if isinstance(day, str) else day
    if d.year not in _CLOSED:
        raise ValueError('美股交易日历未覆盖该年份')
    key = d.strftime('%m%d')
    if d.weekday() >= 5 or key in _CLOSED[d.year]:
        return None
    close = 13 if key in _EARLY[d.year] else 16
    return datetime.combine(d, time(9, 30), NY), datetime.combine(d, time(close), NY)


def _close(at, step):
    t = eastern(at)
    d = t.date()
    while True:
        bounds = session_bounds(d)
        if bounds and (bounds[1] > t) == (step > 0):
            return bounds[1]
        d += timedelta(days=step)


def first_close_after(at):
    return _close(at, 1)


def prior_close(at):
    return _close(at, -1)


def covers_session(at, valid_until):
    """A 12h plan must reach the open and, if reachable, cover the close."""
    try:
        current, expiry = eastern(at), eastern(valid_until)
        if expiry <= current:
            return False
        horizon = (current.astimezone(timezone.utc) + timedelta(hours=12)).astimezone(NY)
        close = first_close_after(current)
        start, _ = session_bounds(close.date())
        # Before the evening window a 12h plan may only reach the open.
        # Avoid advancing a rolling deadline on every same-window publish retry.
        if start >= horizon:
            return True
        return expiry >= close if close <= horizon else expiry > start
    except (ValueError, TypeError):
        return False
