"""Synthetic point-in-time shadow replays, using temporary SQLite stores only."""
import json
from unittest.mock import patch

from ashare import portfolio_history as history, shadow, stock_scope, universe, weekly
from ashare.manual_windows import PREFIX
from ashare.settings import DEFAULTS
from ashare.storage import normalize_time
from test_evaluation_causality import SourceFixture, CONFIG


def stamp(day, time):
    return normalize_time(f'2026-12-{day:02}T{time}:00+08:00')


SYMBOL, NEW = 'sh600000', 'sh600001'
START = '2026-12-07'
OPEN = stamp(7, '09:30')


class ReplayTests(SourceFixture):
    def setUp(self):
        super().setUp()
        self.db = self.store.db
        self.cfg = {**DEFAULTS, **CONFIG, 'manual_stock_scope': True, 'shadow_start_date': START,
                    'watchlist': [{'symbol': SYMBOL, 'name': '合成'}]}
        with self.db:
            self.db.execute('CREATE TABLE market_features(run_id TEXT,symbol TEXT,created_at TEXT,raw_path TEXT,payload TEXT,PRIMARY KEY(run_id,symbol))')
            self.db.execute("INSERT INTO paper_accounts VALUES('DEMO_PAPER',10000000,10000000,1,0)")

    def tape(self, symbol=SYMBOL, *, high=False, drop=(), stop=False):
        dates = shadow.days_between('2026-06-01', '2026-12-11')
        bars = []
        for index, day in enumerate(dates):
            if day in drop:
                continue
            price = (300 if high else 100) + index / 10
            if stop and day >= '2026-12-08':
                price = 60
            bars.append([day, price, price, price + 1, price - 1])
        with self.db:
            self.db.execute('INSERT INTO market_features VALUES(?,?,?,?,?)',
                ('m1', symbol, stamp(11, '16:00'), '', json.dumps({'unadjusted': {'bars': bars}})))

    def members(self, when, *symbols):
        self.cfg['watchlist'] = [{'symbol': s, 'name': '合成'} for s in symbols]
        universe.reconcile(self.store, self.cfg, when)

    def flow(self, key, kind, amount, at):
        with self.db:
            self.db.execute('INSERT INTO paper_flows VALUES(?,?,?,?,?,?)', (key, 'DEMO_PAPER', kind, amount, key, at))

    def trades(self, rid, book='A-lot'):
        return [tuple(row) for row in self.db.execute('SELECT day,symbol,side,qty FROM shadow_trades_v2 WHERE run_id=? AND book=? ORDER BY day,symbol', (rid, book))]

    def publish(self, window, completed, action='ALLOW'):
        self.members(stamp(5, '20:00'), SYMBOL)
        self.plan(at=completed)
        with self.db:
            payload = {'scope_version': stock_scope.FEATURE, 'kind': 'PAPER_TRADE', 'levels': {
                'buy_low_cents': 990, 'buy_high_cents': 1010, 'sell_cents': 1100, 'stop_cents': 940}}
            self.db.execute("UPDATE plans SET payload_json=? WHERE id='p1'", (json.dumps(payload),))
        item = self.item('watchlist', SYMBOL)
        item.update(action=action, membership_token=self.db.execute('SELECT fingerprint FROM industry_memberships').fetchone()[0])
        with patch.object(history, '_clock', return_value=completed):
            decision = self.decision([item], completed, forward=True)
        if window is not None:
            with self.db:
                decision['manual_window'] = window
                self.db.execute("UPDATE portfolio_decisions SET payload_json=? WHERE id='pd1'", (json.dumps(decision),))
        for observed in (stamp(7, '09:10'), stamp(7, '16:00')):
            with patch.object(history, '_clock', return_value=observed):
                history.observe(self.store)

    def test_evening_lease_does_not_authorize_cd_but_keeps_b(self):
        self.publish({'key': PREFIX + stamp(6, '20:00'), 'a_priority': False}, stamp(6, '22:00'))
        self.assertTrue(stock_scope.a_entry_window_missing(self.store, self.cfg, OPEN))
        accepted, checks = self.checks(OPEN)
        self.assertFalse(accepted)
        self.assertEqual(checks[0]['reason'], 'A_ENTRY_WINDOW_MISMATCH')
        bars = {d: (1000, 1000, 1010, 990) for d in shadow.days_between('2026-06-01', START)}
        shadow.run_day(self.store, self.cfg, START, [SYMBOL], {SYMBOL: bars}, 'sample')
        self.assertTrue(self.trades('sample', 'B-lot'))
        for book in ('C-lot', 'C-frac', 'D-lot', 'D-frac'):
            self.assertFalse(self.trades('sample', book))

    def test_missing_manual_window_blocks_instead_of_assuming_legacy(self):
        self.publish(None, stamp(7, '09:00'))
        self.assertEqual(self.checks(OPEN)[1][0]['reason'], 'MANUAL_WINDOW_MISSING')

    def test_valid_morning_remains_valid_after_future_supersession(self):
        self.publish({'key': PREFIX + stamp(7, '08:00'), 'a_priority': True}, stamp(7, '09:00'))
        self.assertFalse(stock_scope.a_entry_window_missing(self.store, self.cfg, OPEN))
        self.decision([], at=stamp(7, '12:00'), identity='new')
        self.assertIn('watchlist:' + SYMBOL, self.checks(OPEN)[0])

    def test_window_gate_only_affects_new_entry(self):
        self.publish({'key': PREFIX + stamp(6, '20:00'), 'a_priority': False}, stamp(6, '22:00'), 'EXIT')
        self.assertEqual(self.checks(OPEN)[0]['watchlist:' + SYMBOL]['action'], 'EXIT')

    def test_post_close_members_do_not_enter_the_past(self):
        self.tape()
        self.tape(NEW)
        self.members(stamp(5, '20:00'), SYMBOL)
        first = shadow.run(self.store, self.cfg, stamp(11, '18:00'))
        self.members(stamp(11, '18:05'), SYMBOL, NEW)
        second = shadow.run(self.store, self.cfg, stamp(11, '18:10'))
        self.assertTrue(second['reused'])
        self.assertEqual(first['run_id'], second['run_id'])
        self.assertEqual({t[1] for t in self.trades(second['run_id'])}, {SYMBOL})

    def test_removal_keeps_positions_sellable_and_admission_requires_prior_membership(self):
        self.tape(stop=True)
        self.tape(NEW)
        self.members(stamp(5, '20:00'), SYMBOL)
        self.members(stamp(7, '09:30'), NEW)
        batch = shadow.run(self.store, self.cfg, stamp(11, '18:00'))
        trades = [t[:3] for t in self.trades(batch['run_id'])]
        self.assertEqual(trades, [(START, SYMBOL, 'BUY'), ('2026-12-08', SYMBOL, 'SELL'), ('2026-12-08', NEW, 'BUY')])

    def test_missing_price_on_removed_holding_stops_all_books_together(self):
        self.tape(drop={'2026-12-08'})
        self.tape(NEW)
        self.members(stamp(5, '20:00'), SYMBOL)
        self.members(stamp(7, '10:00'), NEW)
        batch = shadow.run(self.store, self.cfg, stamp(11, '18:00'))
        self.assertEqual((batch['status'], batch['through']), ('PARTIAL', START))
        self.assertEqual(batch['missing'][0]['reason'], 'MISSING_HELD_BAR')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM shadow_days_v2').fetchone()[0], 8)

    def test_missing_membership_not_backfilled_from_todays_manual_list(self):
        self.tape()
        batch = shadow.run(self.store, self.cfg, stamp(11, '18:00'))
        self.assertEqual(batch['status'], 'INSUFFICIENT')
        self.assertEqual(batch['membership']['unknown'][0], START)
        self.assertFalse(shadow.summary(self.store, self.cfg))

    def test_reactivation_uses_activation_event_even_at_same_second_and_preserves_v3(self):
        self.tape()
        self.members(stamp(5, '20:00'), SYMBOL)
        with self.db:
            self.db.execute("INSERT INTO shadow_evaluations VALUES('old','opening-evidence-v3',?,'{}')", (OPEN,))
            self.db.execute("INSERT INTO service_state VALUES('shadow_current_v3','old')")
        first = shadow.run(self.store, self.cfg, stamp(11, '18:00'))
        other = {**self.cfg, 'paper_slippage_bps': 10}
        second = shadow.run(self.store, other, stamp(11, '18:01'))
        third = shadow.run(self.store, self.cfg, stamp(11, '18:02'))
        self.assertTrue(third['reused'])
        self.assertEqual(first['run_id'], third['run_id'])
        self.assertNotEqual(first['run_id'], second['run_id'])
        self.assertEqual(shadow.status(self.store, at=stamp(11, '18:01'))['run_id'], second['run_id'])
        self.assertEqual(shadow.status(self.store, at=stamp(11, '18:02'))['run_id'], first['run_id'])
        self.assertEqual(shadow.status(self.store, at=OPEN)['reason'], 'LEGACY_ACTIVATION_UNPROVEN')
        shadow.run(self.store, other, stamp(11, '18:02'))
        self.assertEqual(shadow.status(self.store, at=stamp(11, '18:02'))['run_id'], second['run_id'])
        self.assertEqual(self.db.execute("SELECT value FROM service_state WHERE key='shadow_current_v3'").fetchone()[0], 'old')

    def test_capital_timing_changes_lot_size_not_return_and_weekly_separates_paths(self):
        self.tape(high=True)
        self.members(stamp(5, '20:00'), SYMBOL)
        self.flow('seed', 'SIMULATED_INITIAL', 10_000_000, stamp(5, '20:00'))
        self.flow('add', 'SIMULATED_CONTRIBUTION', 40_000_000, OPEN)
        self.flow('tax', 'DIVIDEND_TAX', -50_000, stamp(7, '11:00'))
        self.flow('out', 'SIMULATED_WITHDRAWAL', -2_000_000, stamp(8, '11:00'))
        self.flow('future', 'SIMULATED_CONTRIBUTION', 20_000_000, stamp(11, '09:31'))
        at = stamp(11, '18:00')
        batch = shadow.run(self.store, self.cfg, at)
        path = batch['capital_path']
        self.assertEqual(path['status'], 'SUCCEEDED')
        self.assertEqual(path['net_cents'], 48_000_000)
        self.assertFalse(self.trades(batch['run_id']))
        self.assertEqual(self.trades(path['run_id']), [('2026-12-08', SYMBOL, 'BUY', 300.0)])
        book = shadow.summary(self.store, self.cfg, funded=True)['B-lot']
        self.assertEqual((book['equity_cents'], book['return_pct'], book['max_drawdown_pct']), (48_000_000, 0.0, 0.0))
        before = shadow.summary(self.store, self.cfg)['B-lot']
        self.assertEqual(before['equity_cents'], 10_000_000)
        self.assertEqual(self.db.execute('SELECT cash_cents FROM paper_accounts').fetchone()[0], 10_000_000)
        report = weekly.collect(self.store, self.cfg, at)
        text = weekly.markdown(report)
        self.assertIn('固定10万元基线', text)
        self.assertIn('模拟账户实际资金流对照', text)
        self.assertIn('480,000.00', text)
        self.assertNotIn('当前账户规模', text)

    def test_unknown_funding_or_withdrawal_over_cash_never_draws_from_baseline(self):
        self.tape()
        self.members(stamp(5, '20:00'), SYMBOL)
        at = stamp(11, '18:00')
        self.assertEqual(shadow.run(self.store, self.cfg, at)['capital_path']['reason'], 'INITIAL_CAPITAL_UNPROVEN')
        self.flow('seed', 'SIMULATED_INITIAL', 10_000_000, stamp(5, '20:00'))
        self.flow('out', 'SIMULATED_WITHDRAWAL', -9_990_000, stamp(7, '11:00'))
        batch = shadow.run(self.store, self.cfg, at)
        self.assertEqual(batch['capital_path']['reason'], 'CASH_FLOW_NOT_FEASIBLE')
        self.assertTrue(self.trades(batch['run_id']))
        self.assertFalse(shadow.summary(self.store, self.cfg, funded=True))
        self.assertEqual(self.db.execute('SELECT COUNT(DISTINCT run_id) FROM shadow_days_v2').fetchone()[0], 2)
