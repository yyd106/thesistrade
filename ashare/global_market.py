"""Public read-only spot/US quotes. Native USD and FX observations are immutable."""
import json
import re
import urllib.request
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo
from urllib.parse import quote as escape
from .storage import now, normalize_time, digest
from .investment_policy import FIXED
from . import us_calendar

SCALE = 100_000_000  # indivisible ledger units per ounce, coin or share
MICRO = 1_000_000


def micros(value):
    d = Decimal(str(value))
    if not d.is_finite() or d <= 0:
        raise ValueError('无效价格或汇率')
    return int((d*MICRO).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def notional(qty, price, fx):
    return (qty*price*fx*100 + SCALE*MICRO*MICRO//2)//(SCALE*MICRO*MICRO)


def quantity_step(symbol):
    return SCALE if symbol.startswith('US:') else 10_000


def quantity_for_notional(symbol, cents, price, fx):
    """Whole US shares / spot steps within a CNY budget, in ledger units."""
    step = quantity_step(symbol)
    return max(0, cents*SCALE*MICRO*MICRO//(price*fx*100)//step*step)


def stamp(unix):
    return normalize_time(datetime.fromtimestamp(unix, timezone.utc).isoformat())


def get_json(url):
    # URLs constructed exclusively from fixed hosts and validated ticker identifiers.
    req = urllib.request.Request(url, headers={'User-Agent': 'ThesisTrade/0.12 public-research', 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError('行情响应超出上限')
    return json.loads(raw)


def chart(symbol, fetch=get_json, history=False):
    if not re.fullmatch(r'[A-Z0-9.^=-]{1,15}', symbol):
        raise ValueError('无效行情标识')
    data = fetch('https://query1.finance.yahoo.com/v8/finance/chart/'+escape(symbol, safe='')+'?interval=1d&range='+('3mo' if history else '5d'))
    data = data['chart']['result'][0]
    if data['meta']['symbol'] != symbol:
        raise ValueError('行情标识不匹配')
    return data


def session_open(symbol, at, payload):
    t = datetime.fromisoformat(normalize_time(at))
    if symbol in ('BTC', 'ETH'):
        return True
    if symbol in ('GOLD', 'SILVER'):
        ny = t.astimezone(ZoneInfo('America/New_York'))
        # Conservative weekday window with a daily metals maintenance break.
        return ny.weekday() < 5 and not 17 <= ny.hour < 18
    if symbol.startswith('US:'):
        period = payload.get('session') or {}
        return period.get('start', 10**20) <= t.timestamp() < period.get('end', 0)
    return False


# Buys need a current CNY rate. Sells (exits and stops) accept the last rate for up to four days,
# because the FX market is closed at weekends while BTC/ETH still trade and must stay protected.
FX_BUY_MAX_AGE = 3600
FX_SELL_MAX_AGE = 4 * 86400


def fresh(q, at, max_age=90, fx_max_age=FX_BUY_MAX_AGE):
    if not q:
        return False
    t = datetime.fromisoformat(normalize_time(at))
    return (q['first_seen_at'] <= normalize_time(at)
            and 0 <= (t-datetime.fromisoformat(q['observed_at'])).total_seconds() <= max_age
            and 0 <= (t-datetime.fromisoformat(q['fx_at'])).total_seconds() <= fx_max_age)


def us_valuation_ready(q, at):
    """Use today's NYSE clock, never the session attached to a prior quote."""
    if not q or q['price_micros'] <= 0 or q['fx_micros'] <= 0:
        return False
    try:
        current = us_calendar.eastern(at)
        observed = us_calendar.eastern(q['observed_at'])
        bounds = us_calendar.session_bounds(current.date())
        if bounds and bounds[0] <= current < bounds[1]:
            return observed >= bounds[0] and fresh(q, at)
        close = us_calendar.prior_close(current)
        # regularMarketTime may be stamped a few seconds after the closing print.
        return (close <= observed <= close + timedelta(seconds=90)
                and us_calendar.eastern(q['fx_at']) >= close - timedelta(seconds=FX_BUY_MAX_AGE)
                and fresh(q, at, max_age=FX_SELL_MAX_AGE, fx_max_age=FX_SELL_MAX_AGE))
    except (ValueError, TypeError, KeyError):
        return False


def history_problem(bars, at, *, minimum=20):
    """Check chronological, contiguous, completed US sessions before any reuse."""
    if not isinstance(bars, list) or len(bars) < minimum:
        return '美股完整日线样本不足'
    try:
        expected = us_calendar.prior_close(at)
        for index, bar in enumerate(reversed(bars)):
            if type(bar['price_micros']) is not int or bar['price_micros'] <= 0:
                return '美股日线缺少有效收盘价'
            day = expected.date().isoformat()
            if bar['date'] != day:
                return ('美股最后完整交易日应为' + day if index == 0 else
                        '美股日线日期重复、乱序或存在缺口（应有' + day + '，需核对停牌）')
            if index + 1 < len(bars):
                expected = us_calendar.prior_close(expected - timedelta(seconds=1))
    except (ValueError, TypeError, KeyError):
        return '美股日线格式或交易日历无法核验'
    return None


def _us_daily(raw, session, current, observed, market_date):
    """Keep valid spot prices independent of missing or malformed history."""
    bars = []
    try:
        bounds = us_calendar.session_bounds(market_date)
        # Ignore the in-progress bar. For a same-day completed session require
        # both the independent NYSE close and the provider's regular close.
        completed = (bounds and session.get('end') == bounds[1].timestamp()
                     and current >= bounds[1] and datetime.fromisoformat(observed) >= bounds[1])
        timestamps = raw.get('timestamp') or []
        closes = raw['indicators']['quote'][0].get('close') or []
        if len(timestamps) != len(closes):
            return [], '美股日线日期和收盘价数量不一致'
        for ts, close in zip(timestamps, closes):
            day = datetime.fromtimestamp(ts, us_calendar.NY).date().isoformat()
            if day > market_date:
                return [], '美股日线包含未来日期'
            if day == market_date and not completed:
                continue
            if not close:
                return [], '美股日线缺少收盘价，需核对停牌'
            bars.append({'date': day, 'price_micros': micros(close)})
    except (ValueError, KeyError, TypeError, IndexError, OverflowError, OSError, ArithmeticError):
        return [], '美股日线格式或交易日历无法核验'
    # Detect duplicates or disorder before any sorting, truncation or merge.
    return bars, history_problem(bars, current, minimum=1)


def fx_age(q, at):
    return (datetime.fromisoformat(normalize_time(at))-datetime.fromisoformat(q['fx_at'])).total_seconds() if q else None


def latest(store, symbol, at):
    r = store.db.execute('SELECT * FROM global_quotes WHERE symbol=? AND observed_at<=? AND first_seen_at<=? ORDER BY observed_at DESC,first_seen_at DESC LIMIT 1', (symbol, at, at)).fetchone()
    return dict(r) if r else None


def targets(store, config, at):
    from . import stock_scope
    config = stock_scope.effective_config(store, config)
    if stock_scope.enabled(config):
        stock_scope.us_symbols(config)
        selected = {r['symbol']: {'asset': r['symbol'], 'name': r['name'], 'category': 'US', 'kind': 'STOCK',
                                  'links': [], 'manual': True} for r in config.get('manual_us_stocks', [])}
        for row in store.db.execute("SELECT symbol FROM global_lots WHERE qty>0 UNION SELECT symbol FROM global_orders WHERE status IN ('OPEN','PARTIAL','UNKNOWN')"):
            selected.setdefault(row[0], {'asset': row[0], 'name': row[0], 'protected': True, 'links': []})
        return selected
    if config.get('deployment_role')=='cloud':
        from .cloud_runtime import contract
        selected={}
        for row in store.db.execute("SELECT key FROM cloud_contracts WHERE key LIKE 'global:%'"):
            c=contract(store,row[0])
            if c.get('item'):selected[c['symbol']]=c['item']
        for r in store.db.execute("SELECT symbol FROM global_lots WHERE qty>0 UNION SELECT symbol FROM global_orders WHERE status IN ('OPEN','PARTIAL','UNKNOWN')"):
            selected.setdefault(r[0],{'asset':r[0],'name':r[0],'protected':True,'links':[]})
        return selected
    from .observation import all_items
    from .observation_pool import allocate
    items = allocate(store, all_items(store, at), at, config)['items']
    selected = {i['asset']: i for i in items if i['asset'] in FIXED or i['category'] == 'US' and i['kind'] == 'STOCK'}
    for r in store.db.execute("SELECT symbol FROM global_lots WHERE qty>0 UNION SELECT symbol FROM global_orders WHERE status IN ('OPEN','PARTIAL','UNKNOWN')"):
        selected.setdefault(r[0], {'asset': r[0], 'name': r[0], 'protected': True, 'links': []})
    return selected


def refresh(store, symbols, at=None, fetch=get_json, history=False, *, listed_adrs=()):
    """Network workers never share a SQLite connection; write only after joining."""
    symbols = tuple(symbols)
    at = normalize_time(at or now())
    fx = None
    fx_error = None
    try:
        data = chart('CNY=X', fetch)
        if data['meta'].get('currency') != 'CNY':
            raise ValueError('人民币汇率单位错误')
        fx = {'micros': micros(data['meta']['regularMarketPrice']), 'at': stamp(data['meta']['regularMarketTime'])}
    except Exception as exc:
        # Never invent a rate or relabel an old one with the fetch time. Reuse the last observed rate
        # with its own timestamp, so prices keep updating; buys still require a current rate.
        last = store.db.execute('SELECT fx_micros,fx_at FROM global_quotes WHERE fx_at<=? ORDER BY fx_at DESC LIMIT 1', (at,)).fetchone()
        if not last:
            return {'status': 'DEFERRED', 'error': '汇率不可用：'+str(exc)[:180], 'updated': 0}
        fx = {'micros': last['fx_micros'], 'at': last['fx_at']}
        fx_error = '汇率刷新失败，沿用最近一次汇率（'+last['fx_at']+'）：'+str(exc)[:120]

    # A current quote is still required each time. Limit repeated long-history
    # downloads for manual US stocks to one confirmed baseline per New York date.
    ny = ZoneInfo('America/New_York')
    current = datetime.fromisoformat(at)
    market_date = current.astimezone(ny).date().isoformat()
    short_history = set()
    if history:
        for symbol in set(listed_adrs).intersection(symbols):
            row = store.db.execute('SELECT payload_json FROM global_market WHERE symbol=?',(symbol,)).fetchone()
            prior = json.loads(row[0]) if row else {}
            if (prior.get('full_history_date') == market_date and prior.get('history_status') == 'OK'
                    and prior.get('history_last_session') and len(prior.get('bars', [])) >= 20):
                short_history.add(symbol)

    def read(symbol):
        try:
            bars = []
            history_issue = None
            if symbol in ('GOLD', 'SILVER'):
                url = 'https://api.gold-api.com/price/'+FIXED[symbol]['provider_symbol']
                raw = fetch(url)
                if raw['symbol'] != FIXED[symbol]['provider_symbol'] or raw.get('currency', 'USD') != 'USD':
                    raise ValueError('现货单位或标识不匹配')
                price, observed, provider, session = micros(raw['price']), normalize_time(raw['updatedAt']), url, {}
            elif symbol in ('BTC', 'ETH'):
                url = 'https://api.exchange.coinbase.com/products/'+FIXED[symbol]['provider_symbol']
                raw = fetch(url+'/ticker')
                price, observed, provider, session = micros(raw['price']), normalize_time(raw['time']), url+'/ticker', {}
                if history:
                    for row in fetch(url+'/candles?granularity=86400'):
                        if row[0]+86400 <= datetime.fromisoformat(at).timestamp():
                            bars.append({'date': stamp(row[0])[:10], 'price_micros': micros(row[4])})
            elif symbol.startswith('US:'):
                from .stock_scope import provider_ticker
                ticker = provider_ticker(symbol) if symbol in listed_adrs else symbol[3:]
                raw = chart(ticker, fetch, history and symbol not in short_history)
                meta = raw['meta']
                us_listed_adr = (symbol in listed_adrs and meta.get('instrumentType') == 'ADR'
                                 and meta.get('exchangeName') in ('NYQ','ASE','NMS','NGM','NCM'))
                if meta.get('currency') != 'USD' or not (meta.get('instrumentType') == 'EQUITY' or us_listed_adr):
                    raise ValueError('仅接入美元普通股，不接杠杆产品/衍生品')
                price, observed, provider = micros(meta['regularMarketPrice']), stamp(meta['regularMarketTime']), 'Yahoo Finance chart'
                session = meta.get('currentTradingPeriod', {}).get('regular', {})
                if history:
                    bars, history_issue = _us_daily(raw, session, current, observed, market_date)
            else:
                raise ValueError('资产不在现货模拟范围')
            if observed > at or fx['at'] > at:
                # at may precede network response; caller normally uses observation receipt as cutoff.
                receipt = normalize_time(now())
                if observed > receipt or fx['at'] > receipt:
                    raise ValueError('提供方报价时间在未来')
            return symbol, {'price_micros': price, 'observed_at': observed, 'fx_micros': fx['micros'], 'fx_at': fx['at'],
                            'provider': provider, 'currency': 'USD', 'session': session,
                            **({'history_issue': history_issue} if history_issue else {}),
                            'bars': sorted(bars, key=lambda b: b['date'])[-60:]}, raw, None
        except Exception as exc:
            return symbol, None, None, str(exc)[:200]

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='spot-data') as pool:
        results = list(pool.map(read, symbols))
    updated = 0
    history_errors = {}
    for symbol, data, raw, error in results:
        receipt = normalize_time(now())
        old = store.db.execute('SELECT payload_json FROM global_market WHERE symbol=?', (symbol,)).fetchone()
        previous = json.loads(old[0]) if old else {}
        if data:
            if symbol.startswith('US:'):
                if history:
                    if symbol in short_history and not data.get('history_issue'):
                        by_date = {b['date']: b for b in previous.get('bars', [])}
                        by_date.update({b['date']: b for b in data['bars']})
                        data['bars'] = [by_date[d] for d in sorted(by_date)[-60:]]
                    issue = data.get('history_issue') or history_problem(data['bars'], at)
                    data['history_status'] = 'MISSING' if issue else 'OK'
                    # full_history_date is only the download throttle, never a price date.
                    data['history_requested_on'] = market_date
                    data['history_last_session'] = data['bars'][-1]['date'] if data['bars'] else None
                    data['full_history_date'] = None if issue else market_date
                    if issue:
                        history_errors[symbol] = data['history_issue'] = issue
                        if previous.get('bars'):
                            data['bars'] = previous['bars']
                else:
                    for key in ('history_status', 'history_issue', 'history_requested_on',
                                'history_last_session', 'full_history_date'):
                        if key in previous:
                            data[key] = previous[key]
            if not history or not data['bars']:
                data['bars'] = previous.get('bars', [])
            if symbol in ('GOLD', 'SILVER'):
                # Local daily last observations, never marketed as exchange closes.
                daily = {r['observed_at'][:10]: {'date': r['observed_at'][:10], 'price_micros': r['price_micros']}
                         for r in store.db.execute('SELECT observed_at,price_micros FROM global_quotes WHERE symbol=? AND observed_at<? ORDER BY observed_at', (symbol, at[:10]))}
                data['bars'] = sorted(daily.values(), key=lambda b: b['date'])[-60:]
                data['history_basis'] = '本地每日最后现货样本；非交易所日线'
            payload = {**data, 'status': 'OK', 'error': None}
            qid = digest(json.dumps([symbol, data['observed_at'], data['price_micros'], fx]))[:24]
            quote_data = {k:v for k,v in data.items() if k not in ('bars', 'full_history_date') and not k.startswith('history_')} if symbol in listed_adrs else data
            if symbol not in listed_adrs or not store.db.execute('SELECT 1 FROM global_quotes WHERE id=?',(qid,)).fetchone():
                path = store.raw(json.dumps(raw, ensure_ascii=False).encode(), '.json')
                with store.db:
                    store.db.execute('INSERT OR IGNORE INTO global_quotes VALUES(?,?,?,?,?,?,?,?)',
                                     (qid, symbol, data['observed_at'], receipt, data['price_micros'], data['fx_micros'], data['fx_at'], json.dumps({**quote_data, 'raw_path': str(path)})))
            updated += 1
        else:
            payload = {**previous, 'status': 'FAILED', 'error': error}
        with store.db:
            store.db.execute('INSERT OR REPLACE INTO global_market VALUES(?,?,?)', (symbol, receipt, json.dumps(payload, ensure_ascii=False)))
    return {'status': 'SUCCEEDED' if updated == len(results) and not fx_error and not history_errors else 'PARTIAL',
            'updated': updated, 'errors': {s: error for s, _, _, error in results if error}, 'fx_error': fx_error,
            **({'history_errors': history_errors} if history_errors else {})}
