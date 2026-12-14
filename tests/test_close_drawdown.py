"""Isolated regressions for held A-share close evidence and exact NAV latching."""
import json
import tempfile
import unittest
from fractions import Fraction
from unittest.mock import Mock, patch

from ashare import finance, monitor, paper, portfolio_risk as risk, withdrawals
from ashare.cloud_runtime import put
from ashare.settings import DEFAULTS
from ashare.storage import Store, normalize_time


def stamp(time, day='2026-09-17'):
    return normalize_time(day + 'T' + time + '+08:00')


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.addCleanup(self.store.close)
        self.cfg = {**DEFAULTS, 'mode': 'paper', 'deployment_role': 'cloud', 'data_dir': self.tmp.name,
                    'investment_policy': 'days_cash_v1', 'industry_enabled': False, 'watchlist': []}
        finance.PaperLedger(self.store).initialize()
        with self.store.db:
            put(self.store, 'cost_budget_mode', 'P06')
            put(self.store, 'initialized', True)
            put(self.store, 'execution_enabled', True)
            self.store.db.execute('UPDATE paper_flows SET created_at=?', (stamp('08:00:00'),))

    def cash(self, cents):
        with self.store.db:
            self.store.db.execute('UPDATE paper_accounts SET cash_cents=?', (cents,))


class DrawdownTests(Ledger):
    def topup_and_peak(self):
        self.cash(9_990_000)
        finance.apply_paper_capital_increase(self.store, self.cfg, stamp('09:00:00'), withdrawal_policy='return_rate')
        self.cash(67_000_000)
        return risk.refresh(self.store, self.cfg, stamp('10:00:00'))

    def test_one_cent_boundary_migration_preview_restart_and_single_latch(self):
        peak = self.topup_and_peak()
        expected = Fraction(67_000_000) / risk.capital_units(peak)
        self.assertEqual(Fraction(*peak['peak_unit_nav_ratio']), expected)
        legacy = {k: v for k, v in peak.items() if k not in ('peak_unit_nav_ratio', 'unit_nav_ratio', 'peak_origin')}
        with self.store.db:
            self.store.db.execute('UPDATE portfolio_risk SET payload_json=?', (json.dumps(legacy),))
        self.cash(50_250_001)
        before = risk.evaluate_inside(self.store, self.cfg, stamp('10:01:00'), persist=False)
        self.assertEqual(risk.state(self.store), legacy)
        self.assertEqual((before['drawdown_bps'], before['halted']), (2499, False))
        self.cash(50_250_000)
        breach = risk.refresh(self.store, self.cfg, stamp('10:02:00'))
        self.assertEqual(Fraction(*breach['peak_unit_nav_ratio']), expected)
        self.assertEqual(breach['peak_origin'], 'LEGACY_CENTS')
        self.assertEqual((breach['drawdown_bps'], breach['halted']), (2500, True))
        other = Store(self.tmp.name)
        self.addCleanup(other.close)
        for minute, cents in enumerate((50_249_999, 67_000_000, 50_250_000), 3):
            self.cash(cents)
            current = risk.refresh(other, self.cfg, stamp(f'10:0{minute}:00'))
            self.assertTrue(current['halted'])
            self.assertEqual(current['triggered_at'], breach['triggered_at'])
        self.assertEqual(other.db.execute('SELECT count(*) FROM portfolio_risk_events').fetchone()[0], 1)

    def test_old_peak_before_withdrawal_uses_confirmed_flow_receipt(self):
        before = self.topup_and_peak()
        self.cash(66_000_000)
        risk.refresh(self.store, self.cfg, stamp('10:01:00'))
        self.store.db.execute('PRAGMA foreign_keys=OFF')
        with self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            transfer = finance.transfer_inside(self.store, stamp('10:02:00'), 1_000_000, 'synthetic')
            self.store.db.execute('INSERT INTO withdrawal_transfers VALUES(?,?,?,?,?,?,?)',
                                  ('id', 'cycle', 'request', 1_000_000, transfer['flow_id'],
                                   stamp('10:02:00'), json.dumps(transfer)))
            legacy = risk.state(self.store)
            legacy.pop('peak_unit_nav_ratio')
            legacy.pop('peak_origin')
            self.store.db.execute('UPDATE portfolio_risk SET payload_json=?', (json.dumps(legacy),))
        restored = risk.refresh(self.store, self.cfg, stamp('10:03:00'))
        self.assertEqual(restored['peak_unit_nav_ratio'], before['peak_unit_nav_ratio'])
        self.assertEqual(restored['peak_origin'], 'LEGACY_CENTS')

    def test_withdrawal_adjusts_units_not_peak_or_latch_boundary(self):
        before = self.topup_and_peak()
        with self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            finance.transfer_inside(self.store, stamp('10:01:00'), 1_000_000, 'synthetic')
        after = risk.state(self.store)
        self.assertEqual(before['peak_unit_nav_ratio'], after['peak_unit_nav_ratio'])
        self.assertEqual(before['unit_nav_ratio'], after['unit_nav_ratio'])
        self.cash(49_500_000)
        self.assertTrue(risk.refresh(self.store, self.cfg, stamp('10:02:00'))['halted'])


class CloseTests(Ledger):
    def setUp(self):
        super().setUp()
        # Minimal independent legacy lots. No order generation or broker connection.
        self.store.db.execute('PRAGMA foreign_keys=OFF')
        self.cash(9_900_000)
        with self.store.db:
            self.store.db.execute("INSERT INTO paper_lots VALUES('lot','sz000001',100,100000,'2026-09-16')")
            self.store.db.execute("INSERT INTO plans VALUES('plan','s','sz000001',?,?,'ACTIVE','v','{}')",
                                  (stamp('09:00:00'), stamp('15:00:00')))
        self.quote('10:00:00')

    def quote(self, time, price=1000):
        at = stamp(time)
        with self.store.db:
            self.store.db.execute('INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?,?)',
                                  (time, 'sz000001', '合', price, 1000, at, at, 'fixture', 'fixture'))

    def raw(self, time='150000', price='10.05'):
        fields = [''] * 40
        fields[1:5] = ['fixture', '000001', price, '10.00']
        fields[30] = '20260917' + time
        return ('v_sz000001="' + '~'.join(fields) + '";').encode('gb18030')

    def test_historical_import_checks_evidence_instead_of_legacy_complete_bit(self):
        at = stamp('15:05:00')
        mark = paper.account(self.store, at)
        with self.store.db:
            self.store.db.execute('INSERT INTO equity_marks VALUES(?,?,?,?,?,?,?,?)',
                ('old', at, at, 14_900_000, 15_000_000, 0, 1, json.dumps(mark)))
            earlier = stamp('10:00:00')
            self.store.db.execute('INSERT INTO equity_marks VALUES(?,?,?,?,?,?,?,?)',
                ('valid', earlier, earlier, 10_900_000, 11_000_000, 0, 1, json.dumps(mark)))
        current = risk.refresh(self.store, self.cfg, stamp('15:06:00'))
        self.assertEqual(current['peak_unit_nav_ratio'], [11, 10])
        self.assertFalse(current['valuation_complete'])

    def test_outage_auction_and_delayed_close_never_rewrite_existing_mark(self):
        peak = risk.refresh(self.store, self.cfg, stamp('10:00:00'))['peak_unit_nav_ratio']
        self.cash(16_000_000)
        self.assertFalse(paper.account(self.store, stamp('14:56:00'))['valuation_complete'])
        self.quote('14:56:55')
        for time in ('14:57:00', '15:04:59', '15:05:00', '19:30:00'):
            mark = paper.mark_equity(self.store, stamp(time), self.cfg)
            self.assertFalse(mark['valuation_complete'])
            self.assertEqual(mark['positions']['sz000001']['quote_quality'], 'PENDING_CLOSE')
            self.assertEqual(mark['equity_cents'], 16_100_000)
            current = risk.state(self.store)
            self.assertFalse(current['valuation_complete'])
            self.assertNotIn('cost_close_day', current)
            self.assertEqual(current['peak_unit_nav_ratio'], peak)
            self.assertFalse(withdrawals.pending(self.store))
        self.cash(9_900_000)
        received = stamp('19:32:00')
        outcome = monitor.refresh_close(self.cfg, fetch_fn=Mock(return_value=self.raw()),
                                        clock=Mock(side_effect=[stamp('19:31:59'), received]))
        self.assertEqual(outcome['status'], 'OK')
        self.assertFalse(paper.account(self.store, stamp('19:31:59'))['valuation_complete'])
        new = paper.mark_equity(self.store, received, self.cfg)
        self.assertTrue(new['valuation_complete'])
        self.assertEqual(new['positions']['sz000001']['quote_quality'], 'CLOSE')
        self.assertEqual(new['equity_cents'], 10_000_500)
        current = risk.state(self.store)
        self.assertEqual(current['cost_close_day'], '2026-09-17')
        evidence = current['cost_close_a_quotes']['positions']['sz000001']
        self.assertEqual(evidence['quote_at'], stamp('15:00:00'))
        self.assertEqual(evidence['quote_first_seen_at'], received)
        self.assertEqual([r[0] for r in self.store.db.execute('SELECT complete FROM equity_marks ORDER BY at')],
                         [0, 0, 0, 0, 1])
        fetch = Mock()
        monitor.refresh_close(self.cfg, fetch_fn=fetch, clock=lambda: received)
        fetch.assert_not_called()

    def test_stale_suspended_future_and_disconnected_never_supply_a_close(self):
        for data in (self.raw('145659'), self.raw(price='0'), self.raw('151000'), b''):
            state = monitor.refresh_close(self.cfg, fetch_fn=Mock(return_value=data), clock=lambda: stamp('15:05:00'))
            self.assertEqual(state['status'], 'FAILED')
        state = monitor.refresh_close(self.cfg, fetch_fn=Mock(side_effect=TimeoutError), clock=lambda: stamp('15:05:00'))
        self.assertEqual(state['status'], 'FAILED')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM quotes').fetchone()[0], 1)
        self.assertFalse(risk.refresh(self.store, self.cfg, stamp('18:00:00'))['valuation_complete'])

    def test_dynamic_and_watchlist_share_fetch_and_use_prior_close_only_until_next_session(self):
        with self.store.db:
            self.store.db.execute("INSERT INTO dynamic_lots VALUES('d','case','sz000001',10,10000,'2026-09-16')")
        at = stamp('15:05:00')
        fetch = Mock(return_value=self.raw())
        monitor.refresh_close(self.cfg, fetch_fn=fetch, clock=lambda: at)
        fetch.assert_called_once()
        self.assertTrue(paper.account(self.store, at)['valuation_complete'])
        prior = paper.account(self.store, stamp('08:00:00', '2026-09-18'))
        self.assertEqual(prior['dynamic_positions']['sz000001']['quote_first_seen_at'], at)
        self.assertTrue(prior['valuation_complete'])
        self.assertFalse(paper.account(self.store, stamp('09:30:00', '2026-09-18'))['valuation_complete'])

    def test_different_missing_holding_does_not_block_protective_sell(self):
        with self.store.db:
            self.store.db.execute("INSERT INTO dynamic_lots VALUES('d','case','sz000002',10,10000,'2026-09-16')")
        at = stamp('10:00:30')
        self.quote('10:00:30', 925)
        self.assertFalse(paper.account(self.store, at)['valuation_complete'])
        plan = dict(self.store.db.execute('SELECT * FROM plans').fetchone())
        quote = self.store.latest_quote('sz000001', at)
        from ashare.slots import hard_reason
        self.assertEqual(hard_reason(quote, paper.positions(self.store, at)['sz000001'], {}, self.cfg),
                         'COST_STOP_TRIGGER')
        order = paper.submit(self.store, self.cfg, 'exit', plan, 'SELL', quote, at)
        self.assertEqual(order['status'], 'OPEN', order)
        self.quote('10:00:40', 925)
        self.assertEqual(len(paper.settle(self.store, self.cfg, stamp('10:00:40'))), 1)

    def test_monitor_dispatches_one_bounded_independent_close_fetch(self):
        config = dict(self.cfg, scheduler_enabled=True, background_market_enabled=True)
        worker = monitor.MarketMonitor()
        worker.close()
        worker.pool = Mock()
        worker.pool.submit.return_value.done.return_value = False
        with patch.object(monitor, 'now', side_effect=[stamp('14:57:00'), stamp('15:05:00'), stamp('15:06:00')]):
            worker.tick(config)
            self.assertNotIn('close', worker.pending)
            worker.tick(config)
            worker.tick(config)
        self.assertEqual([c.args[0] for c in worker.pool.submit.call_args_list],
                         [monitor.sweep_health, monitor.refresh_close])
