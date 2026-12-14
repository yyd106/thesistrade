"""Period-bounded diagnostics from compact attempt and job receipts."""
import json
import re
from collections import Counter

REUSE_DETAIL = '沿用未变化的研究结论'


# One classification for the daily digest, deterministic review and weekly report.
# Explicit renewals never represent a fresh research attempt. Legacy receipts with
# no run attribution, and unknown statuses, must not improve the failure rate.
_RECEIPT_KIND = """
    CASE WHEN source!='research_analysis' THEN 'attempt'
         WHEN status='OK' AND detail=? AND run_id IS NULL THEN 'renewed'
         WHEN detail=? THEN 'unclassified'
         WHEN trim(run_id)!='' AND status IN ('OK','FAILED') THEN 'attempt'
         ELSE 'unclassified' END"""


def research_receipts(store, start, end):
    """Return attempted analysis times for offline attribution, plus excluded totals."""
    rows = store.db.execute(f"""
        SELECT status,checked_at,{_RECEIPT_KIND} AS kind FROM data_attempts
        WHERE source='research_analysis' AND checked_at>=? AND checked_at<?""",
        (REUSE_DETAIL, REUSE_DETAIL, start, end))
    attempts, excluded = [], Counter()
    for status, stamp, kind in rows:
        if kind == 'attempt':
            attempts.append({'status': status, 'checked_at': stamp})
        else:
            excluded[kind] += 1
    return {'attempts': attempts, 'renewal_receipts': excluded['renewed'],
            'unclassified_research_receipts': excluded['unclassified']}


def activity(store, start, end):
    rows = store.db.execute(f"""
        SELECT source, status, {_RECEIPT_KIND} AS kind, count(*) AS n
        FROM data_attempts WHERE checked_at>=? AND checked_at<? GROUP BY source,status,kind
        ORDER BY source,status,kind""", (REUSE_DETAIL, REUSE_DETAIL, start, end))
    attempts, gaps, records = {}, {}, Counter()
    for source, status, kind, n in rows:
        if source in ('research_analysis', 'review_analysis'):
            if kind == 'attempt':
                attempts[f'{source}:{status}'] = n
            else:
                records[kind] += n
        else:
            group = gaps.setdefault(source, Counter())
            group[status] += n
    return {'attempts': attempts, 'renewal_receipts': records['renewed'],
            'unclassified_research_receipts': records['unclassified'],
            'sources_and_steps': {source: dict(counts) for source, counts in gaps.items()}}


def issuer_source_gaps(store,start,end):
    rows = store.db.execute("""SELECT source,symbol,status,count(*) AS n FROM data_attempts
        WHERE checked_at>=? AND checked_at<? AND source IN ('company_news_search','sec_company','us_quote_history','us_fx')
        AND status NOT IN ('OK','ACCEPTED','SKIPPED') GROUP BY source,symbol,status
        ORDER BY n DESC,source,symbol,status LIMIT 40""",(start,end))
    return [{'source':source,'symbol':symbol,'status':status,'count':n} for source,symbol,status,n in rows]


def manual_window_counts(store, start, end):
    """Enumerate scheduled instants and look up each primary key. A missing
    receipt is unknown; an old report cannot infer its deployment mode."""
    from datetime import timedelta
    from .calendar import local
    from .manual_windows import PREFIX, times, TRADING_TIMES
    from .storage import normalize_time
    day, last_day = local(start).date(), local(end).date()
    groups = {}
    while day <= last_day:
        windows = times(day)
        for hhmm in windows:
            stamp = normalize_time(f'{day.isoformat()}T{hhmm}:00+08:00')
            if not start <= stamp < end:continue
            label = ('交易日 ' if windows == TRADING_TIMES else '休市或日历未知 ') + hhmm
            counts = groups.setdefault(label,Counter())
            row = store.db.execute('SELECT status,finished_at FROM jobs WHERE id=?',(PREFIX+stamp,)).fetchone()
            if not row:
                outcome = 'NO_WINDOW_RECORD'
            elif not row['finished_at'] or row['finished_at']>=end:
                outcome = 'NO_DATED_COMPLETION_BY_CUTOFF'
            else:
                outcome = row['status']
            counts[outcome] += 1
        day += timedelta(days=1)
    return {label:dict(counts) for label,counts in groups.items()}


def research_inputs(store, start, end):
    # Job receipts carry the delta counters and exact plan IDs without reading full snapshots.
    rows = store.db.execute("""SELECT result_json FROM jobs
        WHERE kind IN ('cycle','repair','research') AND finished_at>=? AND finished_at<?
        ORDER BY finished_at,id""", (start, end))
    studies, unreadable_jobs = {}, 0
    for row in rows:
        try:
            result = json.loads(row[0])
        except (TypeError, ValueError):
            unreadable_jobs += 1
            continue
        items = result.get('studies', [result]) if isinstance(result, dict) else result
        if not isinstance(items, list):
            unreadable_jobs += 1
            continue
        for item in items:
            if isinstance(item, dict) and item.get('status') == 'SUCCEEDED' and isinstance(item.get('study_id'), str):
                studies[item['study_id']] = item
    delta, prompts = Counter(), Counter()
    for study_id, item in studies.items():
        learning = item.get('learning')
        if not isinstance(learning, dict):
            learning = {}
        counters = [learning.get(k) for k in ('new_chunks', 'new_documents', 'required_pending_chunks')]
        revisions = learning.get('revised_documents')
        if learning.get('mode') == 'DELTA' and all(type(n) is int and n >= 0 for n in counters) and isinstance(revisions, list):
            delta['with_document_delta' if any(counters) or revisions else 'no_document_delta'] += 1
        else:
            delta['other_or_unknown'] += 1
        row = store.db.execute("""
            SELECT symbol,json_extract(payload_json,'$.model.prompt_sha256'),
                   json_extract(payload_json,'$.model.actual_model'),json_extract(payload_json,'$.model.actual_effort'),
                   json_extract(payload_json,'$.build.build_id')
            FROM plans WHERE id=? AND study_id=? AND activated_at<?""", (item.get('plan_id'), study_id, end)).fetchone()
        if row and all(isinstance(field, str) and field for field in row) and re.fullmatch('[0-9a-f]{64}', row[1]):
            prompts[tuple(row)] += 1
    return {'successful_studies_in_finished_jobs': len(studies), 'document_delta': dict(delta),
            'known_prompt_identity': sum(prompts.values()), 'extra_studies_with_identical_prompt': sum(n-1 for n in prompts.values()),
            'unreadable_job_receipts': unreadable_jobs}


def execution_checks(store, start, end):
    rows = store.db.execute("""SELECT window_start,window_end,payload_json FROM reviews
        WHERE window_end>=? AND window_end<? AND ready_at<?
        ORDER BY window_start,window_end,revision DESC""", (start, end, end))
    windows, exceptions = set(), Counter()
    missing_checks = 0
    for window_start, window_end, payload in rows:
        key = (window_start, window_end)
        if key in windows:
            continue
        windows.add(key)
        try:
            review = json.loads(payload)
        except (TypeError, ValueError):
            review = None
        checks = review.get('consistency_checks') if isinstance(review, dict) else None
        if not isinstance(checks, list) or not checks:
            missing_checks += 1
            continue
        for check in checks:
            if not isinstance(check, dict):
                exceptions['UNKNOWN / UNKNOWN'] += 1
                continue
            if check.get('status') not in ('PASS', 'NOT_APPLICABLE'):
                exceptions[f"{check.get('check', 'UNKNOWN')} / {check.get('status', 'UNKNOWN')}"] += 1
    return {'review_windows': len(windows), 'without_checks': missing_checks, 'exceptions_by_check': dict(exceptions)}
