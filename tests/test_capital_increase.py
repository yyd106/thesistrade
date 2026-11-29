"""Checks for the one-time external contribution to the existing paper account."""
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import sqlite3
import unittest
from unittest.mock import patch

from ashare import finance, paper, portfolio_risk, withdrawals
from ashare.cloud_runtime import put
from ashare.investment_policy import VERSION
from ashare.pipeline import load_config
from ashare.storage import Store

OPENED = '2026-10-01T02:00:00+00:00'
FRIDAY = '2026-11-27T07:00:00+00:00'
SUNDAY = '2026-11-29T00:30:00+00:00'
DELTA = 40_000_000


class PaperCapitalIncreaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.config = load_config(Path(__file__).resolve().parents[1] / 'config.example.json',
                                  configure_model=False)
        self.config.update(data_dir=self.tmp.name, mode='paper', deployment_role='cloud',
                           investment_policy=VERSION, portfolio_strategy=None)
        with patch('ashare.finance.now', return_value=OPENED):
            finance.PaperLedger(self.store).initialize()
        with self.store.db:
            put(self.store, 'initialized', True)
            put(self.store, 'cost_budget_mode', 'P06')

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def topup(self, store=None, policy='profit_amount', **overrides):
        return finance.apply_paper_capital_increase(
            store or self.store, {**self.config, **overrides}, SUNDAY,
            withdrawal_policy=policy)

    def ledger_state(self):
        db = self.store.db
        return tuple(tuple(tuple(r) for r in db.execute('SELECT * FROM ' + table + ' ORDER BY rowid'))
                     for table in ('paper_accounts', 'paper_flows', 'portfolio_risk',
                                   'paper_lots', 'withdrawal_cycles', 'portfolio_risk_events'))

    def add_holding(self, quote_time=FRIDAY):
        """A filled buy with Friday's closing valuation, or a deliberately old mark."""
        db = self.store.db
        symbol = 'sh600000'
        with db:
            db.execute('INSERT INTO snapshots VALUES(?,NULL,?,?,?,?,?)',
                       ('snapshot', symbol, OPENED, OPENED, 'fixture', '{}'))
            db.execute('INSERT INTO studies VALUES(?,?,?,?,?,?)',
                       ('study', 'snapshot', symbol, OPENED, 'SUCCEEDED', '{}'))
            db.execute('INSERT INTO plans VALUES(?,?,?,?,?,?,?,?)',
                       ('plan', 'study', symbol, OPENED, SUNDAY, 'EXPIRED', 'fixture', '{}'))
            db.execute('INSERT INTO slots VALUES(?,?,?,?,?,?,?)',
                       ('slot', OPENED, OPENED, OPENED, 'COMPLETED', '{}', 'NOT_NEEDED'))
            db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?)',
                       ('decision', 'slot', symbol, 'plan', OPENED, 'BUY', 'SUBMITTED', '', '{}'))
            for quote_id, price, stamp in [('trade', 3000, OPENED), ('close', 3122, quote_time)]:
                db.execute('INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?,?)',
                           (quote_id, symbol, 'fixture', price, 3000, stamp, stamp, 'fixture', 'fixture'))
            db.execute('INSERT INTO paper_orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                       ('order', 'decision', 'plan', symbol, 'BUY', 300, 300, 3000, 0,
                        OPENED, OPENED, 'FILLED'))
            db.execute('INSERT INTO paper_fills VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       ('fill', 'order', 'trade', symbol, 'BUY', 300, 3000, 501, 0, OPENED, OPENED))
            db.execute('INSERT INTO paper_lots VALUES(?,?,?,?,?)',
                       ('fill', symbol, 300, 900_501, OPENED[:10]))
            db.execute('UPDATE paper_accounts SET cash_cents=cash_cents-900501')

    def test_weekend_contribution_preserves_holdings_profit_and_exact_unit_nav(self):
        self.add_holding()
        before = paper.account(self.store, SUNDAY)
        risk_before = portfolio_risk.refresh(self.store, self.config, SUNDAY)
        self.assertTrue(risk_before['valuation_complete'])
        self.assertEqual(self.topup()['status'], 'APPLIED')
        after = paper.account(self.store, SUNDAY)
        risk_after = portfolio_risk.refresh(self.store, self.config, SUNDAY)
        self.assertEqual(after['positions'], before['positions'])
        self.assertEqual(after['initial_cents'], 50_000_000)
        self.assertEqual(after['cash_cents'] - before['cash_cents'], DELTA)
        self.assertEqual(after['equity_cents'] - before['equity_cents'], DELTA)
        self.assertEqual(finance.total_profit(after['equity_cents'], 0, after['initial_cents']),
                         3122 * 300 - 900_501)
        self.assertEqual(Fraction(after['equity_cents']) / portfolio_risk.capital_units(risk_after),
                         Fraction(before['equity_cents']) / portfolio_risk.capital_units(risk_before))
        for key in ('unit_nav', 'peak_unit_nav', 'halted', 'drawdown_bps', 'cost_basis',
                    'cost_locked', 'cost_cap_bps'):
            self.assertEqual(risk_before[key], risk_after[key], key)
        self.assertEqual(finance.account_withdrawal_tier(self.store, 1), (55_000_000, 52_000_000))
        self.assertFalse(withdrawals.refresh(self.store, self.config, SUNDAY)['pending'])

    def test_retries_after_restart_and_conflicting_policy(self):
        self.topup(policy='return_rate')
        self.assertEqual(finance.account_withdrawal_tier(self.store, 1), (75_000_000, 60_000_000))
        snapshot = self.ledger_state()
        self.store.close()
        self.store = Store(self.tmp.name)
        finance.PaperLedger(self.store).initialize()
        self.assertEqual(self.topup(policy='return_rate')['status'], 'ALREADY_APPLIED')
        with self.assertRaises(ValueError):
            self.topup(policy='profit_amount')
        self.assertEqual(self.ledger_state(), snapshot)

    def test_concurrent_topups_post_exactly_one_contribution(self):
        ready = Barrier(2)
        def submit():
            other = Store(self.tmp.name)
            try:
                ready.wait(timeout=15)
                return self.topup(other)['status']
            finally:
                other.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(submit) for _ in range(2)]
            self.assertCountEqual([f.result(timeout=25) for f in attempts], ['APPLIED', 'ALREADY_APPLIED'])
        self.assertEqual(tuple(self.store.db.execute(
            "SELECT count(*),sum(amount_cents) FROM paper_flows WHERE kind='SIMULATED_CONTRIBUTION'"
        ).fetchone()), (1, DELTA))
        self.assertEqual(paper.account(self.store, SUNDAY)['cash_cents'], 50_000_000)

    def test_failure_rolls_back_then_retry_succeeds(self):
        previous = self.ledger_state()
        db = self.store.db
        db.execute("""CREATE TRIGGER inject BEFORE UPDATE OF cash_cents ON paper_accounts
                      BEGIN SELECT RAISE(ABORT,'fixture failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.topup()
        self.assertFalse(db.in_transaction)
        self.assertEqual(self.ledger_state(), previous)
        db.execute('DROP TRIGGER inject')
        self.assertEqual(self.topup()['status'], 'APPLIED')

    def test_authority_and_withdrawal_policy_required(self):
        before = self.ledger_state()
        for overrides in ({'deployment_role': 'research'}, {'mode': 'live'}, {'policy': ''}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.topup(**overrides)
        self.assertEqual(self.ledger_state(), before)

    def test_pending_legacy_withdrawal_blocks_topup(self):
        finance.PaperLedger(self.store).plan(15_000_001)
        self.assertTrue(withdrawals.pending(self.store))
        before = self.ledger_state()
        with self.assertRaises(ValueError):
            self.topup()
        self.assertEqual(self.ledger_state(), before)

    def test_stale_weekend_holding_valuation_blocks_topup(self):
        self.add_holding(quote_time='2026-11-26T07:00:00+00:00')
        before = self.ledger_state()
        with self.assertRaises(ValueError):
            self.topup()
        self.assertEqual(self.ledger_state(), before)

    def test_new_cash_does_not_clear_latched_drawdown_or_cost_lock(self):
        db = self.store.db
        portfolio_risk.refresh(self.store, self.config, FRIDAY)
        with db:
            db.execute('UPDATE paper_accounts SET cash_cents=7500000')
        before = portfolio_risk.refresh(self.store, self.config, SUNDAY)
        self.assertTrue(before['halted'])
        self.assertTrue(before['cost_locked'])
        self.assertEqual(before['drawdown_bps'], 2500)
        self.topup()
        after = portfolio_risk.refresh(self.store, self.config, SUNDAY)
        for key in ('halted', 'triggered_at', 'cost_locked', 'cost_locked_at', 'cost_cap_bps',
                    'drawdown_bps', 'peak_unit_nav', 'unit_nav'):
            self.assertEqual(after[key], before[key], key)

    def test_unknown_global_order_is_preserved_and_blocks_topup(self):
        db = self.store.db
        with db:
            db.execute('INSERT INTO global_orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       ('global-order', 'intent', None, 'BTC', 'BUY', 100, 0, 1_000_000,
                        10_000, FRIDAY, SUNDAY, 'UNKNOWN', '{}'))
        before = self.ledger_state()
        with self.assertRaises(ValueError):
            self.topup()
        self.assertEqual(self.ledger_state(), before)
        self.assertEqual(tuple(db.execute('SELECT status,reserved_cents FROM global_orders').fetchone()),
                         ('UNKNOWN', 10_000))
