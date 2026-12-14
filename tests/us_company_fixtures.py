"""Synthetic US day observations and issuer metrics for offline tests."""
from datetime import date, timedelta


def days_ending(end, count):
    day = date.fromisoformat(end)
    days = []
    while len(days) < count:
        if day.weekday() < 5 and day.isoformat() not in ('2026-09-07', '2026-11-26'):
            days.append(day)
        day -= timedelta(days=1)
    return list(reversed(days))


def us_bars(end, count=24):
    return [{'date': d.isoformat(), 'price_micros': 80_000_000 + i * 1_000_000}
            for i, d in enumerate(days_ending(end, count), 1)]


def issuer_data(symbol):
    taxonomy, unit = ('ifrs-full', 'TWD') if symbol == 'US:TSM' else ('us-gaap', 'USD')
    row = {'start': '2026-04-01', 'end': '2026-06-30', 'filed': '2026-08-01', 'val': 100, 'unit': unit}
    return {'status': 'READY', 'financial_taxonomy': taxonomy, 'reporting_currency': unit,
            'metrics': {key: [row] for key in ('revenue', 'profit', 'assets', 'cash', 'operating_cashflow')}}
