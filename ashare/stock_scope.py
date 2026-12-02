"""Explicit company list. An open position may still be priced and reduced after removal."""
import re

FEATURE = 'manual_stock_scope_v1'


def enabled(config):
    return config.get('manual_stock_scope') is True


def a_share_symbols(store, config, at=None):
    return {item['symbol'] for item in config['watchlist']}


def valid_name(name):
    return isinstance(name, str) and bool(name.strip()) and len(name) <= 200


def us_symbols(config):
    rows = config.get('manual_us_stocks', [])
    if not isinstance(rows, list) or len(rows) > 10:
        raise ValueError('手工美股名单最多10只')
    symbols = set()
    provider_codes = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'symbol', 'name'}:
            raise ValueError('美股名单每项须有symbol和name')
        symbol, name = row['symbol'], row['name']
        if (not isinstance(symbol, str) or not re.fullmatch(r'US:[A-Z][A-Z0-9.-]{0,9}', symbol)
                or not valid_name(name) or symbol in symbols):
            raise ValueError('美股代码、名称或重复项无效')
        symbols.add(symbol)
        code = provider_ticker(symbol)
        if code in provider_codes:
            raise ValueError('同一美股份额类别使用了重复代码')
        provider_codes.add(code)
    return symbols


def provider_ticker(symbol):
    """SEC's ticker directory and Yahoo spell NYSE share classes with a hyphen."""
    return symbol.removeprefix('US:').replace('.', '-')


def allows_entry(config, route, symbol, store=None):
    if not enabled(config):
        return True
    if route == 'watchlist':
        return symbol in a_share_symbols(None, config)
    if route != 'global' or symbol not in us_symbols(config):
        return False
    if store is not None and ('.' in symbol or '-' in symbol):
        from .observation_pool import protected_assets
        code = provider_ticker(symbol)
        if any(s != symbol and s.startswith('US:') and provider_ticker(s) == code for s in protected_assets(store)):
            return False
    return True


def members(store, config):
    from .observation_pool import protected_assets
    from .research_only import symbols as research_only
    from .universe import fingerprint
    us_symbols(config)
    names = {row['symbol']: row['name'] for row in config['watchlist'] + config.get('manual_us_stocks', [])}
    protected = protected_assets(store)
    locked = research_only(store, config)
    result = []
    for symbol in sorted(names.keys() | protected):
        if not re.fullmatch(r'(?:sh|sz)\d{6}|US:[A-Z][A-Z0-9.-]{0,9}', symbol):
            continue
        core = symbol in names
        row = {'symbol': symbol, 'name': names.get(symbol, symbol), 'membership': 'CORE' if core else 'DYNAMIC',
               'tier': 'CORE' if core else 'ARCHIVED', 'buy_eligible': core and symbol not in locked,
               'research_only': symbol in locked, 'hypothesis_ids': [], 'protected': symbol in protected,
               'category': 'US' if symbol.startswith('US:') else 'CN',
               'reason': '手工股票名单' if core else '仅管理既有敞口', 'research_status': 'TRACKING' if core else 'ARCHIVED'}
        row['fingerprint'] = fingerprint(row)
        result.append(row)
    return result


def publication(config):
    """Only these public list fields can be synchronized by a signed strategy."""
    cn = [{'symbol': r['symbol'], 'name': r['name']} for r in config['watchlist']]
    us_symbols(config)
    return {'watchlist': cn, 'manual_us_stocks': config.get('manual_us_stocks', [])}


def effective_config(store, config):
    if config.get('deployment_role') != 'cloud':
        return config
    from .cloud_runtime import value
    lists = value(store, FEATURE)
    if lists is None:
        return {**config, 'manual_stock_scope': False} if enabled(config) else config
    return overlay(config, lists)


def overlay(config, lists):
    if not isinstance(lists, dict) or set(lists) != {'watchlist', 'manual_us_stocks'}:
        raise ValueError('手工股票名单协议无效')
    rows = lists['watchlist']
    if not isinstance(rows, list) or not 1 <= len(rows) <= 50:
        raise ValueError('A股手工名单数量无效')
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {'symbol', 'name'}
                or not isinstance(row['symbol'], str) or not re.fullmatch(r'(?:sh|sz)\d{6}', row['symbol'])
                or row['symbol'] in seen or not valid_name(row['name'])):
            raise ValueError('A股手工名单身份、名称或重复项无效')
        seen.add(row['symbol'])
    us = us_symbols(lists)
    from .investment_policy import enabled as investment_enabled, MAX_ASSETS
    if investment_enabled(config) and len(rows) + len(us) > MAX_ASSETS:
        raise ValueError('手工股票超过模拟账户的研究名额')
    # The existing research-only protocol is separate and durable on each node.
    locked_config = {w['symbol'] for w in config['watchlist'] if w.get('research_only') is True}
    cn = [{**r, 'research_only': True} if r['symbol'] in locked_config else r for r in rows]
    return {**config, **lists, 'watchlist': cn, 'manual_stock_scope': True}


def validate_incoming(store, config, bundle):
    from .cloud_runtime import value
    if FEATURE in bundle:
        return overlay(config, bundle[FEATURE])
    if value(store, FEATURE) is not None:
        raise ValueError('已启用手工股票名单，拒绝缺少名单的策略')
    return {**config, 'manual_stock_scope': False}


def apply_window(packet, window):
    """Keep US holdings visible for exits while the morning A-share decision is prepared."""
    if not window or not window['a_priority']:
        return
    for item in packet['candidates']:
        if item['route'] == 'global' and item['symbol'].startswith('US:'):
            item['can_increase'] = False
            item['research']['blockers'].append('晨间A股优先发布，本窗口美股暂不新增买入')


def us_entry_paused(store, config, symbol):
    if not enabled(config) or not symbol.startswith('US:'):
        return False
    row = store.db.execute("""SELECT json_extract(payload_json,'$.manual_window.a_priority')
                              FROM portfolio_decisions WHERE status='ACTIVE'
                              ORDER BY created_at DESC,rowid DESC LIMIT 1""").fetchone()
    return bool(row and row[0] == 1)


def a_entry_window_missing(store, config, at):
    """A prior evening's still-live lease cannot authorize the next A-share session."""
    if not enabled(config):
        return False
    from .calendar import local, phase
    if phase(at) != 'CONTINUOUS':
        return False
    row = store.db.execute("""SELECT json_extract(payload_json,'$.manual_window.key'),created_at
                              FROM portfolio_decisions WHERE status='ACTIVE'
                              ORDER BY created_at DESC,rowid DESC LIMIT 1""").fetchone()
    from .manual_windows import PREFIX
    if not row or not isinstance(row[0], str) or not row[0].startswith(PREFIX):
        return True
    try:
        scheduled = local(row[0][len(PREFIX):])
        completed = local(row[1])
        current = local(at)
    except (ValueError, TypeError):
        return True
    return (scheduled.date() != current.date() or scheduled.strftime('%H:%M') not in ('08:00', '12:00')
            or not scheduled <= completed <= current)

def validate_window(window, completed):
    from .calendar import local
    from .manual_windows import PREFIX, times
    if (not isinstance(window, dict) or set(window) != {'key', 'a_priority'}
            or type(window['a_priority']) is not bool or not isinstance(window['key'], str)
            or not window['key'].startswith(PREFIX)):
        raise ValueError('手工股票窗口字段无效')
    try:
        scheduled = local(window['key'][len(PREFIX):])
    except (ValueError, TypeError):
        raise ValueError('手工股票窗口时间无效') from None
    hhmm = scheduled.strftime('%H:%M')
    if (scheduled.second or scheduled.microsecond or hhmm not in times(scheduled.date())
            or scheduled > local(completed) or window['a_priority'] != (hhmm == '08:00')):
        raise ValueError('手工股票窗口与发布时间或市场顺序不一致')
