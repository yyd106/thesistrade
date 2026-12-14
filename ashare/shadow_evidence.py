"""Point-in-time inputs for the daily A-share shadow replay. Never updates live records."""
from .calendar import local
from .storage import normalize_time


def opening(day):
    return normalize_time(day + 'T09:30:00+08:00')


def window_check(window, completed, at):
    """Validate the frozen publication, never the presently ACTIVE decision."""
    from .manual_windows import PREFIX
    from .stock_scope import validate_window
    if window is None:
        return 'INSUFFICIENT', 'MANUAL_WINDOW_MISSING'
    try:
        validate_window(window, completed)
        scheduled = local(window['key'][len(PREFIX):])
    except (ValueError, TypeError, AttributeError):
        return 'INSUFFICIENT', 'MANUAL_WINDOW_MALFORMED'
    if (scheduled.date() != local(at).date() or scheduled.strftime('%H:%M') not in ('08:00', '12:00')
            or not scheduled <= local(completed) < local(at)):
        return 'INVALIDATED', 'A_ENTRY_WINDOW_MISMATCH'
    return 'VERIFIED', None


def opening_lists(store, config, days):
    """Inclusive changes from reconcile(), applied strictly before each open.

    A non-manual legacy book without any event history is only a static
    counterfactual. It cannot establish the membership for a funded replay.
    """
    rows = iter(store.db.execute("""SELECT id,symbol,at,membership,buy_eligible,fingerprint
        FROM industry_memberships WHERE symbol LIKE 'sh%' OR symbol LIKE 'sz%' ORDER BY julianday(at),id"""))
    event = next(rows, None)
    if event is None and not config.get('manual_stock_scope') and not config.get('industry_enabled'):
        assumed = {row['symbol']: {'buy_eligible': not row.get('research_only')} for row in config['watchlist']}
        return {day: assumed for day in days}, {'status': 'INSUFFICIENT', 'basis': 'STATIC_SCENARIO', 'unknown': days}
    snapshots, current, unknown = {}, {}, []
    observed = False
    for day in days:
        cutoff = opening(day)
        while event is not None and normalize_time(event['at']) < cutoff:
            observed = True
            if event['membership'] == 'CORE':
                current[event['symbol']] = {key: event[key] for key in ('id', 'at', 'buy_eligible', 'fingerprint')}
            else:
                current.pop(event['symbol'], None)
            event = next(rows, None)
        if observed:
            snapshots[day] = dict(sorted(current.items()))
        else:
            unknown.append(day)
    return snapshots, {'status': 'INSUFFICIENT' if unknown else 'CHECKED',
                       'basis': 'MEMBERSHIP_EVENTS', 'unknown': unknown}


def capital_schedule(store, days):
    """Project recorded external flows to the first opening strictly after each receipt.

    A-share-only simulation starts in cash. Dividends and taxes specific to
    actual holdings are not shareholder flows and must not be transplanted.
    """
    if not days:
        return {'status': 'INSUFFICIENT', 'reason': 'NO_REPLAY_DAYS'}
    flows = [dict(row) for row in store.db.execute("""SELECT id,kind,amount_cents,created_at
        FROM paper_flows WHERE account_id='DEMO_PAPER' AND julianday(created_at)<julianday(?)
        AND kind NOT IN ('CASH_DIVIDEND','DIVIDEND_TAX') ORDER BY julianday(created_at),rowid""", (opening(days[-1]),))]
    for row in flows:
        row['created_at'] = normalize_time(row['created_at'])
        if type(row['amount_cents']) is not int:
            return {'status': 'INSUFFICIENT', 'reason': 'AMBIGUOUS_CAPITAL_FLOW'}
    if (not flows or flows[0]['kind'] != 'SIMULATED_INITIAL' or flows[0]['amount_cents'] <= 0
            or flows[0]['created_at'] >= opening(days[0])):
        return {'status': 'INSUFFICIENT', 'reason': 'INITIAL_CAPITAL_UNPROVEN'}
    if any(not ((row['kind'] == 'SIMULATED_CONTRIBUTION' and row['amount_cents'] > 0)
                or (row['kind'] == 'SIMULATED_WITHDRAWAL' and row['amount_cents'] < 0)) for row in flows[1:]):
        return {'status': 'INSUFFICIENT', 'reason': 'AMBIGUOUS_CAPITAL_FLOW'}
    receipts = {}
    index = 0
    for day in days:
        cutoff = opening(day)
        while index < len(flows) and flows[index]['created_at'] < cutoff:
            receipts.setdefault(day, []).append(flows[index])
            index += 1
    return {'status': 'CHECKED', 'receipts': receipts, 'net_cents': sum(r['amount_cents'] for r in flows),
            'cutoff_exclusive': opening(days[-1])}


def activate(store, method, key, run_id, at):
    """Pointer and append-only activation are published in the same write transaction."""
    store.db.execute("""CREATE TABLE IF NOT EXISTS shadow_activations(
        id INTEGER PRIMARY KEY AUTOINCREMENT, method TEXT NOT NULL, run_id TEXT NOT NULL,
        activated_at TEXT NOT NULL)""")
    store.db.execute("""CREATE INDEX IF NOT EXISTS shadow_activation_time
        ON shadow_activations(method,activated_at,id)""")
    store.db.execute('INSERT INTO shadow_activations(method,run_id,activated_at) VALUES(?,?,?)', (method, run_id, at))
    latest = store.db.execute("""SELECT run_id FROM shadow_activations WHERE method=?
        ORDER BY activated_at DESC,id DESC LIMIT 1""", (method,)).fetchone()
    store.db.execute('INSERT OR REPLACE INTO service_state VALUES(?,?)', (key, latest[0]))
