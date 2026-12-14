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


def _ratio(value):
    return [value.numerator, value.denominator]


def _prior_units(store, units):
    """Undo only cash flows with verifiable pre/post-transfer valuations."""
    yield units
    for row in store.db.execute("""SELECT f.kind, f.amount_cents, t.payload_json
            FROM paper_flows f LEFT JOIN withdrawal_transfers t ON t.flow_id=f.id
            WHERE f.account_id='DEMO_PAPER' ORDER BY f.created_at DESC, f.rowid DESC"""):
        if row['kind'] != 'SIMULATED_WITHDRAWAL' or not row['payload_json']:
            break
        receipt = json.loads(row['payload_json'])
        before, after = receipt.get('before_equity_cents'), receipt.get('after_equity_cents')
        if not before or not after or not 0 < after < before or after - before != row['amount_cents']:
            break
        units *= Fraction(before, after)
        yield units


def _saved_peak(store, previous, units):
    """Migrate the pre-ratio peak without substituting today's equity.

    The old writer rounded NAV to a Decimal. If the same share count still
    applies, a peak must be an integer number of cents divided by those units.
    Undo rounding only when that candidate reproduces the saved Decimal. Older
    peaks across a flow may not be recoverable, so keep the recorded number
    exactly and identify its provenance until replaced by a new high.
    """
    ratio = previous.get('peak_unit_nav_ratio')
    if ratio:
        return Fraction(*ratio), previous.get('peak_origin', 'EXACT')
    if 'peak_unit_nav' not in previous:
        return Fraction(1), 'EXACT'
    recorded = Decimal(previous['peak_unit_nav'])
    legacy = Fraction(recorded)
    for shares in _prior_units(store, units):
        if shares > 0:
            candidate = Fraction(round(legacy * shares)) / shares
            if decimal_ratio(candidate) == recorded:
                return candidate, 'LEGACY_CENTS'
    return legacy, 'LEGACY_DECIMAL'


def _historical_peak(store, at, initial):
    """A legacy complete=1 may have used a pre-auction quote at day's end."""
    from .close_valuation import quality, USABLE
    from .dynamic_sources import latest_quote as dynamic_quote
    rows = store.db.execute("""SELECT id, at, equity_cents, cash_cents FROM equity_marks
        WHERE complete=1 AND withdrawn_cents=0 AND at<=? AND recorded_at<=? AND equity_cents>?
        ORDER BY equity_cents DESC""", (at, at, initial))
    for row in rows:
        if row['equity_cents'] == row['cash_cents']:
            return row['equity_cents']
        data = json.loads(store.db.execute('SELECT payload_json FROM equity_marks WHERE id=?', (row['id'],)).fetchone()[0])
        if not any(data.get(key) for key in ('positions', 'dynamic_positions', 'global_positions')):
            continue
        valid = True
        for group in ('positions', 'dynamic_positions'):
            for symbol, position in data.get(group, {}).items():
                quote = (store.latest_quote(symbol, row['at']) if group == 'positions'
                         else dynamic_quote(store, symbol, row['at']))
                if (quality(quote, row['at']) not in USABLE or quote['price_cents'] != position.get('mark_cents')
                        or quote['observed_at'] != position.get('quote_at')):
                    valid = False
                    break
            if not valid:
                break
        if valid:
            return row['equity_cents']
    return initial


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
    peak_nav, peak_origin = _saved_peak(store, previous, units)
    uncertainty = previous.get('historical_cashflow_gap', False)
    if 'capital_units' not in previous:
        # Existing installation has no withdrawals. Do not guess unit NAV if an
        # imported history lacks valuations at historical cashflow boundaries.
        uncertainty = a['withdrawn_cents'] != 0
        historical_nav = Fraction(_historical_peak(store, at, a['initial_cents'])) / units
        if historical_nav > peak_nav:
            peak_nav, peak_origin = historical_nav, 'HISTORICAL_MARK'
    complete = valuation_ready(store, a, at) and not uncertainty
    nav = Fraction(a['equity_cents']) / units if units > 0 else Fraction(0)
    if complete and nav > peak_nav:
        peak_nav, peak_origin = nav, 'EXACT'
    # Only the display is floored. Never run the latch on rounded NAV strings.
    loss_bps = (peak_nav - nav) * 10000
    drawdown = loss_bps // peak_nav if complete and peak_nav > 0 else None
    breached = drawdown is not None and loss_bps >= peak_nav * DRAWDOWN_BPS
    result = {**previous, 'halted': previous.get('halted', False) or breached,
              'capital_units': str(decimal_ratio(units)), 'capital_units_ratio': [units.numerator, units.denominator],
              'peak_unit_nav': str(decimal_ratio(peak_nav)), 'peak_unit_nav_ratio': _ratio(peak_nav),
              'peak_origin': peak_origin, 'unit_nav': str(decimal_ratio(nav)), 'unit_nav_ratio': _ratio(nav),
              'equity_cents': a['equity_cents'], 'drawdown_bps': drawdown,
              'threshold_bps': DRAWDOWN_BPS, 'valuation_complete': complete,
              'checked_at': at, 'basis': 'CASHFLOW_UNITIZED_NAV', 'automatic_resume': False,
              'historical_cashflow_gap': uncertainty}
    from .cost_budget import active as cost_active, updated as cost_updated
    if cost_active(store, config) and complete:
        result = cost_updated(previous, result, config, at, account=a)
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
    from .close_valuation import quality, USABLE
    from .dynamic_sources import latest_quote as dynamic_quote
    from .global_paper import balance
    if a.get('valuation_complete') is False or not balance(store, at)['valuation_complete']:
        return False
    for group in ('positions', 'dynamic_positions'):
        for symbol, position in a.get(group, {}).items():
            q = dynamic_quote(store, symbol, at) if group == 'dynamic_positions' else store.latest_quote(symbol, at)
            # A later receipt cannot certify an equity amount calculated with an older quote.
            if quality(q, at) not in USABLE or ('quote_id' in position and position['quote_id'] != q['id']):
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
    nav = Fraction(equity_before) / before_units
    peak, origin = _saved_peak(store, previous, before_units)
    previous = dict(previous, capital_units=str(decimal_ratio(units)), capital_units_ratio=_ratio(units),
                    peak_unit_nav_ratio=_ratio(peak), peak_origin=origin,
                    equity_cents=equity_after, unit_nav=str(decimal_ratio(nav)), unit_nav_ratio=_ratio(nav),
                    last_transfer_at=at)
    store.db.execute('UPDATE portfolio_risk SET updated_at=?,payload_json=? WHERE id=?', (at, json.dumps(previous), 'DEMO_PAPER'))
