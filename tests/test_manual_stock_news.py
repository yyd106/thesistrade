"""Issuer scope is enforced before fetch, insertion and model dispatch."""
import json
import tempfile
import unittest
from datetime import datetime
from email.utils import format_datetime
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from xml.etree.ElementTree import Element, SubElement, tostring

from ashare import dynamic, dynamic_sources, events, external_news, inbox, industry_research, industry_sources
from ashare import macro, macro_impact, macro_sources, market_context, materiality, news_triage, observation, research
from ashare import us_company, page_display
from ashare.storage import Store, now


class ManualStockNewsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.addCleanup(self.store.close)
        self.at = now()
        self.cfg = {'manual_stock_scope': True, 'watchlist': [{'symbol': 'sh600519', 'name': '贵州茅台'}],
                    'manual_us_stocks': [{'symbol': 'US:AAPL', 'name': 'Apple Inc.'}],
                    'model_enabled': True, 'industry_enabled': True}
        self.store.db.execute("INSERT INTO runs(id,job_key,kind,started_at,status) VALUES('b','b','cycle',?,'RUNNING')", (self.at,))
        self.store.db.commit()

    def feed(self, titles):
        xml = Element('rss')
        channel = SubElement(xml, 'channel')
        for index, title in enumerate(titles):
            item = SubElement(channel, 'item')
            SubElement(item, 'title').text = title
            SubElement(item, 'link').text = f'https://news.google.com/rss/articles/{index}'
            SubElement(item, 'pubDate').text = format_datetime(datetime.fromisoformat(self.at))
        return tostring(xml, encoding='utf-8')

    def sina(self, matched=True):
        from ashare.sources import SH
        clock = datetime.fromisoformat(self.at).astimezone(SH).strftime('%Y-%m-%d %H:%M')
        title = '贵州茅台销售数据' if matched else '无关公司报道'
        html = (f'<title>贵州茅台(600519)个股资讯_新浪财经</title>{clock}&nbsp;'
                f'<a href="https://finance.sina.com.cn/news/test.shtml">{title}</a>'
                f'{clock}&nbsp;<a href="https://cj.sina.cn/n/1">未入选报告</a>')
        return html.encode('gb18030')

    def test_query_only_manually_listed_companies_and_dedupe_before_study(self):
        requests = []
        def fetch(url, **kwargs):
            if urlsplit(url).hostname == 'vip.stock.finance.sina.com.cn':
                requests.append(url.rsplit('/',1)[-1]);return self.sina()
            query = parse_qs(urlsplit(url).query)['q'][0]
            requests.append(query)
            return self.feed(['AAPL earnings update', '贵州茅台销售数据', 'Unrelated headline'])
        with patch('ashare.sources.fetch', side_effect=fetch):
            for _ in range(2):
                external_news.collect(self.store, 'b', self.cfg)
        self.assertCountEqual(requests, ['sh600519.phtml', '"Apple Inc." when:14d'] * 2)
        rows = self.store.db.execute('SELECT symbol, title FROM documents ORDER BY symbol').fetchall()
        self.assertEqual([tuple(r) for r in rows], [('US:AAPL','AAPL earnings update'), ('sh600519','贵州茅台销售数据')])
        view = observation.view(self.store,now(),self.cfg)
        in_view = {i['asset']:[n['title'] for n in i['company_news']] for i in view['items']}
        self.assertEqual(in_view, {'US:AAPL':['AAPL earnings update'],'sh600519':['贵州茅台销售数据']})
        raw = list((self.store.root/'raw').glob('*/*'))
        self.assertEqual(len(raw), 2)
        self.assertFalse(any(b'Unrelated headline' in path.read_bytes() for path in raw))
        self.assertEqual(external_news.company_news_evidence(self.store,'US:AAPL',now())[0]['quality'],'headline_only')
        self.assertFalse(materiality.classify('AAPL Earnings','stock_news_brief')['required'])

    def test_failed_feed_isolated_and_empty_scope_skips_network(self):
        def fetch(url, **kwargs):
            if 'Apple' in url:raise OSError('source unavailable')
            return self.sina(matched=False)
        with patch('ashare.sources.fetch',side_effect=fetch):
            external_news.collect(self.store,'b',self.cfg)
        checks=dict(self.store.db.execute('SELECT symbol,status FROM source_checks'))
        self.assertEqual(checks,{'US:AAPL':'FAILED','sh600519':'OK'})
        with patch('ashare.sources.fetch') as never:
            external_news.collect(self.store,'b',{**self.cfg,'watchlist':[],'manual_us_stocks':[]})
            never.assert_not_called()

    def test_old_wide_news_and_pending_discovery_are_not_consumed(self):
        forbidden = Mock(side_effect=AssertionError('wide network or model call'))
        self.store.add_document(symbol='MARKET',kind='news',title='贵州茅台',source='old-feed',
            url='https://example.org/news',published_at=self.at,pages=[(None,'贵州茅台')],raw_path='old',cloud_allowed=True)
        self.assertEqual(events.routed(self.store,self.cfg,'sh600519',now()),([],[],[]))
        self.assertEqual(dynamic.cycle(self.store,self.cfg,model_fn=forbidden,collect_fn=forbidden)['status'],'DISABLED')
        self.assertEqual(dynamic_sources.collect(self.store,None,None,self.at,forbidden,self.cfg)['added'],0)
        self.assertEqual(macro_sources.collect(self.store,None,None,self.at,forbidden,self.cfg)['added'],0)
        self.assertEqual(macro.select_news(self.store,None,None,self.at,self.cfg),[])
        self.assertEqual(macro.research(self.store,self.cfg,[{'id':'old'}],self.at,forbidden)['events'],[])
        self.assertEqual(news_triage.select(self.store,self.cfg,[{'id':'old'}],self.at,forbidden)[0],[])
        self.assertEqual(macro_impact.review(self.store,self.cfg,self.at,forbidden)['reviewed'],0)
        self.assertEqual(industry_research.run(self.store,self.cfg,model_fn=forbidden,collect_fn=forbidden)['status'],'DISABLED')
        industry_sources.collect(self.store,self.cfg,'b','ai',0,fetch_fn=forbidden)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM dynamic_runs').fetchone()[0],0)
        forbidden.assert_not_called()

    def test_old_observation_inbox_and_offlist_sec_symbol_are_excluded(self):
        with self.store.db:
            self.store.db.execute('INSERT INTO macro_watchlist VALUES(?,?,?,?)',
                                  ('BTC',self.at,self.at,json.dumps({'asset':'BTC'})))
        self.assertEqual({r['asset'] for r in observation.view(self.store,self.at,self.cfg)['items']},
                         {'sh600519','US:AAPL'})
        self.assertEqual(market_context.peers(self.cfg,'sh600519'),[('sz000858','五粮液'),('sz000568','泸州老窖')])
        folder = self.store.root/'inbox'
        folder.mkdir(exist_ok=True)
        (folder/'out.json').write_text(json.dumps({'symbol':'US:MSFT','file':'unread.txt'}))
        inbox.import_inbox(self.store,self.cfg,'b')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM documents').fetchone()[0],0)
        fetch = Mock()
        with self.assertRaisesRegex(ValueError,'名单'):
            us_company.collect(self.store,'US:MSFT',self.at,fetch,config=self.cfg)
        fetch.assert_not_called()
        with self.assertRaisesRegex(ValueError,'名单'):
            research.make_snapshot(self.store,self.cfg,'sz000651',persist=False)

    def test_seven_us_issuer_names_and_false_positives(self):
        from ashare.news_relevance import phrase,ticker
        samples = {'US:AMZN':('Amazon.com raises guidance','AP: Amazon rainforest fires spread'),
                   'US:HPQ':('惠普公司业绩快报','惠普企业推出服务器'),
                   'US:INTC':('英特尔宣布扩产','US intel warns of escalation'),
                   'US:NVDA':('NVIDIA earnings rise','AP: Taiwan chip exports grow'),
                   'US:TSLA':('特斯拉车辆交付','Nikola Tesla coil exhibition'),
                   'US:MRVL':('Marvell Technology reports results','Marvel film earns a record'),
                   'US:TSM':('Taiwan Semiconductor shares gain on chip demand','AP: Taiwan semiconductor exports grow')}
        for symbol,(positive,negative) in samples.items():
            terms = [phrase(n) for n in external_news.US_ISSUERS[symbol]]+[ticker(symbol)]
            with self.subTest(symbol=symbol):
                self.assertTrue(external_news.issuer_headline_match(symbol,positive,terms))
                self.assertFalse(external_news.issuer_headline_match(symbol,negative,terms))
        terms = [phrase(n) for n in external_news.US_ISSUERS['US:TSM']]+[ticker('US:TSM')]
        for positive in ('台积电法说会','TSMC opens plant','Taiwan Semiconductor Manufacturing reports income'):
            self.assertTrue(external_news.issuer_headline_match('US:TSM',positive,terms))

    def test_tsm_dossier_keeps_native_currency_and_publication_cutoff(self):
        row={'filed':'2026-05-01','end':'2025-12-31','form':'20-F','val':100}
        data={'facts':{'ifrs-full':{'Revenue':{'units':{'TWD':[row,{**row,'filed':'2027-06-09','val':999}],
                                                       'USD':[{**row,'val':4}]}}},
                       'us-gaap':{'Revenues':{'units':{'USD':[{**row,'val':3}]}}}}}
        taxonomy,currency,metrics=us_company.financial_metrics(data,'US:TSM','2026-05-05')
        self.assertEqual((taxonomy,currency),('ifrs-full','TWD'))
        self.assertEqual([(r['unit'],r['val']) for r in metrics['revenue']],[('TWD',100)])
        self.assertEqual(us_company.financial_metrics(data,'US:NVDA','2026-05-05')[2]['revenue'][0]['val'],3)

    def test_signed_news_display_excludes_the_old_macro_section(self):
        with patch('ashare.macro.view',side_effect=AssertionError('legacy news projection')):
            packet=page_display.macro_packet(self.store,self.cfg,self.at)
        self.assertEqual(packet['items'],[])
        self.assertEqual(packet['history_items'],[])
        self.assertEqual(packet['archived_items'],[])

    def test_morning_markets_fetch_separately(self):
        with patch('ashare.sources.fetch',return_value=self.sina()) as fetch:
            external_news.collect(self.store,'b',{**self.cfg,'_manual_news_market':'A'})
            self.assertEqual(fetch.call_count,1)
            self.assertIn('sh600519',fetch.call_args.args[0])
        with patch('ashare.sources.fetch',return_value=self.feed(['AAPL quarterly results'])) as fetch:
            external_news.collect_company_news(self.store,'b',self.cfg,market='US')
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(urlsplit(fetch.call_args.args[0]).hostname,'news.google.com')

    def test_migration_requires_a_new_scoped_study_before_a_renewal(self):
        from pathlib import Path
        from ashare import demo, stock_scope
        from ashare.pipeline import load_config
        cfg=load_config(Path(__file__).resolve().parents[1]/'config.example.json',configure_model=False)
        cfg.update(manual_stock_scope=False,data_dir=self.tmp.name,watchlist=[{'symbol':demo.SYMBOL,'name':'合成股票'}],
                   industry_enabled=False,model_enabled=True,research_reuse_hours=20,manual_us_stocks=[])
        first=demo.seed(self.store,cfg)
        old=research.study(self.store,cfg,first,model_fn=demo.research_model(first),at='2026-09-15T09:01:00+08:00')
        self.assertEqual(old['status'],'SUCCEEDED')
        cfg['manual_stock_scope']=True
        fresh=research.make_snapshot(self.store,cfg,demo.SYMBOL,at='2026-09-15T11:00:00+08:00')
        self.assertIsNone(fresh['previous_research'])
        self.assertIsNone(research.reusable(self.store,cfg,fresh))
        new=research.study(self.store,cfg,fresh,model_fn=demo.research_model(fresh),at='2026-09-15T11:01:00+08:00')
        self.assertEqual(new['status'],'SUCCEEDED')
        later=research.make_snapshot(self.store,cfg,demo.SYMBOL,at='2026-09-15T15:00:00+08:00',persist=False)
        candidate=research.reusable(self.store,cfg,later)
        self.assertIsNotNone(candidate)
        renewed=research.renew(self.store,cfg,later,candidate,at='2026-09-15T15:00:00+08:00')
        self.assertEqual(renewed['study_id'],new['study_id'])
        for plan in (new,renewed):
            row=self.store.db.execute('SELECT payload_json FROM plans WHERE id=?',(plan['plan_id'],)).fetchone()
            self.assertEqual(json.loads(row[0])['scope_version'],stock_scope.FEATURE)
