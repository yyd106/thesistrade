"""Offline fault injection. Prices, factors and dates are fixtures, never vendor observations."""
import json
import tempfile
import unittest
import urllib.error
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from ashare import calendar, daily_evidence, market_context, sources
from ashare.storage import Store, digest

AT = '2026-12-11T12:00:00+00:00'
END = '2026-12-11'
CUTOFF = '2026-12-12'
SYMBOL = 'sh600001'


def bars():
    day, rows = date.fromisoformat(END), []
    while len(rows) < 120:
        if calendar.trading_day(day):
            rows.append([day.isoformat(), '10', '10', '11', '9', '16'])
        day -= timedelta(days=1)
    return rows[::-1]


QFQ = bars()
PLAIN = [[d, '20', '20', '22', '18', v] for d, *_, v in QFQ[:-30]] + QFQ[-30:]


def factors(symbol, rows=None):
    if rows is None:
        rows = [{'d': QFQ[-30][0], 'f': '1'}, {'d': '2000-01-01', 'f': '2.0'}]
    return (f'var {symbol}qfq=' + json.dumps({'total': len(rows), 'data': rows}) + ';').encode()


def tencent(url, **kwargs):
    symbol = parse_qs(urlsplit(url).query)['param'][0].split(',')[0]
    if symbol == market_context.BENCHMARK['symbol']:
        return sources.tencent_wrap(symbol, 'day', QFQ)
    adjusted = url.endswith(',qfq')
    return sources.tencent_wrap(symbol, 'qfqday' if adjusted else 'day', QFQ if adjusted else PLAIN)


def offline(url, **kwargs):
    raise urllib.error.HTTPError(url, 501, 'fixture', {}, None)


def sina(url, **kwargs):
    parts = urlsplit(url)
    if parts.hostname == 'money.finance.sina.com.cn':
        symbol = parse_qs(parts.query)['symbol'][0]
        rows = QFQ if symbol == market_context.BENCHMARK['symbol'] else PLAIN
        return json.dumps([dict(day=d, open=o, close=c, high=h, low=l, volume=int(v)*100)
                           for d,o,c,h,l,v in rows[-90:]]).encode()
    if parts.hostname == 'finance.sina.com.cn':
        return factors(parts.path.split('/')[-2])
    return offline(url)


class DailyEvidence(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        self.addCleanup(self.store.close)
        for module in (sources, market_context, daily_evidence):
            self.enterContext(patch.object(module, 'now', return_value=AT))
        with self.store.db:
            for run in ('r1', 'r2'):
                self.store.db.execute("INSERT INTO runs(id,job_key,kind,started_at,status) VALUES(?,?,'cycle',?,'RUNNING')",
                                      (run, run, AT))
        self.cfg = {'comparison_peers': {SYMBOL: [{'symbol':'sz000001', 'name':'示例'}]}}

    def populate(self, cfg, items):
        with patch.object(sources, 'fetch', side_effect=tencent) as fetch, \
             patch('ashare.universe.company_targets', return_value=items):
            market_context.collect_comparisons(self.store, 'r1', cfg)
            for item in items:
                sources.collect_history(self.store, 'r1', item['symbol'], cfg)
        self.assertTrue(all(',day,,,120,' in call.args[0] for call in fetch.call_args_list))

    def components(self, run='r2'):
        return {r[0]: json.loads(r[1]) for r in self.store.db.execute(
            "SELECT resource_key,detail FROM data_attempts WHERE source='daily_component' AND run_id=?", (run,))}

    def test_example_watchlist_primary_and_501_match_using_current_sina_factors(self):
        cfg = json.loads((Path(__file__).resolve().parents[1] / 'config.example.json').read_text())
        items = cfg['watchlist']
        self.populate(cfg, items)
        with patch.object(sources, 'fetch', side_effect=sina):
            for item in items:
                symbol = item['symbol']
                with self.subTest(symbol=symbol):
                    sources.collect_history(self.store, 'r2', symbol, cfg)
                    rows = list(self.store.db.execute(
                        'SELECT raw_path,payload FROM market_features WHERE symbol=? ORDER BY run_id', (symbol,)))
                    self.assertEqual(len(rows), 2)
                    primary, backup = [market_context.parse((self.store.root / row[0]).read_bytes(), symbol, CUTOFF)
                                       for row in rows]
                    self.assertEqual(primary, backup)
                    a, b = [json.loads(row[1]) for row in rows]
                    self.assertEqual(b['qfq_source'], 'sina_daily')
                    self.assertEqual(a['unadjusted']['bars'], b['unadjusted']['bars'])
                    self.assertEqual(b['unadjusted']['bars'][-31][2], '20')
                    self.assertEqual(b['ma60'], '10.00')
                    self.assertFalse(b['market_context']['缺口'])
                    for other in b['market_context']['市场与行业对照']:
                        self.assertEqual(other['行情来源'], 'sina_daily')
                        self.assertEqual(other['60日']['截止日'], END)
        records = self.components()
        self.assertEqual(set(records), {'QFQ_SNAPSHOT', 'UNADJUSTED'})
        self.assertEqual(records['QFQ_SNAPSHOT']['overlap'], 90)
        self.assertTrue((self.store.root / records['QFQ_SNAPSHOT']['factor_path']).is_file())
        for value in records.values():
            self.assertEqual(digest((self.store.root / value['vendor_path']).read_bytes()), value['vendor_hash'])

    def test_unpaired_component_never_publishes_a_feature_or_invents_adjustment(self):
        for adjusted, run in ((True, 'r1'), (False, 'r2')):
            def partial(url, **kwargs):
                if 'gtimg.cn' in url and adjusted == url.endswith(',qfq'):
                    return tencent(url)
                if 'gtimg.cn' in url and not adjusted:
                    return sources.tencent_wrap(SYMBOL, 'day', PLAIN)
                return offline(url)
            with patch.object(sources,'fetch',side_effect=partial), self.assertRaises((ValueError, OSError)):
                sources.collect_history(self.store, run, SYMBOL)
            self.assertEqual(set(self.components(run)), {'QFQ_SNAPSHOT' if adjusted else 'UNADJUSTED'})
        self.assertFalse(self.store.db.execute("SELECT 1 FROM source_checks WHERE source='daily_bars'").fetchone())

    def test_future_duplicate_missing_invalid_or_wrong_exchange_factors_rejected(self):
        for raw in (factors('sz600001'), factors(SYMBOL)+b'alert(1)', factors(SYMBOL,[]),
                    factors(SYMBOL,[{'d':END,'f':'1'}]), factors(SYMBOL,[{'d':CUTOFF,'f':'1'}]),
                    factors(SYMBOL,[{'d':END,'f':'1'},{'d':END,'f':'1'}]),
                    factors(SYMBOL,[{'d':END,'f':'1'},{'d':'2020-01-01','f':'NaN'}]),
                    factors(SYMBOL,[{'d':END,'f':'1'},{'d':'2020-01-01','f':'0'}])):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                daily_evidence.adjusted_bars(raw, SYMBOL, PLAIN, END)

    def test_revised_factor_or_new_action_cannot_reuse_old_reference(self):
        self.populate(self.cfg, [{'symbol':SYMBOL}])
        for action in (False, True):
            if action:
                self.store.add_document(symbol=SYMBOL, kind='announcement_metadata', title='年度权益分派实施公告',
                    source='cninfo', url='https://static.cninfo.com.cn/demo', published_at=AT,
                    first_seen_at='2026-12-11T12:01:00+00:00', ready_at='2026-12-11T12:01:00+00:00',
                    pages=[(1,'公告')], raw_path='fixture', cloud_allowed=True)
            def fetch(url, **kwargs):
                if not action and url.endswith('qfq.js'):
                    return factors(SYMBOL).replace(b'2.0"', b'2.2"')
                return sina(url)
            with patch.object(sources,'fetch',side_effect=fetch), \
                 patch.object(daily_evidence, 'now', return_value='2026-12-11T12:02:00+00:00'), \
                 self.assertRaises(urllib.error.HTTPError):
                sources.collect_history(self.store, 'r2', SYMBOL, self.cfg)
            self.assertEqual(set(self.components()), {'UNADJUSTED'})
            self.assertFalse(self.store.db.execute("SELECT 1 FROM market_features WHERE run_id='r2'").fetchone())

    def test_stale_or_mismatched_bars_are_unusable(self):
        for bad in (QFQ[:-1], QFQ[:100]+QFQ[101:], QFQ[:-1]+[[END,'10','10.02','11','9','16']]):
            def fetch(url, **kwargs):
                if 'gtimg.cn' in url:
                    return sources.tencent_wrap(SYMBOL, 'qfqday', bad) if url.endswith(',qfq') else tencent(url)
                return offline(url)
            with patch.object(sources,'fetch',side_effect=fetch), self.assertRaises(ValueError):
                sources.collect_history(self.store,'r1',SYMBOL,self.cfg)

    def test_only_the_factor_resource_is_allowed_and_no_script_is_evaluated(self):
        root = 'https://finance.sina.com.cn/realstock/company/'
        sources.check_url(root + 'sz000001/qfq.js')
        for path in ('sz000001/hfq.js', 'sz000001/qfq.js?alt=1', 'sz000001/../qfq.js', 'other/qfq.js'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                sources.check_url(root + path)

    def test_both_series_missing_same_trading_day_are_not_a_valid_pair(self):
        with self.assertRaisesRegex(ValueError,'缺口'):
            sources._check_pair(QFQ[:100] + QFQ[101:], PLAIN[:100] + PLAIN[101:])

    def test_501_can_fall_back_to_shorter_verified_tencent_window(self):
        def short_only(url, **kwargs):
            if ',120,' in url:
                return offline(url)
            self.assertIn(',90,', url)
            return tencent(url)
        with patch.object(sources, 'fetch', side_effect=short_only):
            raw, source, error = sources.qfq_daily(self.store, 'r1', SYMBOL, CUTOFF)
        self.assertIsNone(error)
        self.assertEqual(source, 'tencent_daily')
        self.assertEqual(json.loads(raw)['data'][SYMBOL]['qfqday'], QFQ[-90:])

    def test_no_independent_reference_never_labels_raw_as_qfq(self):
        with patch.object(sources, 'fetch', side_effect=sina) as fetch:
            raw, source, _ = sources.qfq_daily(self.store,'r1',SYMBOL,CUTOFF)
        self.assertIsNone(raw)
        self.assertIsNone(source)
        self.assertFalse(any('sina.com' in c.args[0] for c in fetch.call_args_list))

    def test_stale_or_raw_peer_cannot_confirm_coverage(self):
        def raw_only(url, **kwargs):
            if 'sz000001' in url:
                return sources.tencent_wrap('sz000001','day',PLAIN)
            return tencent(url)
        with patch.object(sources,'fetch',side_effect=raw_only), \
             patch('ashare.universe.company_targets',return_value=[{'symbol':SYMBOL}]):
            market_context.collect_comparisons(self.store,'r1',self.cfg)
        row = self.store.db.execute(
            "SELECT status FROM data_attempts WHERE source='comparison_series' AND resource_key='sz000001'").fetchone()
        self.assertEqual(row[0], 'FAILED')
