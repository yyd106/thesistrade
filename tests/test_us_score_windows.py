"""Fixed US close windows and read-only screening of prior, potentially shifted scores."""
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from ashare import evaluation as ev, quick_diagnostics, research_retention, selfcheck, weekly
from ashare.storage import Store
from ashare.us_score_windows import audit, expected_window
from test_config import load_config


class USWindowTests(unittest.TestCase):
    created = '2026-08-03T12:00:00+00:00'
    at = '2026-09-23T11:00:00+00:00'
    later = '2026-09-24T11:00:00+00:00'
    symbol = 'US:XYZ'
    dates = ['2026-08-04', '2026-08-05', '2026-08-06', '2026-08-07', '2026-08-10', '2026-08-11']

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.addCleanup(self.store.close)
        self.cfg = load_config(Path(__file__).resolve().parents[1] / 'config.example.json')
        self.cfg.update(data_dir=tmp.name, evaluation_horizon_days=5)
        self.bars = [{'date': d, 'price_micros': 100000000} for d in self.dates]
        self.bars[-1]['price_micros'] = 90000000
        with self.store.db:
            ev.register_global(self.store, self.cfg, 'g1', self.symbol, self.created,
                               {'analysis': {'stance': 'LONG'}, 'holding_days': 5})

    def prices(self, bars, checked_at=None, **metadata):
        with self.store.db:
            self.store.db.execute('INSERT OR REPLACE INTO global_market VALUES(?,?,?)',
                                  (self.symbol, checked_at or self.at, json.dumps({'bars': bars, **metadata})))

    def old_score(self, method=ev.SCORE_METHOD, at=None, score=None):
        payload = json.dumps(score or {'entry_date': '2026-09-15', 'exit_date': '2026-09-22', 'return_bps': 1000})
        with self.store.db:
            self.store.db.execute('INSERT INTO signal_scores VALUES(?,?,?,?,?)',
                                  ('global:g1', method, 'SCORED', payload, at or self.at))
        return payload

    def test_truncated_rolling_history_cannot_invert_return(self):
        days = [date(2026, 8, 4) + timedelta(days=i) for i in range(126)]
        prices = [{'date': d.isoformat(), 'price_micros': 100000000} for d in days if d.weekday() < 5]
        prices[5]['price_micros'] = 90000000
        prices[-55]['price_micros'] = 110000000
        at = '2026-12-09T11:00:00+00:00'
        self.prices(prices[-60:], at)
        self.assertEqual(ev.score(self.store, self.cfg, at), {'scored': 0, 'pending': 0, 'unscorable': 1})
        self.assertEqual(ev.registry_counts(self.store), {'global:UNSCORABLE': 1})
        self.assertFalse(ev.load(self.store, 'global'))
        self.prices(prices, at)
        self.assertEqual(ev.score_quick(self.store, self.cfg, at)['scored'], 1)
        quick = ev.load(self.store, 'global', method=ev.QUICK_SCORE_METHOD)[0]['score']
        self.assertEqual((quick['window_dates'], quick['return_bps']), (self.dates, -1000))
        self.assertFalse(quick['approval_eligible'])

    def test_missing_duplicate_invalid_or_future_data_wait_for_complete_history(self):
        extra = [{'date': '2026-08-12', 'price_micros': 120000000}]
        for bars in (self.bars[1:] + extra, self.bars[:2] + self.bars[3:] + extra,
                     self.bars[:-1] + extra, self.bars + self.bars[1:2],
                     [*self.bars[:3], dict(self.bars[3], price_micros=0), *self.bars[4:]]):
            self.prices(bars)
            self.assertEqual(ev.score(self.store, self.cfg, self.at)['pending'], 1)
            self.assertEqual(ev.score_quick(self.store, self.cfg, self.at)['pending'], 1)
        self.prices(self.bars, '2026-08-11T19:59:59+00:00')
        self.assertEqual(ev.score(self.store, self.cfg, self.at)['pending'], 1)
        self.prices(self.bars, history_status='MISSING')
        self.assertEqual(ev.score(self.store, self.cfg, self.at)['pending'], 1)
        self.prices(self.bars, self.later)
        self.assertEqual(ev.score(self.store, self.cfg, self.at)['pending'], 1)
        self.assertEqual(ev.score(self.store, self.cfg, self.later)['scored'], 1)
        result = ev.load(self.store, 'global')[0]['score']
        self.assertEqual((result['window_dates'], result['return_bps']), (self.dates, -1000))

    def test_calendar_skips_holiday_preserves_anchor_and_unknown_calendar_is_not_scored(self):
        row = {'created_at': '2026-09-04T10:00:00+00:00', 'as_of_day': '2026-09-01', 'horizon_days': 1}
        self.assertEqual(expected_window(row), ('2026-09-08', '2026-09-09'))
        self.assertEqual(expected_window(dict(row, as_of_day='2026-09-09')), ('2026-09-10', '2026-09-11'))
        self.assertIsNone(expected_window(dict(row, as_of_day='2099-01-01')))
        self.assertIsNone(expected_window(dict(row, as_of_day=None)))

    def test_legacy_is_preserved_but_retired_from_reports_and_selfcheck(self):
        old = self.old_score()
        self.old_score(ev.QUICK_SCORE_METHOD, score={'entry_date': self.dates[0], 'exit_date': self.dates[-1]})
        self.assertEqual(selfcheck.outcomes(self.store, self.at)[0]['status'], 'AWAITING_SCORE')
        self.assertEqual(ev.registry_counts(self.store), {'global:OPEN': 1})
        self.assertIn('g1', research_retention.protected_sources(self.store.db, self.at)['global_plans'])
        self.assertEqual(audit(self.store, self.created)['screened'], 0)
        self.prices(self.bars)
        for score in (ev.score, ev.score_quick):
            self.assertEqual(score(self.store, self.cfg, self.at)['scored'], 1)
            self.assertEqual(score(self.store, self.cfg, self.at)['scored'], 0)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM signal_scores').fetchone()[0], 4)
        self.assertEqual(self.store.db.execute('SELECT score_json FROM signal_scores WHERE method=?',
                                               (ev.SCORE_METHOD,)).fetchone()[0], old)
        self.assertEqual(selfcheck.outcomes(self.store, self.later)[0]['score']['return_bps'], -1000)
        self.assertEqual(ev.registry_counts(self.store), {'global:SCORED': 1})
        self.assertNotIn('g1', research_retention.protected_sources(self.store.db, self.at)['global_plans'])
        diagnostic = quick_diagnostics.collect(self.store, self.cfg, self.later)
        for key, method in [('primary', ev.US_SCORE_METHOD), ('quick', ev.US_QUICK_SCORE_METHOD)]:
            self.assertEqual(diagnostic[key]['us_method'], method)
            self.assertEqual(diagnostic[key]['coverage']['observation_through'], self.dates[-1])
            self.assertEqual(diagnostic[key]['groups']['global_stance']['LONG']['daily']['n'], 1)
        report = weekly.collect(self.store, self.cfg, self.later)
        self.assertEqual(report['registry']['scored_this_week'], 1)
        audit_result = report['registry']['us_window_audit']
        self.assertEqual((audit_result['screened'], audit_result['shifted'], audit_result['endpoints_match']), (2, 1, 1))
        self.assertEqual(audit_result['examples'][0]['expected'], [self.dates[0], self.dates[-1]])
        self.assertIn('错窗 1 条', weekly.markdown(report))

    def test_portfolio_us_symbol_uses_the_same_anchored_sessions(self):
        with self.store.db:
            ev.register_portfolio(self.store, self.cfg, 'p', self.created, {'decisions': [
                {'route': 'global', 'symbol': self.symbol, 'qty': 1, 'key': 'global:' + self.symbol,
                 'action': 'HOLD', 'target_bps': 0}]}, historical=True)
        self.prices(self.bars[1:] + [{'date': '2026-08-12', 'price_micros': 120000000}])
        self.assertEqual(ev.score(self.store, self.cfg, self.at)['pending'], 2)
        self.prices(self.bars)
        self.assertEqual(ev.score(self.store, self.cfg, self.at)['scored'], 2)
        self.assertEqual(ev.load(self.store, 'portfolio')[0]['score']['method'], ev.US_SCORE_METHOD)

    def test_malformed_legacy_dates_are_unknown_not_a_match(self):
        self.old_score(score={'entry_date': self.dates[0]})
        before = self.store.db.total_changes
        self.assertEqual(audit(self.store, self.later)['unknown'], 1)
        self.assertEqual(self.store.db.total_changes, before)
