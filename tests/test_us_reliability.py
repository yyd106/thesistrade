"""US operational safety, using synthetic quotes and SEC filings only."""
import json
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from ashare import global_market, global_research, sec_source, strategy_export, us_calendar, us_company
from ashare.model import ModelRouteUnavailable
from ashare.storage import Store, normalize_time
from us_company_fixtures import issuer_data, us_bars


def at(hm):
    return normalize_time('2026-12-11T' + hm + ':00+08:00')


class USReliability(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.addCleanup(self.store.close)
        self.symbol = 'US:ABC'
        self.config = {'manual_stock_scope': True, 'watchlist': [], 'model_enabled': True,
                       'model_timeout_seconds': 90, 'manual_us_stocks': [{'symbol': self.symbol, 'name': 'Test'}],
                       'investment_policy': 'days_cash_v1', 'research_reuse_hours': 24}
        self.bars = us_bars('2026-12-10')

    def test_daylight_savings_holidays_and_early_close(self):
        self.assertIsNone(us_calendar.session_bounds('2025-01-09'))
        self.assertIsNone(us_calendar.session_bounds('2026-11-26'))
        self.assertEqual(us_calendar.session_bounds('2026-11-27')[1].hour, 13)
        self.assertEqual(us_calendar.session_bounds('2028-07-03')[1].hour, 13)
        self.assertEqual(us_calendar.prior_close('2026-11-27T17:59:59Z').day, 25)
        self.assertEqual(us_calendar.prior_close('2026-11-27T18:00:00Z').day, 27)
        self.assertEqual(us_calendar.first_close_after('2026-11-27T18:00:00Z').day, 30)
        self.assertEqual(us_calendar.first_close_after('2026-03-06T21:00:00Z').isoformat(),
                         '2026-03-09T16:00:00-04:00')
        with self.assertRaises(ValueError):
            us_calendar.session_bounds('2029-01-02')
        self.assertFalse(us_calendar.covers_session('2029-01-02T10:00:00Z', '2029-01-02T22:00:00Z'))

    def test_valuation_requires_real_last_close_and_verified_fx(self):
        def ready(now, observed, fx=None):
            q = {'price_micros': 10**8, 'fx_micros': 7000000, 'observed_at': normalize_time(observed),
                 'first_seen_at': normalize_time(observed), 'fx_at': normalize_time(fx or observed),
                 'payload_json': '{"session": {"start": 1, "end": 2}}'}
            return global_market.us_valuation_ready(q, normalize_time(now))
        self.assertTrue(ready('2026-11-27T14:29:00Z', '2026-11-25T21:00:00Z'))
        self.assertFalse(ready('2026-11-27T14:30:00Z', '2026-11-25T21:00:00Z'))
        self.assertTrue(ready('2026-11-27T14:31:00Z', '2026-11-27T14:30:00Z'))
        self.assertFalse(ready('2026-11-27T14:31:00Z', '2026-11-27T14:30:00Z', '2026-11-27T12:00:00Z'))
        self.assertTrue(ready('2026-11-30T14:29:00Z', '2026-11-27T18:00:00Z'))
        self.assertFalse(ready('2026-11-30T14:29:00Z', '2026-11-27T17:59:59Z'))
        self.assertFalse(ready('2026-11-30T14:29:00Z', '2026-11-27T18:00:00Z', '2026-11-25T21:00:00Z'))

    def test_missing_duplicate_disordered_and_stale_bars(self):
        b = self.bars
        self.assertIsNone(global_market.history_problem(b, at('20:00')))
        for bad in (b[:-1], b[:2] + b[3:], b[:3] + b[2:], b[:2] + b[2:4][::-1] + b[4:],
                    b[:-1] + [{**b[-1], 'price_micros': 0}], us_bars('2025-11-07')):
            self.assertTrue(global_market.history_problem(bad, at('20:00')))

    def test_bad_history_cannot_be_cached_under_request_date_or_unlock_model(self):
        bars = us_bars('2025-11-07')
        clock = at('20:00')
        def fetch(url):
            rate = 'CNY' in url
            meta = {'symbol': 'CNY=X' if rate else 'ABC', 'currency': 'CNY' if rate else 'USD',
                    'regularMarketPrice': 7 if rate else 99, 'instrumentType': 'EQUITY',
                    'regularMarketTime': datetime.fromisoformat(clock).timestamp()}
            raw = {'meta': meta, 'timestamp': [datetime.fromisoformat(b['date'] + 'T20:00:00+00:00').timestamp()
                                               for b in bars],
                   'indicators': {'quote': [{'close': [1] * len(bars)}]}}
            return {'chart': {'result': [raw]}}
        with patch.object(global_market, 'now', return_value=clock):
            result = global_market.refresh(self.store, [self.symbol], clock, fetch, True, listed_adrs={self.symbol})
        self.assertEqual(result['status'], 'PARTIAL')
        daily = json.loads(self.store.db.execute('SELECT payload_json FROM global_market').fetchone()[0])
        self.assertEqual(daily['history_status'], 'MISSING')
        self.assertEqual(daily['history_requested_on'], '2026-12-11')
        self.assertEqual(daily['history_last_session'], '2025-11-07')
        self.assertIsNone(daily['full_history_date'])
        self.assertIsNotNone(global_market.latest(self.store, self.symbol, clock))
        self.assertEqual(self.research('20:01')['model_calls'], 0)
        self.assertIsNone(self.plan('20:01')['levels'])
        self.seed(bars)  # Replay a pre-fix cached payload stamped OK.
        self.assertEqual(self.research('20:02')['model_calls'], 0)

    def seed(self, bars=None, symbol=None):
        payload = {'status': 'OK', 'history_status': 'OK', 'bars': self.bars if bars is None else bars}
        with self.store.db:
            self.store.db.execute('INSERT OR REPLACE INTO global_market VALUES(?,?,?)',
                                  (symbol or self.symbol, at('08:05'), json.dumps(payload)))

    def research(self, hm, *, company=None, fail=False, wait=False):
        def model(*args):
            if fail:
                raise ModelRouteUnavailable()
            return {'stance': 'WAIT' if wait else 'LONG', 'holding_days': 5, 'thesis': 'synthetic',
                    'counterpoints': ['risk'], 'evidence_ids': ['F'], 'next_checks': []}
        with patch.object(us_company, 'dossier', return_value=company or issuer_data(self.symbol)), \
                patch.object(self.store, 'search', return_value=[{'evidence_id': 'F'}]), \
                patch('ashare.research.record_build', return_value={'build_id': 'synthetic'}):
            return global_research.run(self.store, self.config, at(hm), model_fn=model, fetch_quotes=False)

    def plan(self, hm):
        return json.loads(global_research.active_plan(self.store, self.symbol, at(hm))['payload_json'])

    def test_evening_renewal_preserves_original_study_and_discloses_execution(self):
        self.seed()
        self.assertEqual(self.research('08:50')['model_calls'], 1)
        self.assertEqual(self.research('12:30')['model_calls'], 0)
        self.assertEqual(self.research('20:25')['model_calls'], 0)
        row = global_research.active_plan(self.store, self.symbol, at('22:30'))
        self.assertTrue(us_calendar.covers_session(at('22:30'), row['valid_until']))
        payload = self.plan('22:30')
        self.assertEqual(payload['kind'], 'PAPER_TRADE')
        self.assertEqual(payload['analysis_as_of'], at('08:50'))
        self.assertEqual(payload['analysis_finished_at'], at('08:50'))
        self.assertIn('低于区间下限', payload['formula'])
        report = '\n'.join(strategy_export._stock_reports(
            {'decisions': [], 'research': {'global_plans': [{'record': row}]}}))
        self.assertIn('美元参考价不直接触发卖出', report)
        self.assertIn('人民币持仓成本', report)

    def test_short_lived_study_requires_new_analysis_not_extended_lease(self):
        self.seed()
        self.config['research_reuse_hours'] = 14
        self.research('08:50')
        self.assertEqual(self.research('20:25')['model_calls'], 1)
        self.assertEqual(self.plan('22:30')['analysis_as_of'], at('20:25'))

    def test_sec_failures_distinct_from_model_wait_and_no_private_contact(self):
        self.seed()
        for i, state in enumerate(('SEC_DISABLED', 'SEC_CONTACT_REQUIRED', 'SEC_FETCH_FAILED',
                                   'SEC_PARSE_OR_STORAGE_FAILURE', 'PARTIAL', 'MISSING')):
            hm = '09:0' + str(i)
            info = {'status': state, 'source_status': 'READY' if state == 'MISSING' else state}
            self.assertEqual(self.research(hm, company=info)['model_calls'], 0)
            self.assertEqual(self.plan(hm)['sec_status'], state)
            self.assertIn(sec_source.status_label(state), self.plan(hm)['blockers'])
        self.assertEqual(self.research('10:00', wait=True)['model_calls'], 1)
        self.assertIn('模型已完成研究，主动观望', self.plan('10:00')['blockers'])
        with patch.object(us_company, 'collect', side_effect=sec_source.SECUnavailable('SEC_NETWORK_FAILURE')):
            packet = us_company.dossier(self.store, self.symbol, at('10:10'), refresh=True,
                                        config={'sec_enabled': True, 'sec_contact_email': 'demo@example.invalid'})
        self.assertEqual(packet['source_status'], 'SEC_FETCH_FAILED')
        self.assertNotIn('demo@example.invalid', json.dumps(packet))

    def test_route_failure_stops_batch_without_repeated_calls(self):
        self.seed()
        self.seed(symbol='US:XYZ')
        self.config['manual_us_stocks'].append({'symbol': 'US:XYZ', 'name': 'XYZ'})
        result = self.research('08:50', fail=True)
        self.assertEqual(result['model_calls'], 1)
        self.assertEqual(result['failure_code'], 'MODEL_ROUTING_UNAVAILABLE')
        self.assertEqual([p['status'] for p in result['plans']], ['DEFERRED'])

    def test_financial_aliases_revision_conflict_and_fiscal_periods(self):
        row = {'start': '2026-07-01', 'end': '2026-09-30', 'filed': '2026-11-01', 'val': 90, 'form': '10-Q'}
        old = {**row, 'start': '2024-07-01', 'end': '2024-09-30', 'filed': '2024-11-01'}
        facts = {us_company.TAGS['revenue'][0]: {'units': {'USD': [old]}},
                 'Revenues': {'units': {'USD': [row, {**row, 'filed': '2027-01-01', 'val': 999},
                                                  {**row, 'start': '2026-01-01', 'val': 250}]}}}
        def rows():
            return us_company.financial_metrics({'facts': {'us-gaap': facts}}, self.symbol, at('20:00'))[2]['revenue']
        self.assertEqual([v['val'] for v in rows()], [90, 250, 90])
        facts[us_company.TAGS['revenue'][0]]['units']['USD'].append({**row, 'val': 87})
        self.assertTrue(rows()[0]['conflict'])
        facts['Revenues']['units']['USD'].append({**row, 'form': '10-Q/A', 'val': 88})
        self.assertEqual(rows()[0]['val'], 88)
        self.assertNotIn('conflict', rows()[0])
        metrics = issuer_data(self.symbol)['metrics']
        metrics['revenue'] = rows()
        self.assertIn('inconsistent_financial_periods', us_company._financial_gaps(metrics, 'USD', at('20:00')))
        metrics['profit'] = [{**old, 'unit': 'USD'}]
        self.assertIn('stale_financial_period', us_company._financial_gaps(metrics, 'USD', at('20:00')))

    def test_seven_synthetic_issuer_packets_bind_ticker_cik_currency_revision_and_text(self):
        tickers = ('AMZN', 'HPQ', 'INTC', 'NVDA', 'TSLA', 'MRVL', 'TSM')
        # Only TSM's CIK is pinned by the adapter. Other IDs are synthetic.
        mapping = {ticker: {'ticker': ticker, 'cik_str': 1046179 if ticker == 'TSM' else idx}
                   for idx, ticker in enumerate(tickers, 1)}
        cfg = dict(self.config, sec_enabled=True, sec_contact_email='demo@example.invalid',
                   manual_us_stocks=[{'symbol': 'US:' + t, 'name': t} for t in tickers])
        clock = at('20:25')
        for ticker in tickers:
            with self.subTest(ticker=ticker):
                symbol = 'US:' + ticker
                cik = mapping[ticker]['cik_str']
                taxonomy, unit, tags, form = (('ifrs-full', 'TWD', us_company.IFRS_TAGS, '6-K')
                                              if ticker == 'TSM' else ('us-gaap', 'USD', us_company.TAGS, '10-Q'))
                row = {'start': '2026-07-01', 'end': '2026-09-30', 'filed': '2026-11-01', 'form': form, 'val': 100}
                facts = {names[0]: {'units': {unit: [row, {**row, 'form': form + '/A', 'val': 90}]}}
                         for names in tags.values()}
                recent = {'form': [form + '/A'], 'filingDate': [row['filed']],
                          'accessionNumber': [f'{cik:010d}-26-000001'], 'primaryDocument': ['report.htm']}
                sub = {'name': ticker, 'tickers': [ticker], 'cik': f'{cik:010d}', 'filings': {'recent': recent}}
                def fetch(url, **kwargs):
                    if url.endswith('company_tickers.json'):
                        return json.dumps(mapping).encode()
                    if url.endswith(f'/companyfacts/CIK{cik:010d}.json'):
                        return json.dumps({'cik': cik, 'facts': {taxonomy: facts}}).encode()
                    if url.endswith(f'/submissions/CIK{cik:010d}.json'):
                        return json.dumps(sub).encode()
                    self.assertIn(f'/Archives/edgar/data/{cik}/', url)
                    return ('<p>' + ('revenue and cash for ' + ticker + ' ') * 20 + '</p>').encode()
                with patch('ashare.storage.now', return_value=clock):
                    result = us_company.collect(self.store, symbol, clock, fetch, cfg)
                self.assertEqual((result['status'], result['reporting_currency'], result['cik']), ('READY', unit, cik))
                self.assertEqual(result['metrics']['revenue'][0]['val'], 90)
                self.assertEqual(result['filings'][0]['form'], form + '/A')
                original = next(d for d in self.store.documents_as_of(clock, symbol) if d['kind'] == 'company_report')
                self.assertEqual(result['documents'], [original['id']])
                self.assertEqual(result['filings'][0]['url'], original['url'])
                sub['cik'] = '99999999'
                with self.assertRaisesRegex(ValueError, '披露主体不匹配'):
                    us_company.collect(self.store, symbol, clock, fetch, cfg)
