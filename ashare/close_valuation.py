"""Quality of an A-share mark as known to the execution ledger at a cutoff."""
from .calendar import last_completed_day, local, phase, trading_day

USABLE = {'INTRADAY', 'CLOSE'}


def quality(quote, at):
    """Distinguish a reference price from a usable intraday or settled mark.

    CLOSE is evidence from the quote provider, not exchange certification.
    The 15:00 timestamp is the provider's observation, never receipt time.
    """
    if not quote or (quote.get('price_cents') or 0) <= 0:
        return 'MISSING'
    current = local(at)
    observed = local(quote['observed_at'])
    received = local(quote['first_seen_at'])
    if observed > current or received > current or trading_day(current.date()) is None:
        return 'UNAVAILABLE'
    time = current.strftime('%H:%M')
    if phase(current) == 'CONTINUOUS':
        return 'INTRADAY' if (current - observed).total_seconds() <= 90 else 'STALE'
    if trading_day(current.date()):
        if '11:30' <= time < '13:00':
            # Lunch is a break, not a close. Require the final morning minute
            # (or a provider update during lunch), not any same-day price.
            cutoff = current.replace(hour=11, minute=30, second=0, microsecond=0)
            return 'INTRADAY' if (cutoff - observed).total_seconds() <= 90 else 'STALE'
        if '14:57' <= time < '15:05':
            return 'PENDING_CLOSE'
    if (observed.date().isoformat() != last_completed_day(current)
            or observed.strftime('%H:%M') < '15:00' or received < observed):
        return 'PENDING_CLOSE'
    return 'CLOSE'


def mark(position, quote, at):
    """Preserve the reference value and evidence even for an incomplete mark."""
    state = quality(quote, at)
    evidence = quote or {}
    position.update(mark_cents=evidence.get('price_cents'), quote_at=evidence.get('observed_at'),
                    quote_first_seen_at=evidence.get('first_seen_at'), quote_id=evidence.get('id'),
                    quote_quality=state)
    return state in USABLE
