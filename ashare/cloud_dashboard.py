"""Cloud UI combines signed research summaries with authoritative live accounting."""
import json
from .storage import now
from .cloud_runtime import value,lease
from .calendar import phase,CALENDAR_VERSION


def add_strategy_times(store,result):
    targets = [(item, item['symbol']) for item in result.get('watchlist', [])]
    targets.extend((item, item['asset']) for item in result.get('observation', {}).get('items', []))
    missing = {symbol for _, symbol in targets}
    if not missing:
        return result
    times = {}
    # Sort only small keys rather than carrying all historical JSON through
    # SQLite's sorter. Keep the cursor open so lookups share its read snapshot.
    for rid, stamp in store.db.execute('SELECT rowid,created_at FROM portfolio_decisions ORDER BY created_at DESC,rowid DESC'):
        payload = store.db.execute('SELECT payload_json FROM portfolio_decisions WHERE rowid=?', (rid,)).fetchone()[0]
        for decision in json.loads(payload).get('decisions', []):
            symbol = decision['symbol']
            if symbol in missing:
                times[symbol] = stamp
                missing.remove(symbol)
        if not missing:
            break
    for item, symbol in targets:
        item['last_strategy_updated_at'] = times.get(symbol)
    return result


def stock_projection(store, config, at, watchlist, industry, positions, followups):
    """Keep the same live restrictions as the overview, without its other panels."""
    from .exposure import display_buy_gates
    result = {'at': at, 'watchlist': watchlist, 'industry': industry, 'portfolio': positions,
              'followups': followups or {'items': [], 'today_failures': [], 'owners': {}}}
    display_buy_gates(result, store, config, at)
    return add_strategy_times(store, result)


def status(store,config,*,stock_symbol=None):
    from . import __version__
    from .paper import account
    from .portfolio_risk import state
    from .investment_policy import public
    from .reporting import portfolio,trade_effects,next_runs
    from .portfolio_strategy import view
    from .global_market import latest
    from .global_paper import balance
    from .global_research import active_plan
    from .notices import open_for_display as open_notices
    from .withdrawals import status as withdrawal_status
    from .freshness_sync import cloud_view as freshness_view
    from .stock_scope import effective_config
    config = effective_config(store, config)
    at=now();a=account(store,at);a['risk']=state(store);a['investment_policy']=public(config)
    # value() already decodes a fresh JSON object per request.
    cache=value(store,'display',{})
    if not cache:
        # No public account setup is available before the signed migration completes.
        raise ValueError('等待本地研究端完成首次策略同步')
    # A section missing from a partial display update is re-sent by research within one publication.
    cache.setdefault('watchlist',[]);cache.setdefault('observation',{'items':[]});cache.setdefault('reviews',[])
    cache['observation'].setdefault('items',[])
    from .manual_windows import REST_TIMES, TRADING_TIMES
    # Display caches can precede a signed scope change. The effective configuration owns the list and times.
    if not cache.get('schedule') or cache['schedule'].get('manual_stock_scope') or config.get('manual_stock_scope'):
        cache['schedule']={'collection':config['collection_times'], 'slots':config['slot_times'],
                           'review':config['review_time'], 'execution_mode':config['slot_execution_mode']}
    if config.get('manual_stock_scope'):
        cache['schedule'].update(manual_stock_scope=True, collection=list(TRADING_TIMES),
                                 rest_collection=list(REST_TIMES), manual_us_stocks=config.get('manual_us_stocks', []))
    cache['fixed_watchlist']=config['watchlist']
    if config.get('manual_stock_scope'):
        # The saved display can precede the first scoped publication, or a list removal.
        from .stock_scope import a_share_symbols
        from .observation import view as observation_view
        allowed_cn = a_share_symbols(store,config,at)
        cache['watchlist']=[w for w in cache['watchlist'] if w['symbol'] in allowed_cn]
        if stock_symbol is None:
            incoming={w['asset']:w.get('company_news',[]) for w in cache['observation']['items']}
            cache['observation']=observation_view(store,at,config)
            for w in cache['observation']['items']:
                w['company_news']=incoming.get(w['asset'],[])
        cache['dynamic']={'enabled':False,'items':[],'recent_news':[],'fills':[],'global':{'items':[]},'state':{},'balance':{}}
        cache['industry']={}
    from .research_only import contains
    for member in (cache.get('industry') or {}).get('members',[]):
        member['research_only']=contains(store,config,member['symbol'])
    from .industry_presentation import current
    cache['industry']=current(cache.get('industry'),at,signed=value(store,'research_membership') or {},
        research_lease=lease(store,config,at),revoked=value(store,'invalidated_keys'),revoked_at=value(store,'invalidated_at'))
    if stock_symbol is not None:
        cache['watchlist']=[w for w in cache['watchlist'] if w['symbol']==stock_symbol]
    for w in cache['watchlist']:
        from .research_only import contains
        w['research_only']=contains(store,config,w['symbol'])
        w['quote']=store.latest_quote(w['symbol'],at)
        w['open_orders']=[{k:o[k] for k in ('id','side','qty','filled_qty','limit_cents','status','created_at')} for o in a['orders'] if o['symbol']==w['symbol'] and not o.get('origin')]
        row=store.latest_trade_check(w['symbol'],at)
        w['last_decision']=dict(row) if row else None
        if row:w['last_decision']['buy_blockers']=json.loads(row['payload_json']).get('input_buy_blockers',[])
        p=w.get('plan')
        if p:p['effective_status']='EXPIRED' if p['valid_until']<=at else p['status']
    if stock_symbol is not None:
        return stock_projection(store,config,at,cache['watchlist'],cache['industry'],
                                portfolio(store,config,a,at),cache.get('followups'))
    held=balance(store,at)['positions']
    for item in cache['observation']['items']:
        item['spot_quote']=latest(store,item['asset'],at);item['position']=held.get(item['asset'])
        if item['category']=='CN':
            from .dynamic_sources import latest_quote
            item['quote']=latest_quote(store,item['asset'],at)
        p=active_plan(store,item['asset'],at)
        item['trade_plan']={**p,'payload':json.loads(p['payload_json'])} if p else None
    # The independent display overlay compares generation times with both old
    # delivery paths. Keep legacy behavior until the new channel is present.
    if not value(store,'display_review_news'):
        cache['reviews']=value(store,'display_reviews',cache['reviews'])
    cache['supervision']=value(store,'display_supervision',cache.get('supervision',{'items':[]}))
    from .page_display import apply as apply_page_display
    apply_page_display(store,cache,config)
    from .review_presentation import refresh_accounting
    refresh_accounting(store, cache['reviews'])
    result={**cache,'version':__version__,'at':at,'mode':'paper','live_execution':False,'model_auth':'LOCAL_RESEARCH','deployment_role':'cloud',
      'research_progress':value(store,'display_research_progress') if config.get('manual_stock_scope') else None,
      'research_lease':lease(store,config,at),'scheduler_enabled':config['scheduler_enabled'],'calendar':CALENDAR_VERSION,'market_phase':phase(at),
      'account':a,'portfolio':portfolio(store,config,a,at),'trade_effects':trade_effects(store,config,at),'portfolio_strategy':view(store,config,at),
      'next_runs':[r for r in next_runs(config,at) if r['kind']=='slot'],'active_jobs':[dict(r) for r in store.db.execute("SELECT * FROM jobs WHERE status IN ('PENDING','RUNNING') ORDER BY scheduled_at")],
      'jobs':[dict(r) for r in store.db.execute('SELECT * FROM jobs ORDER BY scheduled_at DESC LIMIT 20')],
      'decisions':[dict(r) for r in store.db.execute('SELECT * FROM decisions WHERE EXISTS(SELECT 1 FROM paper_orders o WHERE o.decision_id=decisions.id) ORDER BY at DESC LIMIT 30')],
      'fills':[dict(r) for r in store.db.execute('SELECT * FROM paper_fills ORDER BY recorded_at DESC LIMIT 20')],
      'state':dict(store.db.execute('SELECT key,value FROM service_state')),'source_checks':[],'background_failures':[],'documents':None,'snapshots':None,
      'notices':open_notices(store),'withdrawals':withdrawal_status(store,config,at),
      'strategy_freshness':freshness_view(store,config,at)}
    result=add_strategy_times(store,result)
    # The signed display cache carries market_regime; a missing section yields MISSING (cap 10).
    from .trader_view import build
    from .paper import preview_buy
    from .exposure import view as exposure_view, display_buy_gates
    result['exposure']=exposure_view(store,config,at)
    display_buy_gates(result,store,config,at)
    result['trader_view']=build(result,config,buy_check=lambda p,q,t: preview_buy(store,config,p,q,t))
    return result
