"""One durable research and publication operation per Beijing research window."""
import json
from datetime import timedelta

from .calendar import local, trading_day
from .model import ModelRouteUnavailable
from .storage import now, normalize_time


PREFIX = 'cycle:manual-stocks:'
TRADING_TIMES = ('08:00', '12:00', '20:00')
REST_TIMES = ('20:00',)
WINDOW_COMMANDS = {'collect','cycle','research','repair','global_research','industry_research','dynamic_cycle','portfolio_strategy'}


class WindowEnded(RuntimeError):
    """Stop work without invalidating stocks already completed in the batch."""


def invalidate_expired(store, state, at):
    # A committed decision always retries by the same id. Only uncommitted
    # references can be replaced, including US work after the morning A receipt.
    from .us_calendar import covers_session
    markets = ('US',) if state.get('decision_id') else ('A', 'US')
    for market in markets:
        table, start = ('plans', 'activated_at') if market == 'A' else ('global_plans', 'created_at')
        for symbol, pid in list(state['plans'][market].items()):
            if symbol in state['research_only']:
                continue
            row = store.db.execute(f"""SELECT valid_until,payload_json FROM {table}
                WHERE id=? AND symbol=? AND status='ACTIVE' AND {start}<=? AND valid_until>?""",
                (pid, symbol, at, at)).fetchone()
            if row and (market == 'A' or json.loads(row['payload_json']).get('kind') != 'PAPER_TRADE'
                        or covers_session(at, row['valid_until'])):
                continue
            del state['plans'][market][symbol]
            for name in (('us_rechecked_at','us_outcomes') if market=='US' else ('a_batches',)):
                state.setdefault(name, {}).pop(symbol, None)


def times(day):
    return TRADING_TIMES if trading_day(day) is True else REST_TIMES


def can_start(scheduled, at):
    stamp, current = local(scheduled), local(at)
    if stamp.second or stamp.microsecond or current.date() != stamp.date() or current < stamp:
        return False
    window = stamp.strftime('%H:%M')
    end = {'08:00': '09:25', '12:00': '13:00', '20:00': '24:00'}
    return window in times(stamp.date()) and current.strftime('%H:%M') < end[window]


def request(store, config, at, *, observe_only=False):
    """Operator controls reuse the scheduled identity or show the next window."""
    from .scheduler import enqueue
    current = local(at)
    for day in (current.date(), current.date()+timedelta(days=1)):
        for hhmm in times(day):
            stamp = normalize_time(day.isoformat()+'T'+hhmm+':00+08:00')
            if not can_start(stamp,at) and local(stamp) <= current:
                continue
            jid = PREFIX+stamp
            row = store.db.execute('SELECT status FROM jobs WHERE id=?',(jid,)).fetchone()
            if row:
                return {'status':row[0], 'job_id':jid, 'scheduled_at':stamp, 'reused':True,
                        'message':'本窗口已有研究任务，状态为 '+row[0]+'。'}
            if observe_only or local(stamp)>current or not config.get('scheduler_enabled'):
                label = '调度已关闭。' if not config.get('scheduler_enabled') else ''
                return {'status':'WINDOW_INFO','job_id':None,'scheduled_at':stamp,
                        'message':label+'全名单研究窗口为北京时间 '+local(stamp).strftime('%m-%d %H:%M')+'。'}
            enqueue(store,'cycle',stamp,jid)
            return {'status':'QUEUED','job_id':jid,'scheduled_at':stamp,'reused':False}
    raise RuntimeError('未找到下一个研究窗口')


def checkpoint(store, key):
    row = store.db.execute('SELECT payload_json FROM job_inputs WHERE job_id=?', (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def save(store, key, state):
    store.db.execute('INSERT INTO job_inputs VALUES(?,?) ON CONFLICT(job_id) DO UPDATE SET payload_json=excluded.payload_json',
                     (key, json.dumps(state, ensure_ascii=False)))


def acknowledged_at(store, decision_id):
    from .cloud_runtime import value
    from .morning_readiness import receipt_time
    ack = value(store, 'last_upload') or {}
    receipt = ack.get('result') or {}
    if (ack.get('bundle_id') == decision_id and receipt.get('bundle_id') == decision_id
            and receipt.get('status') in ('ACCEPTED', 'ALREADY_RECEIVED')):
        return ack.get('at')
    row = store.db.execute('SELECT created_at FROM portfolio_decisions WHERE id=?', (decision_id,)).fetchone()
    if row:
        return receipt_time(store, decision_id, row[0], {}, local_ack_only=True)[0]
    return None


def bind_decision(store, key, decision_id, decisions, completed):
    """Called in the same transaction that activates the portfolio decision."""
    state = checkpoint(store, key)
    if state.get('scheduled_at') and not can_start(state['scheduled_at'], completed):
        raise WindowEnded('组合生成时研究窗口已过')
    sources = {(d['route'],d['symbol']): d for d in decisions}
    for market, route in (('A','watchlist'),('US','global')):
        for symbol in state['expected'][market]:
            if symbol in state['research_only']:
                continue
            row = sources.get((route,symbol)) or {}
            if market == 'US' and state.get('a_priority'):
                if row.get('action') not in ('PAUSE','HOLD','REDUCE','EXIT') or row.get('can_increase') is not False:
                    raise ValueError('晨间美股不得新增买入：'+symbol)
                continue
            if market == 'US' and (row.get('can_increase') or row.get('action') == 'ALLOW'):
                from .us_calendar import covers_session
                if not covers_session(completed, row.get('source_valid_until')):
                    raise ValueError('美股交易研究未覆盖执行时间：' + symbol)
            if (row.get('source_id') != state['plans'][market].get(symbol)
                    or (row.get('source_valid_until') or '') <= completed):
                raise ValueError('组合未引用本窗口的有效研究：' + symbol)
    state.update(stage='PUBLISH_PENDING', decision_id=decision_id)
    if state.get('a_priority'):
        state['a_decision_id'] = decision_id
    save(store, key, state)


def recover_pending(store, at, *, scheduler_enabled=True):
    """Keep settlement, risk and reviews separate from previous research queues."""
    kinds = ('cycle', 'research', 'collect', 'repair', 'global_research', 'industry_research', 'dynamic_cycle', 'portfolio_strategy')
    placeholders = ','.join('?' for _ in kinds)
    today = local(at)
    slots = []
    for hhmm in times(today.date()):
        hour,minute = map(int,hhmm.split(':'))
        timestamp = today.replace(hour=hour,minute=minute,second=0,microsecond=0)
        slots.append(PREFIX+normalize_time(timestamp.isoformat()))
    with store.db:
        store.db.execute(f"""UPDATE jobs SET status='SKIPPED_CATCHUP',finished_at=?,error='已转入手工名单研究窗口'
            WHERE status='PENDING' AND kind IN ({placeholders})
            AND (kind!='cycle' OR id != ? || scheduled_at)""", (at,*kinds,PREFIX))
        # This range only visits waiting windows; terminal jobs are never replayed.
        rows = store.db.execute("""SELECT id,scheduled_at FROM jobs WHERE kind='cycle' AND status='PENDING'
            AND id=? || scheduled_at""", (PREFIX,)).fetchall()
        for row in rows:
            if local(row['scheduled_at']) <= today and not can_start(row['scheduled_at'],at):
                store.db.execute("UPDATE jobs SET status='MISSED',finished_at=?,error='研究窗口已过' WHERE id=? AND status='PENDING'", (at,row['id']))
        if not scheduler_enabled:
            return
        slot_keys = ','.join('?' for _ in slots)
        retries = store.db.execute(f"""SELECT id,status,scheduled_at,attempts,finished_at FROM jobs
            WHERE id IN ({slot_keys}) AND status IN ('INTERRUPTED','DEFERRED') AND attempts<12""", slots).fetchall()
        for row in retries:
            if not can_start(row['scheduled_at'],at):
                continue
            state = checkpoint(store,row['id'])
            if row['attempts'] - state.get('routing_failures', 0) >= 3:
                continue
            stage = state.get('stage')
            if stage == 'MODEL_BACKOFF' and today < local(state['next_retry_at']):
                continue
            if row['status']=='DEFERRED' and stage in ('SCOPE_CHANGED','MISSED'):
                continue
            retry_at = local(row['finished_at']) + timedelta(minutes=2) if row['finished_at'] else today
            if today >= retry_at:
                store.db.execute("UPDATE jobs SET status='PENDING',error=NULL WHERE id=? AND status IN ('INTERRUPTED','DEFERRED')", (row['id'],))



def run(store, config, key, research_stock):
    from . import cloud_sync, global_research, portfolio_strategy, stock_scope
    from .cloud_protocol import role
    from .connectivity import Offline
    from .research import collect_batch
    from .workflow import task_lock
    stamp = key[len(PREFIX):]
    state = checkpoint(store, key)
    expected = {'A': sorted(stock_scope.a_share_symbols(store,config)), 'US': sorted(stock_scope.us_symbols(config))}
    if not state:
        from .research_only import symbols as research_only_symbols
        state = {'scheduled_at': stamp, 'started_at':now(), 'expected': expected, 'plans': {'A': {}, 'US': {}},
                 'stage': 'COLLECTING', 'decision_id': None, 'studies': [],
                 'research_only': sorted(research_only_symbols(store,config)), 'a_batches':{}, 'us_rechecked_at':{}, 'us_outcomes':{},
                 'company_news_enabled': config.get('external_news_enabled',True),
                 'a_priority': local(stamp).strftime('%H:%M') == TRADING_TIMES[0], 'us_stage':'PENDING'}
    def persist(stage):
        state['stage'] = stage
        with store.db:
            save(store, key, state)
    def result(status):
        return {'status': status, 'batch_id': state.get('batch_id'), 'studies': state['studies'],
                'manual_window': {k:v for k,v in state.items() if k != 'studies'}}
    def require_window():
        if not can_start(stamp, now()):
            raise WindowEnded('研究窗口已过')

    def pause_model():
        count = state.get('routing_failures', 0) + 1
        retry = local(now()) + timedelta(minutes=(2, 4, 8, 15)[min(count-1, 3)])
        state.update(routing_failures=count, next_retry_at=normalize_time(retry.isoformat()))
        persist('MODEL_BACKOFF' if can_start(stamp, retry) and count < 12 else 'MISSED')
        return result('DEFERRED')

    def research_us():
        require_window()
        remaining = set(expected['US'])-state['plans']['US'].keys()
        if remaining:
            # The initial A-share collection intentionally omitted US news on morning runs.
            if state['a_priority'] and config.get('external_news_enabled',True) and not state.get('us_news_checked_at'):
                from .external_news import collect_company_news
                collect_company_news(store,state['batch_id'],config,market='US')
                state['us_news_checked_at'] = now()
            try:
                with task_lock(store.root,'global_research'):
                    require_window()
                    us = global_research.run(store, config, only_symbols=remaining,
                                             window_open=lambda: can_start(stamp, now()))
            except Exception as exc:
                store.record_attempt('us_research_batch','MARKET','FAILED',type(exc).__name__,at=now())
                raise
            for item in us.get('plans',[]):
                symbol = item['symbol']
                if symbol in remaining and item['status'] in ('SUCCEEDED','REUSED','NOT_NEEDED') and item.get('plan_id'):
                    state['plans']['US'][symbol] = item['plan_id']
                    state['us_rechecked_at'][symbol] = now()
                    original = store.db.execute("SELECT json_extract(payload_json,'$.model_status') FROM global_plans WHERE id=?",(item['plan_id'],)).fetchone()
                    state['us_outcomes'][symbol] = (original[0] if original else None) or item['status']
            require_window()
            if us.get('failure_code') == ModelRouteUnavailable.code:
                state['us_stage'] = 'INCOMPLETE'
                raise ModelRouteUnavailable()
        complete = set(state['plans']['US'])==set(expected['US'])
        gaps = [s for s, outcome in state['us_outcomes'].items() if outcome in ('NOT_NEEDED','DEFERRED')]
        state['us_data_gaps'] = sorted(gaps)
        state['us_stage'] = 'INCOMPLETE' if not complete else 'COMPLETE_WITH_GAPS' if gaps else 'COMPLETE'
        return complete
    if state['stage'] in ('PUBLISHED','LOCAL_DECISION'):
        return result('PARTIAL' if state.get('us_data_gaps') else 'SUCCEEDED')
    if state['expected'] != expected:
        persist('SCOPE_CHANGED')
        return result('DEFERRED')
    if state.get('decision_id') and state['stage']=='PUBLISH_PENDING':
        # Rebuild only after an explicit stale-ledger rejection. An ambiguous transport
        # failure retries the exact same decision through the idempotent cloud protocol.
        prior = store.db.execute('SELECT status FROM cloud_outbox WHERE id=?',(state['decision_id'],)).fetchone()
        if prior and prior[0]=='STALE':
            state.setdefault('rejected_decisions',[]).append(state['decision_id'])
            state['decision_id'] = None
            persist('PORTFOLIO_DEFERRED')
    if state['stage'] == 'MODEL_BACKOFF' and local(now()) < local(state['next_retry_at']):
        return result('DEFERRED')
    state.pop('next_retry_at', None)
    if not state.get('decision_id') or (state['a_priority'] and state.get('cloud_ack_at')):
        invalidate_expired(store, state, now())
    if not state.get('decision_id'):
        if not can_start(stamp, now()):
            persist('MISSED')
            return result('DEFERRED')
        try:
            if set(state['plans']['A']) != set(expected['A']) or 'batch_id' not in state:
                state['collection_attempt'] = state.get('collection_attempt',0) + 1
                batch_key = key + ':collect:' + str(state['collection_attempt'])
                persist('COLLECTING')
                def ready(symbol):
                    if symbol not in expected['A'] or symbol in state['plans']['A']:
                        return
                    require_window()
                    batch = store.db.execute('SELECT id FROM runs WHERE job_key=?', (batch_key,)).fetchone()[0]
                    with task_lock(store.root,'research-'+symbol):
                        item = research_stock(symbol,batch)
                    state['studies'].append({**item,'symbol':symbol})
                    if item.get('status') in ('SUCCEEDED','REUSED') and item.get('plan_id'):
                        state['plans']['A'][symbol] = item['plan_id']
                        state['a_batches'][symbol] = batch
                    persist('COLLECTING')
                    if item.get('failure_code') == ModelRouteUnavailable.code:
                        raise ModelRouteUnavailable()
                    require_window()
                batch_config = {**config, '_manual_completed_symbols': sorted(state['plans']['A'])}
                if state['a_priority']:
                    batch_config['_manual_news_market'] = 'A'
                batch = collect_batch(store,batch_config,batch_key,ready)
                state.update(batch_id=batch['batch_id'], collection_status=batch['status'])
                persist('A_RESEARCHED')
            try:
                require_window()
                us_complete = state['a_priority'] or research_us()
            except (WindowEnded, ModelRouteUnavailable):
                raise
            except Exception as exc:
                state.update(us_stage='INCOMPLETE',us_error=type(exc).__name__)
                us_complete = False
            if set(state['plans']['A']) != set(expected['A']) or not us_complete:
                persist('INCOMPLETE_RESEARCH')
                return result('DEFERRED')
            persist('PORTFOLIO_PENDING')
            if role(config)=='research':
                try:
                    with task_lock(store.root,'cloud-sync',wait_seconds=50):
                        cloud_sync.pull(store,config)
                except Exception as exc:
                    state['sync_error'] = type(exc).__name__
                    persist('OFFLINE')
                    return result('DEFERRED')
            try:
                with task_lock(store.root,'portfolio_strategy'):
                    require_window()
                    portfolio_strategy.run(store,config,window_key=key)
            except (WindowEnded, ModelRouteUnavailable):
                raise
            except Exception as exc:
                store.record_attempt('manual_window_portfolio','MARKET','FAILED',type(exc).__name__,at=now())
            # The transaction may have committed even if a later audit-file write failed.
            state = checkpoint(store,key)
            if not state.get('decision_id'):
                persist('PORTFOLIO_DEFERRED' if can_start(stamp, now()) else 'MISSED')
                return result('DEFERRED')
        except ModelRouteUnavailable:
            return pause_model()
        except WindowEnded:
            persist('MISSED')
            return result('DEFERRED')
        except Offline:
            persist('OFFLINE')
            return result('DEFERRED')
    if role(config)=='research' and not state.get('cloud_ack_at'):
        try:
            with task_lock(store.root,'cloud-sync',wait_seconds=50):
                accepted = acknowledged_at(store,state['decision_id'])
                if not accepted:
                    prior = store.db.execute('SELECT status FROM cloud_outbox WHERE id=?',(state['decision_id'],)).fetchone()
                    if not prior:
                        cloud_sync.queue_publication(store,config,state['decision_id'])
                    cloud_sync.flush(store,config)
                    accepted = acknowledged_at(store,state['decision_id'])
            if not accepted:
                persist('PUBLISH_PENDING')
                return result('DEFERRED')
            state['cloud_ack_at'] = accepted
            if state['a_priority']:
                state['a_cloud_ack_at'] = accepted
            persist('A_PUBLISHED' if state['a_priority'] else 'PUBLISHED')
        except Exception as exc:
            state['publish_error'] = type(exc).__name__
            persist('PUBLISH_PENDING')
            return result('DEFERRED')
    if state['a_priority']:
        try:
            complete = research_us()
        except ModelRouteUnavailable:
            return pause_model()
        except WindowEnded:
            persist('US_INCOMPLETE_AFTER_A')
            return result('DEFERRED')
        except Exception as exc:
            state.update(us_stage='INCOMPLETE',us_error=type(exc).__name__)
            complete = False
        if not complete:
            persist('US_INCOMPLETE_AFTER_A')
            return result('DEFERRED')
    persist('PUBLISHED' if role(config)=='research' else 'LOCAL_DECISION')
    return result('PARTIAL' if state.get('us_data_gaps') else 'SUCCEEDED')
