"""Daily-price evidence kept separately from usable pairs and research inputs."""
import json
import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from . import calendar
from .storage import digest, now


def keep(store, run_id, symbol, basis, source, cutoff, raw, vendor, **extra):
    """Preserve a validated component even when the other price basis is unavailable."""
    path = store.raw(raw, '.json')
    vendor_path = path if raw == vendor else store.raw(vendor, '.json')
    last = (date.fromisoformat(cutoff) - timedelta(days=1)).isoformat()
    audit = dict(source=source, basis=basis, cutoff=cutoff, last_complete_date=last, raw_path=path, series_hash=digest(raw),
                 vendor_path=vendor_path, vendor_hash=digest(vendor), **extra)
    store.record_attempt('daily_component', symbol, 'OK', json.dumps(audit, ensure_ascii=False),
                         resource_key=basis, run_id=run_id, at=now())
    return path, vendor_path


def _factor_schedule(raw, symbol, expected):
    # Mainland share forward factors are divisors, effective from d inclusive.
    # Do not execute JavaScript or accept a fund's additive adjustment formula.
    match = re.fullmatch(r'\s*var\s+' + re.escape(symbol) + r'qfq\s*=\s*(\{.*\})\s*;?\s*',
                         raw.decode('utf-8-sig'), re.S)
    if not match:
        raise ValueError('新浪因子代码或格式不符')
    obj = json.loads(match[1], parse_float=Decimal)
    rows = obj.get('data')
    if not isinstance(rows, list) or not rows or obj.get('total') != len(rows):
        raise ValueError('新浪因子清单不完整')
    schedule = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'d', 'f'}:
            raise ValueError('未知复权因子口径')
        d, factor = row['d'], Decimal(str(row['f']))
        if (date.fromisoformat(d).isoformat() != d or d > expected or d in schedule or
                not factor.is_finite() or factor <= 0):
            raise ValueError('新浪因子日期或取值异常')
        schedule[d] = factor
    if schedule[max(schedule)] != 1:
        raise ValueError('新浪因子未归一至最新交易日')
    return schedule


def adjusted_bars(raw, symbol, bars, expected):
    schedule = _factor_schedule(raw, symbol, expected)
    if any(bars[0][0] <= d <= expected and not calendar.trading_day(d) for d in schedule):
        raise ValueError('新浪因子生效日不是已知交易日')
    events = iter(sorted(schedule.items()))
    event = next(events)
    factor = None
    result = []
    for bar in bars:
        day = bar[0]
        while event and event[0] <= day:
            factor = event[1]
            event = next(events, None)
        if factor is None:
            raise ValueError('新浪因子未覆盖全部交易日')
        prices = [str((Decimal(str(p)) / factor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
                  for p in bar[1:5]]
        result.append([day, *prices, bar[5]])
    return result


def action_since(store, symbol, ready, stamp):
    from .materiality import classify
    changes = store.db.execute("""
        SELECT d.title FROM documents d JOIN document_meta m ON m.doc_id=d.id
        WHERE d.symbol=? AND m.ready_at>=? AND m.ready_at<=?
        AND d.kind IN ('announcement_metadata','company_report')""", (symbol, ready, stamp))
    return any(classify(row[0])['level'] == 'CORPORATE_ACTION' for row in changes)


def _reference(store, symbol, index):
    """Use the newest independent, explicitly identified revision, never a derived Sina series."""
    stamp = now()
    saved = store.db.execute(
        'SELECT ready_at,payload_json FROM comparison_series WHERE symbol=? AND ready_at<=? '
        'ORDER BY ready_at DESC,rowid DESC LIMIT 1', (symbol, stamp)).fetchone()
    path, ready = None, ''
    if saved:
        payload = json.loads(saved[1])
        if (payload.get('symbol') == symbol and payload.get('basis') == ('INDEX_PRICE' if index else 'QFQ_SNAPSHOT')
                and payload.get('source', 'tencent_daily') == 'tencent_daily'):
            path, ready = payload.get('raw_path'), saved[0]
    if not index:
        component = store.db.execute("""
            SELECT json_extract(detail,'$.raw_path'),checked_at FROM data_attempts WHERE symbol=?
              AND source='daily_component' AND resource_key='QFQ_SNAPSHOT' AND status='OK' AND checked_at<=?
              AND json_extract(detail,'$.source') IN ('tencent_daily','eastmoney_daily')
            ORDER BY checked_at DESC,id DESC LIMIT 1""", (symbol, stamp)).fetchone()
        if component and component[1] >= ready:
            path, ready = component
    if not index and store.db.execute("SELECT 1 FROM sqlite_master WHERE name='market_features'").fetchone():
        row = store.db.execute("""
            SELECT raw_path,created_at FROM market_features WHERE symbol=? AND created_at<=?
              AND json_extract(payload,'$.qfq_source') IN ('tencent_daily','eastmoney_daily')
              AND json_extract(payload,'$.adjustment')='qfq_current_snapshot'
            ORDER BY created_at DESC,rowid DESC LIMIT 1""", (symbol, stamp)).fetchone()
        if row and row[1] > ready:
            path, ready = row
    if not path or not re.fullmatch(r'raw/[a-f0-9]{2}/[a-f0-9]{64}\.json', path):
        raise ValueError('没有独立的同口径历史参照')
    original = (store.root / path).read_bytes()
    fingerprint = digest(original)
    if path != f'raw/{fingerprint[:2]}/{fingerprint}.json':
        raise ValueError('历史参照原件摘要不符')
    if not index and action_since(store, symbol, ready, stamp):
        raise ValueError('新公司行为待核对，历史复权参照失效')
    series = json.loads(original)['data'][symbol]
    bars = series.get('qfqday') or (series.get('day') if index else None)
    if not bars:
        raise ValueError('历史参照缺少明确的复权口径')
    # A partial last bar in an older vendor file was never contemporaneous evidence.
    cutoff = calendar.completed_bar_cutoff(ready)
    return [b for b in bars if b[0] < cutoff], path


def sina_series(store, symbol, cutoff, *, index=False, plain=None):
    """Current vendor bars and factors must reproduce independent overlapping closes."""
    from . import market_context, sources
    expected = (date.fromisoformat(cutoff) - timedelta(days=1)).isoformat()
    reference, path = _reference(store, symbol, index)
    if plain and plain[1] == 'sina_daily':
        # This exact raw response passed the unadjusted mirror checks in this collection.
        vendor, bars = plain[2], json.loads(plain[0])['data'][symbol]['day']
    else:
        vendor, bars = sources._sina_raw(symbol)
    problem = sources._bars_problem(bars, cutoff, expected)
    if problem:
        raise ValueError('新浪日线不合格：' + problem)
    bars = [b for b in bars if b[0] < cutoff]
    if plain and plain[1] != 'sina_daily':
        other = json.loads(plain[0])['data'][symbol]['day']
        if not sources.closes_match(bars, other):
            raise ValueError('新浪原始价格与本次核验结果不符')
    audit = {'reference': path}
    if not index:
        factors = sources.fetch(f'https://finance.sina.com.cn/realstock/company/{symbol}/qfq.js', max_bytes=200000)
        bars = adjusted_bars(factors, symbol, bars, expected)
        audit['factor_path'] = store.raw(factors, '.txt')
    raw = sources.tencent_wrap(symbol, 'day' if index else 'qfqday', bars)
    market_context.parse(raw, symbol, cutoff, index)
    overlap, max_diff = sources.closes_agreement(bars, reference)
    if overlap < 20 or max_diff is None or max_diff > 1:
        raise ValueError(f'新浪同口径历史参照不符（重叠{overlap}日，最大偏差{max_diff}分）')
    return raw, vendor, dict(audit, overlap=overlap, max_diff_cents=max_diff)
