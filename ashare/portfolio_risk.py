"""A persistent, shared, cashflow-adjusted high-water drawdown circuit breaker.

Unitized NAV adjusts units at each reconciled external cash flow.
No inferred or cost-fallback valuations can set a new high-water mark.
"""
import json
from decimal import Decimal
from fractions import Fraction
from .storage import normalize_time, digest
from .investment_policy import DRAWDOWN_BPS, enabled


def state(store):
    row = store.db.execute("SELECT payload_json FROM portfolio_risk WHERE id='DEMO_PAPER'").fetchone()
    return json.loads(row[0]) if row else {'halted': False, 'drawdown_bps': None}


def halted(store):
    return bool(state(store).get('halted'))


def capital_units(value, initial=None):
    ratio = value.get('capital_units_ratio')
    return Fraction(*ratio) if ratio else Fraction(Decimal(value.get('capital_units', str(initial))))


def decimal_ratio(value):
    return Decimal(value.numerator) / Decimal(value.denominator)


def evaluate_inside(store, config, at, account=None, *, persist=True):
    """Persisting callers own the transaction and commit a new latch even on rejected BUY.

    persist=False computes the same risk result without updating the latch or notices.
    """
    if not enabled(config):
        return state(store)
    if persist and not store.db.in_transaction:
        raise RuntimeError('Risk check requires account transaction')
    from .paper import account_inside_transaction, _account_without_initialize
    a = account or (account_inside_transaction(store, at) if persist else _account_without_initialize(store, at))
    at = normalize_time(at)
    previous = state(store)
    units = capital_units(previous, a['initial_cents'])
    peak_nav = Decimal(previous.get('peak_unit_nav', '1'))
    uncertainty = previous.get('historical_cashflow_gap', False)
    if 'capital_units' not in previous:
        # Existing installation has no withdrawals. Do not guess unit NAV if an
        # imported history lacks valuations at historical cashflow boundaries.
        uncertainty = a['withdrawn_cents'] != 0
        historical = store.db.execute('SELECT max(equity_cents) FROM equity_marks WHERE complete=1 AND withdrawn_cents=0 AND at<=? AND recorded_at<=?', (at, at)).fetchone()[0]
        peak_nav = max(peak_nav, decimal_ratio(Fraction(historical or a['initial_cents'])/units))
    complete = valuation_ready(store, a, at) and not uncertainty
    nav = decimal_ratio(Fraction(a['equity_cents'])/units) if units > 0 else Decimal(0)
    if complete:
        peak_nav = max(peak_nav, nav)
    drawdown = max(0, int((peak_nav-nav)*10000/peak_nav)) if complete and peak_nav else None
    breached = drawdown is not None and drawdown >= DRAWDOWN_BPS
    result = {**previous, 'halted': previous.get('halted', False) or breached,
              'capital_units': str(decimal_ratio(units)), 'capital_units_ratio': [units.numerator, units.denominator],
              'peak_unit_nav': str(peak_nav), 'unit_nav': str(nav),
              'equity_cents': a['equity_cents'], 'drawdown_bps': drawdown,
              'threshold_bps': DRAWDOWN_BPS, 'valuation_complete': complete,
              'checked_at': at, 'basis': 'CASHFLOW_UNITIZED_NAV', 'automatic_resume': False,
              'historical_cashflow_gap': uncertainty}
    from .cost_budget import active as cost_active, updated as cost_updated
    if cost_active(store, config) and complete:
        result = cost_updated(previous, result, config, at)
    if not persist:
        return result
    if breached and not previous.get('halted'):
        result['triggered_at'] = at
        result['trigger_equity_cents'] = a['equity_cents']
        store.db.execute('INSERT INTO portfolio_risk_events VALUES(?,?,?)',
                         (digest('risk:'+at), at, json.dumps(result)))
        if config.get('deployment_role') != 'research':
            # The one risk event Dean is told about directly; the research replica never raises it twice.
            from .notices import insert as notice
            notice(store, kind='INFO', author='program', at=at, notice_id='N-risk-'+digest('risk:'+at)[:16],
                   title='账户回撤触发 25% 风控',
                   body=f'模拟账户回撤 {drawdown/100:.2f}%，达到 25% 阈值。程序已停止新买入、撤销未成交的买单，并在市场允许时逐步减仓。'
                        '恢复买入需要你确认。这条是通知，现在不需要操作。')
    if result.get('cost_locked') and not previous.get('cost_locked'):
        store.db.execute('INSERT INTO portfolio_risk_events VALUES(?,?,?)',
            (digest('cost-lock:'+at), at, json.dumps({'kind':'COST_BUDGET_LOCKED', **result})))
    if result['halted'] or (cost_active(store, config) and result.get('cost_locked')):
        for table in ('paper_orders', 'dynamic_orders', 'global_orders'):
            store.db.execute("UPDATE "+table+" SET status='CANCELLED',reserved_cents=0 WHERE side='BUY' AND status IN ('OPEN','PARTIAL')")
    store.db.execute('INSERT OR REPLACE INTO portfolio_risk VALUES(?,?,?)', ('DEMO_PAPER', at, json.dumps(result)))
    return result


def refresh(store, config, at):
    store.db.execute('BEGIN IMMEDIATE')
    try:
        result = evaluate_inside(store, config, at)
        store.db.commit()
        return result
    except BaseException:
        store.db.rollback()
        raise


def valuation_ready(store, a, at):
    from .calendar import phase, local, last_completed_day
    from .paper import quote_ok
    from .dynamic_sources import latest_quote as dynamic_quote
    from .global_paper import balance
    if not balance(store, at)['valuation_complete']:
        return False
    for group in ('positions', 'dynamic_positions'):
        for symbol in a.get(group, {}):
            q = dynamic_quote(store, symbol, at) if group == 'dynamic_positions' else store.latest_quote(symbol, at)
            if not q:
                return False
            if phase(at) == 'CONTINUOUS':
                if not quote_ok(q, {'quote_max_age_seconds': 90}, at):
                    return False
            elif not last_completed_day(at) or local(q['observed_at']).date().isoformat() < last_completed_day(at):
                return False
    return True


def adjust_withdrawal_inside(store, at, amount_cents):
    """Unit cancellation at the transfer's actual pre-flow portfolio valuation."""
    from .paper import account_inside_transaction
    previous = state(store)
    if previous.get('historical_cashflow_gap'):
        raise ValueError('历史提取缺少单位净值依据，需人工复核')
    if 'capital_units' not in previous:
        return
    a = account_inside_transaction(store, at)
    if not valuation_ready(store, a, at) or amount_cents >= a['equity_cents']:
        raise ValueError('提取时估值不足，无法核算单位净值')
    adjust_flow_units_inside(store, previous, at, a['equity_cents'], -amount_cents)


def adjust_flow_units_inside(store, previous, at, equity_before, cash_flow):
    """Book shares at the exact pre-flow NAV using the caller's verified valuation."""
    if not store.db.in_transaction:
        raise RuntimeError('份额记账需要资金事务')
    before_units = capital_units(previous)
    equity_after = equity_before + cash_flow
    if before_units <= 0 or equity_before <= 0 or equity_after <= 0:
        raise ValueError('资金变更需要正的净值和份额')
    units = before_units * Fraction(equity_after, equity_before)
    previous = dict(previous, capital_units=str(decimal_ratio(units)),
                    capital_units_ratio=[units.numerator, units.denominator],
                    equity_cents=equity_after, unit_nav=str(decimal_ratio(Fraction(equity_before)/before_units)),
                    last_transfer_at=at)
    store.db.execute('UPDATE portfolio_risk SET updated_at=?,payload_json=? WHERE id=?', (at, json.dumps(previous), 'DEMO_PAPER'))
