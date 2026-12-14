"""Display-only counters for the manual Mac window. No identifiers, evidence or errors."""
from datetime import datetime

from .cloud_runtime import put, value
from .manual_windows import PREFIX, checkpoint
from .sec_source import availability
from .storage import now, normalize_time

FEATURE = 'research_progress_v1'
STATE = 'display_research_progress'
STAGES = ('COLLECTING', 'A_RESEARCHED', 'A_PUBLISHED', 'US_INCOMPLETE_AFTER_A',
          'INCOMPLETE_RESEARCH', 'PORTFOLIO_PENDING', 'PORTFOLIO_DEFERRED', 'PUBLISH_PENDING',
          'PUBLISHED', 'LOCAL_DECISION', 'OFFLINE', 'MISSED', 'SCOPE_CHANGED', 'MODEL_BACKOFF')
STATUSES = ('PENDING', 'RUNNING', 'DONE', 'FAILED', 'DEFERRED', 'PARTIAL', 'INTERRUPTED', 'MISSED', 'SKIPPED_CATCHUP')
SEC = ('SEC_DISABLED', 'SEC_RESEARCH_NODE_ONLY', 'SEC_CONTACT_REQUIRED', 'READY')
TIMES = ('generated_at', 'scheduled_at', 'next_retry_at', 'ledger_at', 'cloud_ack_at', 'heartbeat_at')
COUNTS = ('documents', 'snapshots', 'supervision_pending', 'a_expected', 'us_expected',
          'a_plans', 'us_plans', 'us_gaps', 'source_checks', 'source_ok')


def validate(packet):
    if not isinstance(packet, dict) or set(packet) != set(TIMES + COUNTS + ('stage', 'status', 'sec', 'scheduler_enabled')):
        raise ValueError('研究进度摘要字段无效')
    for key in TIMES:
        stamp = packet[key]
        if stamp is None and key != 'generated_at':
            continue
        if not isinstance(stamp, str) or len(stamp) != 25 or normalize_time(stamp) != stamp:
            raise ValueError('研究进度摘要时间无效')
    for key in COUNTS:
        count = packet[key]
        if count is not None and (type(count) is not int or not 0 <= count <= 2**53 - 1):
            raise ValueError('研究进度摘要数字无效')
    for done, total in (('a_plans', 'a_expected'), ('us_plans', 'us_expected'),
                        ('source_ok', 'source_checks'), ('us_gaps', 'us_expected')):
        if packet[done] is not None and (packet[total] is None or packet[done] > packet[total]):
            raise ValueError('研究进度摘要覆盖数无效')
    if packet['scheduler_enabled'] is not None and type(packet['scheduler_enabled']) is not bool:
        raise ValueError('研究进度摘要调度状态无效')
    if (packet['stage'] not in (*STAGES, None) or packet['status'] not in (*STATUSES, None)
            or packet['sec'] not in SEC):
        raise ValueError('研究进度摘要状态无效')
    return packet


def collect(store, config, at):
    row = store.db.execute("""SELECT id,scheduled_at,status FROM jobs
        WHERE id LIKE ? AND scheduled_at<=? ORDER BY scheduled_at DESC,rowid DESC LIMIT 1""",
        (PREFIX + '%', at)).fetchone()
    state = checkpoint(store, row['id']) if row else {}
    heartbeat = store.db.execute("SELECT value FROM service_state WHERE key='heartbeat'").fetchone()
    packet = {'scheduler_enabled': config.get('scheduler_enabled'), 'heartbeat_at': heartbeat[0] if heartbeat else None,
              'generated_at': at, 'scheduled_at': row['scheduled_at'] if row else None,
              'status': row['status'] if row and row['status'] in STATUSES else None,
              'stage': state.get('stage') if state.get('stage') in STAGES else None,
              'next_retry_at': state.get('next_retry_at'), 'ledger_at': value(store, 'remote_ledger_at'),
              'cloud_ack_at': state.get('a_cloud_ack_at') or state.get('cloud_ack_at'), 'sec': availability(config),
              'documents': store.db.execute('SELECT count(*) FROM documents').fetchone()[0],
              'snapshots': store.db.execute('SELECT count(*) FROM snapshots').fetchone()[0],
              'supervision_pending': store.db.execute(
                  "SELECT count(*) FROM supervision_reviews WHERE status IN ('PENDING','DEFERRED')").fetchone()[0],
              'us_gaps': len(state['us_data_gaps']) if isinstance(state.get('us_data_gaps'), list) else None,
              'source_checks': None, 'source_ok': None}
    if state.get('batch_id'):
        total, ok = store.db.execute("SELECT count(*),sum(status='OK') FROM source_checks WHERE run_id=?",
                                     (state['batch_id'],)).fetchone()
        packet.update(source_checks=total, source_ok=ok)
    for market in ('A', 'US'):
        expected = state.get('expected', {}).get(market)
        plans = state.get('plans', {}).get(market)
        packet[market.lower() + '_expected'] = len(expected) if expected is not None else None
        packet[market.lower() + '_plans'] = (len(set(expected).intersection(plans))
                                             if expected is not None and plans is not None else None)
    for key in TIMES:
        if packet[key] is not None:
            packet[key] = normalize_time(packet[key])
    return validate(packet)


def receive(store, packet, at):
    validate(packet)
    if (datetime.fromisoformat(packet['generated_at']) - datetime.fromisoformat(at)).total_seconds() > 120:
        raise ValueError('研究进度摘要时间超前')
    previous = value(store, STATE)
    if not previous or previous['generated_at'] < packet['generated_at']:
        put(store, STATE, {**packet, 'received_at': at})
    return {'status': 'ACCEPTED', 'research_progress': packet['generated_at']}


def deliver(store, config, cancel_event=None):
    from .cloud_sync import remote_supports, request
    if (config.get('deployment_role') != 'research' or not config.get('manual_stock_scope')
            or not remote_supports(store, FEATURE)):
        return
    packet = collect(store, config, now())
    if cancel_event is not None and cancel_event.is_set():
        return
    receipt = request(config, '/api/sync/reviews', {'research_progress': packet})
    if receipt.get('status') != 'ACCEPTED' or receipt.get('research_progress') != packet['generated_at']:
        raise ValueError('云端未确认研究进度摘要')
    with store.db:
        put(store, 'research_progress_sync', {'at': now(), 'status': 'OK'})
