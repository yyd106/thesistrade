"""The funded portfolio, its research packet and its buy preview use the posted schedule."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ashare import finance, paper, pipeline, withdrawals
from ashare.storage import Store, now


class CapitalWithdrawalTiers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.addCleanup(self.store.close)
        self.cfg = json.loads((Path(__file__).resolve().parents[1] / 'config.example.json').read_text())
        self.cfg.update(deployment_role='standalone', industry_enabled=False, watchlist=[], portfolio_strategy=None)
        self.ledger = finance.PaperLedger(self.store)

    def check_policy(self, policy, tiers):
        self.ledger.initialize()
        at = now()
        finance.apply_paper_capital_increase(self.store, self.cfg, at, withdrawal_policy=policy)
        for stage, tier in enumerate(tiers, start=1):
            self.assertEqual(finance.account_withdrawal_tier(self.store, stage), tier)
        threshold, retain = tiers[0]
        account = pipeline.build_packet(self.store, 'fixture', self.cfg, at)['account']
        self.assertEqual((account['threshold_cny'], account['retain_cny']), (threshold / 100, retain / 100))
        self.assertFalse(self.ledger.plan(threshold)['triggered'])
        with self.store.db:
            self.store.db.execute('UPDATE paper_accounts SET cash_cents=?', (threshold,))
        self.assertEqual(withdrawals.refresh(self.store, self.cfg, at)['status'], 'IDLE')
        with patch.object(paper, 'buy_order_terms', return_value={'qty': 100}):
            self.assertEqual(paper.preview_buy(self.store, self.cfg, {}, {}, at)['status'], 'READY')
        with self.store.db:
            self.store.db.execute('UPDATE paper_accounts SET cash_cents=cash_cents+1')
        self.assertEqual(paper.preview_buy(self.store, self.cfg, {}, {}, at)['reason'], 'WITHDRAWAL_PENDING')
        result = withdrawals.refresh(self.store, self.cfg, at)
        self.assertEqual(result['status'], 'READY')
        self.assertEqual(result['reserved_cents'], threshold + 1 - retain)
        self.assertEqual((result['threshold_cents'], result['retain_cents']), tiers[0])

    def test_preserve_profit_amount(self):
        self.check_policy('profit_amount', [(55_000_000, 52_000_000), (60_000_000, 55_000_000),
                                           (70_000_000, 60_000_000), (80_000_000, 70_000_000)])

    def test_preserve_return_rate(self):
        self.check_policy('return_rate', [(75_000_000, 60_000_000), (100_000_000, 75_000_000),
                                          (150_000_000, 100_000_000), (200_000_000, 150_000_000)])

    def test_existing_funded_account_in_manual_research_packet(self):
        from tools.manual_stock_profile import prepare

        self.ledger.initialize()
        at = now()
        finance.apply_paper_capital_increase(self.store, self.cfg, at, withdrawal_policy='return_rate')
        config = pipeline.load_config(Path(__file__).resolve().parents[1] / 'config.example.json',
                                      configure_model=False)
        config.update(deployment_role='research', data_dir=str(self.store.root))
        config.update(prepare(config))
        account = pipeline.build_packet(self.store, 'manual-window', config, at)['account']

        self.assertEqual((account['paper_initial_cny'], account['threshold_cny'], account['retain_cny']),
                         (500_000, 750_000, 600_000))
        self.assertEqual(self.store.db.execute(
            "SELECT count(*) FROM paper_flows WHERE kind='SIMULATED_CONTRIBUTION'").fetchone()[0], 1)

    def test_without_account_and_incomplete_funding_record(self):
        view = withdrawals.status(self.store, self.cfg)
        self.assertEqual((view['threshold_cents'], view['retain_cents']), (15_000_000, 12_000_000))
        self.assertIsNone(self.store.db.execute('SELECT id FROM paper_accounts').fetchone())
        self.ledger.initialize()
        with self.store.db:
            self.store.db.execute('UPDATE paper_accounts SET initial_cents=50000000')
        with self.assertRaises(ValueError):
            finance.account_withdrawal_tier(self.store, 1)
