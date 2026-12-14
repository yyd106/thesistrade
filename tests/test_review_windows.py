"""A late valuation and a renewed plan are not known-at-cutoff or new research."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ashare import digest, review, review_checks, review_portfolio, weekly_operations
from ashare.demo import SYMBOL, put_quote
from ashare.storage import Store, normalize_time
from test_config import load_config


class ReviewWindowTests(unittest.TestCase):
    start = normalize_time('2026-12-10T19:30:00+08:00')
    end = normalize_time('2026-12-11T19:30:00+08:00')
    ready = normalize_time('2026-12-11T19:35:00+08:00')
    seen = normalize_time('2026-12-11T19:32:00+08:00')
    at = normalize_time('2026-12-11T10:00:00+08:00')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.addCleanup(self.store.close)
        self.cfg = load_config(Path(__file__).resolve().parents[1] / 'config.example.json')
        self.cfg.update(data_dir=tmp.name, watchlist=[{'symbol': SYMBOL, 'name': '合成'}])

    def checks(self, *facts):
        rows = review_checks.health(self.store, self.cfg, self.start, self.end, self.ready, *facts)
        return {r['check']: r for r in rows}

    def test_after_cutoff_receipt_fails_real_closing_valuation(self):
        q = put_quote(self.store, '2026-12-11T15:00:00+08:00', 1050)
        with self.store.db:
            self.store.db.execute('UPDATE quotes SET first_seen_at=? WHERE id=?', (self.seen, q))
        held = {'symbol': SYMBOL, 'origin': 'watchlist', 'qty': 100, 'cost_cents': 100500}
        opening = review_portfolio.valuation(self.store, None, self.start, self.ready)
        def check(known):
            closing = review_portfolio.valuation(self.store, held, self.end, known)
            facts = {'positions': [{'key': SYMBOL, 'opening': opening, 'closing': closing}]}
            return self.checks(facts)['CHECK_LATE_QUOTE_IN_REVIEW']
        self.assertEqual(check(self.end)['status'], 'INSUFFICIENT')
        result = check(self.ready)
        self.assertEqual((result['status'], result['checked'], result['failures']), ('FAIL', 1, 1))
        self.assertEqual(result['examples'][0]['first_seen_at'], self.seen)

    def test_global_provenance_preserves_frozen_receipt_when_price_repeats(self):
        from ashare.review_presentation import quote_provenance
        position = {'symbol': 'US:XYZ', 'origin': 'global', 'qty': 1000000, 'cost_cents': 70000}
        with self.store.db:
            for source, seen in [('original', self.at), ('repeat', self.seen)]:
                self.store.db.execute('INSERT INTO global_quotes VALUES(?,?,?,?,?,?,?,?)',
                    (source, position['symbol'], self.at, seen, 100000000, 7000000, self.at,
                     json.dumps({'provider': source})))
        frozen = review_portfolio.valuation(self.store, position, self.end, self.end)
        self.assertFalse(frozen['late_quote'])
        found = quote_provenance(self.store, position, frozen, self.ready)
        self.assertEqual((found['quote_source'], found['quote_first_seen_at']), ('original', self.at))
        del frozen['quote_first_seen_at']  # Legacy values retain their known-at search.
        self.assertEqual(quote_provenance(self.store, position, frozen, self.ready)['quote_source'], 'repeat')

    def test_daily_and_48h_boundaries_flow_into_persisted_issue(self):
        daily = {'positions': [{'key': 'watchlist:X', 'opening': {'late_quote': True},
                                'closing': {'late_quote': False}}], 'totals': {}}
        context = {'positions': [{'key': 'global:Y', 'opening': {'late_quote': False},
                                  'closing': {'late_quote': True}}], 'totals': {}}
        with patch('ashare.investment_policy.enabled', return_value=True), \
             patch('ashare.review_portfolio.build', side_effect=[daily, context]):
            review.run_review(self.store, self.cfg, self.end, use_model=False, clock=lambda: self.ready)
        payload = json.loads(self.store.db.execute('SELECT payload_json FROM reviews').fetchone()[0])
        check = next(c for c in payload['consistency_checks'] if c['check'] == 'CHECK_LATE_QUOTE_IN_REVIEW')
        self.assertEqual((check['status'], check['checked'], check['failures']), ('FAIL', 4, 2))
        self.assertEqual([(e['window'], e['boundary']) for e in check['examples']],
                         [('24h', 'opening'), ('48h', 'closing')])
        self.assertEqual(check['by_window']['48h']['closing']['failed'], 1)
        self.assertTrue(self.store.db.execute("SELECT 1 FROM engineering_issues WHERE issue_key=?", (check['check'],)).fetchone())

    def test_missing_legacy_fields_are_not_timely_quotes(self):
        for item in ({'valuation': {'late_quote': False}}, {'opening': {'late_quote': 'false'}},
                     {'closing': {'late_quote': None}}):
            check = self.checks({'positions': [item]})['CHECK_LATE_QUOTE_IN_REVIEW']
            self.assertEqual((check['status'], check['missing']), ('INSUFFICIENT', 2))
        self.assertEqual(self.checks({'positions': []})['CHECK_LATE_QUOTE_IN_REVIEW']['status'], 'NOT_APPLICABLE')

    def test_digest_distinguishes_unknown_from_a_proven_failure(self):
        self.attempt('FAILED')
        with patch('ashare.review_portfolio.build', return_value={'positions': [{'key': 'X'}], 'totals': {}}):
            review.run_review(self.store, self.cfg, self.end, use_model=False, clock=lambda: self.ready)
        summary = digest.review(self.store, self.start, self.end)
        self.assertIn('无法判定', digest.check_name(summary, 'CHECK_LATE_QUOTE_IN_REVIEW'))
        self.assertIn('失败率未知', digest.check_name(summary, 'CHECK_RESEARCH_FAILURE_RATE'))

    def attempt(self, status, detail='', run_id=None, at=None):
        self.store.record_attempt('research_analysis', SYMBOL, status, detail, run_id=run_id, at=at or self.at)

    def test_renewals_and_unclassified_do_not_dilute_failure_denominator(self):
        for i in range(10):
            self.attempt('FAILED' if i < 4 else 'OK', run_id=str(i))
        key = 'CHECK_RESEARCH_FAILURE_RATE'
        self.assertEqual(self.checks()[key]['status'], 'FAIL')
        for _ in range(12):
            self.attempt('OK', weekly_operations.REUSE_DETAIL)
        self.attempt('OK')
        self.attempt('FAILED')
        self.attempt('UNKNOWN', run_id='unknown')
        self.attempt('OK', weekly_operations.REUSE_DETAIL, run_id='contradictory')
        self.attempt('FAILED', run_id='future', at=self.end)
        check = self.checks()[key]
        self.assertEqual((check['status'], check['checked'], check['failed']), ('FAIL', 10, 4))
        weekly = weekly_operations.activity(self.store, self.start, self.end)
        daily = digest.research(self.store, self.cfg, self.start, self.end)
        for section in (weekly, daily, check):
            self.assertEqual((section['renewal_receipts'], section['unclassified_research_receipts']), (12, 4))
        self.assertEqual((daily['research_attempts'], daily['analysis_failures']), (10, 4))
        self.assertEqual(weekly['attempts'], {'research_analysis:OK': 6, 'research_analysis:FAILED': 4})

    def test_unknown_only_insufficient_and_offline_filter_uses_receipts(self):
        self.attempt('FAILED')
        self.assertEqual(self.checks()['CHECK_RESEARCH_FAILURE_RATE']['status'], 'INSUFFICIENT')
        self.attempt('FAILED', run_id='offline', at=self.start)
        self.attempt('OK', run_id='online')
        daily = digest.research(self.store, self.cfg, self.start, self.end, [{'from': self.start, 'to': self.at}])
        self.assertEqual((daily['research_attempts'], daily['research_attempts_offline'],
                          daily['analysis_failures'], daily['analysis_failures_offline']), (2, 1, 1, 1))
