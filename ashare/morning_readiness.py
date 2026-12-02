"""Read-only reconstruction of the Beijing morning research window from its frozen identities."""
import json
import re
from collections import Counter
from datetime import datetime, time, timedelta

from .calendar import SH, last_completed_day, local, trading_day
from .manual_windows import PREFIX, TRADING_TIMES
from .storage import normalize_time


def _stamp(value):
    try:
        return normalize_time(value)
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def _object(value):
    try:
        result = json.loads(value)
    except (ValueError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def receipt_time(store, identity, completed, state, *, local_ack_only=False):
    if not isinstance(identity, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', identity):
        return None, None
    path = store.root / 'workflow' / 'cloud-sync' / identity / 'receipt.json'
    try:
        response = _object(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError):
        response = {}
    if response and (response.get('bundle_id') != identity
                     or response.get('status') not in ('ACCEPTED', 'ALREADY_RECEIVED')
                     or _stamp(response.get('completed_at')) != completed):
        return None, None
    if response:
        for key in (('acknowledged_at',) if local_ack_only else ('received_at', 'acknowledged_at')):
            stamp = _stamp(response.get(key))
            if stamp and stamp >= completed:
                return stamp, key
    # This small checkpoint is set only after verifying both IDs and the cloud acceptance status.
    stamp = None
    if state.get('a_priority') and state.get('a_decision_id') == identity:
        stamp = _stamp(state.get('a_cloud_ack_at'))
    elif state.get('stage') == 'PUBLISHED' and state.get('decision_id') == identity:
        stamp = _stamp(state.get('cloud_ack_at'))
    if stamp and stamp >= completed:
        return stamp, 'acknowledged_at'
    return None, None


def _plan(store, market, symbol, identity, state, key, start, deadline, completed):
    """A new A-share plan belongs to this window; an unchanged US plan needs a current recheck."""
    fields = ('plans', 'activated_at') if market == 'A' else ('global_plans', 'created_at')
    table, created = fields
    row = store.db.execute(f'SELECT {created},valid_until,payload_json FROM {table} WHERE symbol=? AND id=?',
                           (symbol, identity)).fetchone()
    if not row or not _stamp(row[0]) or not _stamp(row[1]):
        return ['PLAN_MISSING']
    effective, expires = _stamp(row[0]), _stamp(row[1])
    source_cutoff = min(deadline, completed) if completed else deadline
    if effective >= deadline:
        return ['PLAN_OUTSIDE_WINDOW']
    if market == 'US':
        rechecked = _stamp((state.get('us_rechecked_at') or {}).get(symbol))
        if not rechecked or rechecked >= deadline or rechecked < start or rechecked > source_cutoff or effective > rechecked:
            return ['US_RECHECK_UNVERIFIED']
    elif not start <= effective <= source_cutoff:
        return ['PLAN_OUTSIDE_WINDOW']
    payload = _object(row[2])
    if expires <= deadline:
        return ['PLAN_EXPIRED']
    if market == 'US':
        gaps = [] if payload.get('model_status') == 'SUCCEEDED' else ['US_RESEARCH_OR_DATA_INCOMPLETE']
        if state.get('company_news_enabled'):
            news = store.db.execute("""SELECT c.status FROM data_attempts c JOIN runs r ON r.id=c.run_id
                WHERE c.run_id=? AND c.symbol=? AND c.source='company_news_search' AND c.resource_key=''
                  AND c.checked_at>=? AND c.checked_at<=? AND substr(r.job_key,1,?)=?
                ORDER BY c.checked_at DESC,c.id DESC LIMIT 1""",
                (state.get('batch_id'), symbol, start, rechecked, len(key + ':collect:'), key + ':collect:')).fetchone()
            if not news or news[0] != 'OK':
                gaps.append('SOURCE_GAP:company_news_search')
        return gaps
    batch = (state.get('a_batches') or {}).get(symbol)
    if not batch:
        return ['BATCH_UNVERIFIED']
    evidence = store.db.execute("""SELECT b.checks_json,b.ready_at FROM batch_stocks b JOIN runs r ON r.id=b.batch_id
        WHERE b.batch_id=? AND b.symbol=? AND substr(r.job_key,1,?)=?""",
        (batch, symbol, len(key + ':collect:'), key + ':collect:')).fetchone()
    if not evidence or not _stamp(evidence[1]) or not start <= _stamp(evidence[1]) <= effective:
        return ['BATCH_UNVERIFIED']
    try:
        rows = json.loads(evidence[0])
    except (TypeError, ValueError):
        rows = None
    if not isinstance(rows, list):
        return ['SOURCE_CHECKS_MISSING']
    ok = {r.get('source') for r in rows if isinstance(r, dict) and r.get('status') == 'OK'}
    gaps = ['SOURCE_GAP:' + s for s in ('daily_bars', 'cninfo_catalog', 'financials')
            if s not in ok and not (s == 'daily_bars' and 'tencent_daily' in ok)]
    if state.get('company_news_enabled') and 'company_news_search' not in ok:
        gaps.append('SOURCE_GAP:company_news_search')
    basis = payload.get('basis')
    if not isinstance(basis, dict) or basis.get('last_complete_date') != last_completed_day(start):
        gaps.append('STALE_DAILY_BARS')
    blockers = list(payload.get('blockers') or []) + list(payload.get('research_gaps') or [])
    # Deliberate WAIT, risk/lot limits and a negative trend are valid results.
    data_prefix = ('MODEL_NOT_READY','NO_COLLECTION_COVERAGE','SOURCE_GAP:','UNREAD_DOCUMENT:',
                   'UNRESOLVED_EVENT:','CORPORATE_ACTION_UNVERIFIED:','LOCAL_ONLY_DOCUMENTS_UNREVIEWED',
                   'FINANCIAL_BASELINE_INCOMPLETE','MARKET_CONTEXT_INCOMPLETE','STALE_DAILY_BARS',
                   'UNADJUSTED_SERIES_MISSING','PRICE_DISCONTINUITY','SOURCE_CHANGED_DURING_RESEARCH',
                   'MEMBERSHIP_CHANGED_DURING_RESEARCH')
    gaps.extend(str(b).split(':', 1)[0] for b in blockers if isinstance(b, str) and b.startswith(data_prefix))
    return sorted(set(gaps))


def morning(store, day, observed_at):
    start = normalize_time(datetime.combine(day, time.fromisoformat(TRADING_TIMES[0]), SH).isoformat())
    deadline = normalize_time(datetime.combine(day, time(9, 25), SH).isoformat())
    key = PREFIX + start
    answer = {'day': day.isoformat(), 'deadline': deadline, 'status': 'UNKNOWN', 'reasons': [],
              'a_status': 'UNKNOWN', 'research_status': 'UNKNOWN', 'publication_scope': 'UNKNOWN',
              'ready_plans': {'A':0, 'US':0}, 'expected': {}, 'data_gaps': {}, 'missing_plans': [], 'unmatched_sources': []}
    if normalize_time(observed_at) < deadline:
        return {**answer, 'status': 'NOT_DUE', 'a_status': 'NOT_DUE', 'research_status': 'NOT_DUE'}
    row = store.db.execute('SELECT started_at,status,result_json FROM jobs WHERE id=? AND scheduled_at=?',
                           (key, start)).fetchone()
    if not row:
        return {**answer, 'reasons': ['NO_WINDOW_RECORD']}
    source = store.db.execute('SELECT payload_json FROM job_inputs WHERE job_id=?', (key,)).fetchone()
    state = _object(source[0]) if source else (_object(row[2]).get('manual_window') or {})
    reasons = answer['reasons']
    if not state and not row[0]:
        return {**answer, 'status':'INCOMPLETE', 'a_status':'INCOMPLETE', 'research_status':'INCOMPLETE',
                'reasons':['NOT_STARTED_BY_DEADLINE']}
    if not isinstance(state, dict) or state.get('scheduled_at') != start:
        return {**answer, 'reasons': ['FROZEN_SCOPE_MISSING']}
    expected = state.get('expected')
    if not isinstance(expected, dict) or set(expected) != {'A','US'} or any(
        not isinstance(items, list) or any(not isinstance(s, str) for s in items) or len(items) != len(set(items))
        for items in expected.values()):
        return {**answer, 'reasons': ['FROZEN_SCOPE_MISSING']}
    answer['expected'] = {market:len(symbols) for market,symbols in expected.items()}
    started = _stamp(state.get('started_at') or row[0])
    if not started or started < start or started >= deadline:
        return {**answer, 'status': 'INCOMPLETE', 'a_status': 'INCOMPLETE', 'research_status': 'INCOMPLETE', 'reasons': ['NOT_STARTED_BY_DEADLINE']}
    a_priority = state.get('a_priority') is True
    decision_id = state.get('a_decision_id') if a_priority else state.get('decision_id')
    row = store.db.execute('SELECT created_at,valid_until,payload_json FROM portfolio_decisions WHERE id=?',
                           (decision_id,)).fetchone() if decision_id else None
    if row and (_stamp(row[0]) or '') > normalize_time(observed_at):
        row = None
    completed = _stamp(row[0]) if row else None
    received, time_kind = receipt_time(store, decision_id, completed, state) if completed else (None, None)
    if received and received > normalize_time(observed_at):
        received, time_kind = None, None
    references = {}
    if row:
        payload = _object(row[2])
        if a_priority and payload.get('manual_window') != {'key':key, 'a_priority':True}:
            reasons.append('DECISION_WINDOW_MISMATCH')
        for d in payload.get('decisions', []):
            if isinstance(d, dict):
                references[(d.get('route'), d.get('symbol'))] = d.get('source_id')
                if a_priority and d.get('route') == 'global' and (d.get('can_increase') or d.get('action') == 'ALLOW'):
                    reasons.append('MORNING_US_BUY_AUTHORIZATION')
    only = state.get('research_only')
    if not isinstance(only, list):
        reasons.append('RESEARCH_ONLY_SCOPE_UNKNOWN')
        only = []
    for market, symbols in expected.items():
        route = 'watchlist' if market == 'A' else 'global'
        plans = (state.get('plans') or {}).get(market, {})
        for symbol in symbols:
            pid = plans.get(symbol) if isinstance(plans, dict) else None
            if not pid:
                answer['missing_plans'].append(symbol)
                continue
            gaps = _plan(store, market, symbol, pid, state, key, start, deadline,
                         None if a_priority and market == 'US' else completed)
            if gaps:
                answer['data_gaps'][symbol] = gaps
            else:
                answer['ready_plans'][market] += 1
            require_reference = symbol not in only and (market == 'A' or not a_priority)
            if require_reference and references.get((route,symbol)) != pid:
                answer['unmatched_sources'].append(symbol)
    if not completed or completed < started:
        reasons.append('NO_CURRENT_DECISION')
    if row and (not _stamp(row[1]) or _stamp(row[1]) <= deadline):
        reasons.append('DECISION_EXPIRED')
    if not received:
        reasons.append('NO_TIMED_CLOUD_ACK')
    elif received >= deadline:
        # A late local acknowledgement alone cannot establish when the cloud first received the upload.
        reasons.append('CLOUD_RECEIVED_LATE' if time_kind == 'received_at' else 'ACK_OBSERVED_AFTER_DEADLINE')
    a_symbols = set(expected['A'])
    a_gaps = a_symbols.intersection(answer['missing_plans']) | a_symbols.intersection(answer['data_gaps'])
    a_status = 'READY' if a_symbols and not reasons and not a_gaps and not a_symbols.intersection(answer['unmatched_sources']) else 'INCOMPLETE'
    if answer['missing_plans']: reasons.append('MISSING_WINDOW_PLANS')
    if answer['data_gaps']: reasons.append('PLAN_OR_SOURCE_GAPS')
    if answer['unmatched_sources']: reasons.append('PORTFOLIO_SOURCE_MISMATCH')
    research_status = 'INCOMPLETE' if answer['missing_plans'] or answer['data_gaps'] else 'READY'
    scope = 'A_ONLY_US_DEFERRED' if a_priority and expected['US'] else 'CURRENT_LIST'
    answer.update(status='READY' if a_status == 'READY' and not reasons else 'INCOMPLETE',
                  a_status=a_status, research_status=research_status,
                  publication_scope=scope if a_status == 'READY' and not answer['unmatched_sources'] else 'UNCONFIRMED',
                  decision_id=decision_id, cloud_at=received, cloud_time_kind=time_kind)
    if received and started <= received:
        answer['start_to_cloud_seconds'] = int((local(received)-local(started)).total_seconds())
    return answer


def period(store, start, end):
    day, last = local(start).date(), local(end).date()
    rows = []
    while day <= last:
        due = datetime.combine(day,time(9,25),SH)
        if trading_day(day) and local(start) <= due < local(end):
            rows.append(morning(store, day, end))
        day += timedelta(days=1)
    return {'days': rows, 'counts': dict(Counter(r['status'] for r in rows))}
