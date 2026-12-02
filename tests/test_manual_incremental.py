import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from ashare import global_research, investment_policy, manual_windows, scheduler, us_company, weekly_operations
from ashare.pipeline import load_config
from ashare.storage import Store, normalize_time


class ManualIncrementalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.addCleanup(self.store.close)
        self.at = normalize_time('2026-11-26T08:00:00+08:00')
        self.symbols = ['US:'+s for s in ('NVDA','TSM','TSLA','HPQ','MRVL','AMZN','INTC')]
        self.config = load_config(Path(__file__).resolve().parents[1]/'config.example.json',configure_model=False)
        self.config.update(data_dir=temp.name,manual_stock_scope=True,watchlist=[],model_enabled=True,
                           investment_policy=investment_policy.VERSION,research_reuse_hours=20,sec_enabled=True,
                           sec_contact_email='test@example.invalid',manual_us_stocks=[{'symbol':s,'name':s} for s in self.symbols])

    def later(self,hours):
        return normalize_time((datetime.fromisoformat(self.at)+timedelta(hours=hours)).isoformat())

    def add(self,symbol,kind,body,index=0):
        return self.store.add_document(symbol=symbol,kind=kind,title=kind,source='SEC',
            url=f'https://example.invalid/{symbol}/{kind}/{index}',published_at=self.at,first_seen_at=self.at,ready_at=self.at,
            pages=[(1,body)],raw_path='synthetic',quality='structured_source',cloud_allowed=True)[0]

    def seed_issuers(self):
        bars = [{'date': f'2026-10-{i:02d}','price_micros':80_000_000+i*1_000_000} for i in range(1,25)]
        for symbol in self.symbols:
            with self.store.db:
                self.store.db.execute('INSERT INTO global_market VALUES(?,?,?)',(symbol,self.at,json.dumps({'status':'OK','bars':bars})))
            self.add(symbol,'us_financial_data',json.dumps({'status':'READY','financial_taxonomy':'ifrs-full','reporting_currency':'TWD'}))
            self.add(symbol,'company_report','Revenue and cash increased. Future cash flow volatility remains a risk.')

    @staticmethod
    def model(prompt,*args):
        packet = json.loads(prompt.split('<DATA>')[1].split('</DATA>')[0])
        evidence = packet['company_dossier']['evidence'][0]
        return {'stance':'LONG','thesis':'Company filing supports cash growth.','holding_days':5,
                'counterpoints':['Risk remains.'],'evidence_ids':[evidence['evidence_id']],'next_checks':[]}

    def test_seven_issuers_unrelated_filings_transient_fields_expiry_and_actual_changes(self):
        self.seed_issuers()
        def cycle(hours):
            return global_research.run(self.store,self.config,self.later(hours),model_fn=self.model,fetch_quotes=False)
        first = cycle(0)
        self.assertEqual(first['model_calls'],7)
        self.assertTrue(all(p['kind']=='PAPER_TRADE' for p in first['plans']),first)
        for i in range(60):
            self.add('MARKET','company_report','revenue '*20 + ' risk '+str(i),i)
        self.add('US:HPQ','company_report','Unmatched terminology outside query.',100)
        with self.store.db:
            self.store.db.execute('UPDATE global_market SET checked_at=?',(self.later(5),))
        self.assertEqual(cycle(6)['model_calls'],0)
        renewed = cycle(13)
        self.assertEqual(renewed['model_calls'],0)
        self.assertEqual({p['status'] for p in renewed['plans']},{'REUSED'})
        for p in renewed['plans']:
            row = self.store.db.execute('SELECT valid_until,payload_json FROM global_plans WHERE id=?',(p['plan_id'],)).fetchone()
            self.assertEqual(row['valid_until'], self.later(20))
            self.assertEqual(json.loads(row['payload_json'])['analysis_as_of'],self.at)
            judgment = self.store.db.execute('SELECT judgment_json FROM signal_registry WHERE id=?',('global:'+p['plan_id'],)).fetchone()
            self.assertIs(json.loads(judgment[0])['renewed'],True)
        self.add('US:NVDA','company_report','Company liquidity and capital expenditure changed following a new revenue segment filing.',123)
        self.assertEqual(cycle(14)['model_calls'],1)
        self.assertEqual(cycle(21)['model_calls'],6)
        counts = weekly_operations.activity(self.store,self.at,self.later(22))['sources_and_steps']['us_company_research']
        self.assertEqual(counts,{'REUSED_ACTIVE':14,'RENEWED_UNCHANGED':7,'SUCCEEDED':14})

    def test_current_fx_failure_and_disabled_sec_visible_and_block_new_trade(self):
        self.seed_issuers()
        self.config['sec_enabled'] = False
        failed = {'status':'DEFERRED','error':'FX unavailable','updated':0}
        with patch('ashare.global_research.refresh',return_value=failed), patch('ashare.global_research.now',return_value=self.at):
            result = global_research.run(self.store,self.config,self.at,model_fn=self.model)
        self.assertEqual(result['model_calls'],0)
        self.assertEqual({p['kind'] for p in result['plans']},{'WAIT'})
        rows = weekly_operations.activity(self.store,self.at,self.later(1))['sources_and_steps']
        self.assertEqual(rows['us_fx'],{'FAILED':1})
        self.assertEqual(rows['us_quote_history'],{'BLOCKED_BY_FX':7})
        self.assertEqual(rows['sec_company'],{'SEC_DISABLED':7})
        self.assertEqual(rows['us_company_research'],{'NOT_NEEDED':7})

    def test_sec_unchanged_revalidation_advances_cache_clock_and_amended_accession_fetches(self):
        symbol = 'US:NVDA'
        day=self.at[:10]
        facts={'cik':1,'facts':{'us-gaap':{tags[0]:{'units':{'USD':[
            {'start':day[:4]+'-01-01','end':day,'filed':day,'form':'10-Q','val':100}]}}
            for tags in us_company.TAGS.values()}}}
        recent={'form':['10-Q'],'filingDate':[day],'accessionNumber':['0000000001-26-000001'],'primaryDocument':['quarter.htm']}
        requests=[]
        def fetch(url,**kwargs):
            requests.append(url)
            if url.endswith('company_tickers.json'):return json.dumps({'0':{'ticker':'NVDA','cik_str':1}}).encode()
            if '/companyfacts/' in url:return json.dumps(facts).encode()
            if '/submissions/' in url:return json.dumps({'name':'Company','tickers':['NVDA'],'filings':{'recent':recent}}).encode()
            return ('<p>'+'Cash and revenue. '*30+url+'</p>').encode()
        with patch('ashare.storage.now',return_value=self.at):
            initial = us_company.collect(self.store,symbol,self.at,fetch_fn=fetch,config=self.config)
        self.assertEqual([u for u in requests if '/Archives/' in u],[initial['filings'][0]['url']])
        requests.clear()
        with patch('ashare.sec_source.Client') as client, patch('ashare.storage.now',return_value=self.later(25)):
            client.return_value.fetch=fetch
            rechecked = us_company.dossier(self.store,symbol,self.later(25),True,self.config)
            self.assertEqual(initial['doc_id'],rechecked['doc_id'])
            self.assertTrue(any('/companyfacts/' in u for u in requests))
            self.assertFalse(any('/Archives/' in u for u in requests))
            requests.clear()
            cached = us_company.dossier(self.store,symbol,self.later(32),True,self.config)
            self.assertEqual(requests,[])
            self.assertEqual(global_research.scoped_company_input({'fundamentals':cached,'evidence':[]}),
                             global_research.scoped_company_input({'fundamentals':rechecked,'evidence':[]}))
            for key,value in {'form':'10-Q/A','filingDate':day,'accessionNumber':'0000000001-26-000002','primaryDocument':'amendment.htm'}.items():
                recent[key].insert(0,value)
            observations = facts['facts']['us-gaap'][us_company.TAGS['revenue'][0]]['units']['USD']
            observations.append({**observations[0], 'form': '10-Q/A', 'val': 90})
            changed = us_company.dossier(self.store,symbol,self.later(50),True,self.config)
            self.assertNotEqual(changed['doc_id'],initial['doc_id'])
            self.assertEqual([u for u in requests if '/Archives/' in u],[changed['filings'][0]['url']])
            self.assertEqual(changed['metrics']['revenue'][0]['val'],90)

    def test_weekly_window_counts_include_rest_scopes_and_exclude_later_completions(self):
        end = normalize_time('2026-11-29T00:00:00+08:00')
        start = normalize_time('2026-11-27T00:00:00+08:00')
        noon = normalize_time('2026-11-27T12:00:00+08:00')
        evening = normalize_time('2026-11-28T20:00:00+08:00')
        for stamp,done in [(noon,noon),(evening,end)]:
            key = scheduler.enqueue(self.store,'cycle',stamp,manual_windows.PREFIX+stamp)
            with self.store.db:
                self.store.db.execute("UPDATE jobs SET status='SUCCEEDED',finished_at=? WHERE id=?",(done,key))
        self.assertEqual(weekly_operations.manual_window_counts(self.store,start,end),{
            '交易日 08:00':{'NO_WINDOW_RECORD':1},'交易日 12:00':{'SUCCEEDED':1},'交易日 20:00':{'NO_WINDOW_RECORD':1},
            '休市或日历未知 20:00':{'NO_DATED_COMPLETION_BY_CUTOFF':1}})

    def test_us_quote_keeps_execution_fresh_and_merges_short_history_once_per_market_date(self):
        from zoneinfo import ZoneInfo
        from ashare import global_market
        ny = ZoneInfo('America/New_York')
        symbol = 'US:NVDA'
        provider_calls=[]
        times=[datetime(2026,11,4,h,m,tzinfo=ny) for h,m in [(12,0),(16,5),(20,0)]]
        next_day=datetime(2026,11,5,8,0,tzinfo=ny)
        clock = [times[0]]
        session_end = datetime(2026,11,4,16,0,tzinfo=ny)
        empty = [False]
        def fetch(url):
            long = 'range=3mo' in url
            stamp = int(clock[0].timestamp())
            if 'CNY%3DX' in url:
                meta = {'symbol':'CNY=X','currency':'CNY','regularMarketPrice':7,'regularMarketTime':stamp}
                return {'chart':{'result':[{'meta':meta}]}}
            provider_calls.append(long)
            quote_stamp = min(stamp,int(session_end.timestamp()))
            meta = {'symbol':'NVDA','currency':'USD','regularMarketPrice':100,'regularMarketTime':quote_stamp,
                    'instrumentType':'EQUITY','currentTradingPeriod':{'regular':{'end':int(session_end.timestamp())}}}
            count = 26 if long else 5
            timestamps = [int((session_end-timedelta(days=i,hours=6)).timestamp()) for i in reversed(range(count))]
            prices = [100-i for i in reversed(range(count))]
            return {'chart':{'result':[{'meta':meta,'timestamp':timestamps,'indicators':{'quote':[{'close':[] if empty[0] else prices}]}}]}}
        def visit(t,history=True):
            clock[0]=t
            stamp = normalize_time(t.isoformat())
            with patch('ashare.global_market.now',return_value=stamp):
                result=global_market.refresh(self.store,[symbol],stamp,fetch=fetch,history=history,listed_adrs={symbol})
            self.assertEqual(result['updated'],1,result)
            return json.loads(self.store.db.execute('SELECT payload_json FROM global_market WHERE symbol=?',(symbol,)).fetchone()[0])
        initial=visit(times[0])
        self.assertEqual(initial['bars'][-1]['date'],'2026-11-03')
        self.assertEqual(len(initial['bars']),25)
        visit(times[0]+timedelta(minutes=1),False)
        closed=visit(times[1])
        self.assertEqual(closed['bars'][-1]['date'],'2026-11-04')
        self.assertEqual(len(closed['bars']),26)
        q=global_market.latest(self.store,symbol,normalize_time(times[1].isoformat()))
        self.assertNotIn('bars',json.loads(q['payload_json']))
        self.assertIn('session',json.loads(q['payload_json']))
        self.assertEqual(visit(times[2])['bars'],closed['bars'])
        self.assertEqual(visit(next_day)['full_history_date'],'2026-11-05')
        self.assertEqual(provider_calls,[True,False,False,False,True])
        empty[0]=True
        missing=visit(next_day+timedelta(hours=1))
        self.assertEqual(missing['bars'],closed['bars'])
        self.assertEqual(missing['history_status'],'MISSING')

    def test_a_reuses_unchanged_issuer_with_29_member_list_after_observation_only_refresh(self):
        from ashare import demo,research
        self.config['watchlist'] = [{'symbol':demo.SYMBOL,'name':'合成股票'}]+[
            {'symbol':f'sz{n:06d}','name':f'企业{n}'} for n in range(1,22)]
        packet=demo.seed(self.store,self.config)
        original=research.study(self.store,self.config,packet,model_fn=demo.research_model(packet),
                                at='2026-09-15T09:01:00+08:00')
        self.assertEqual(original['status'],'SUCCEEDED')
        later=research.make_snapshot(self.store,self.config,demo.SYMBOL,at='2026-09-15T15:00:00+08:00',persist=False)
        for item in (later['stocks'][0]['features']['unadjusted'],later['company_dossier']):
            item.update(fetched_at='2026-09-15T14:59:00+08:00')
        self.assertEqual(research.reusable(self.store,self.config,later)['study']['id'],original['study_id'])
        later['stocks'][0]['features']['unadjusted']['close_cents'] += 2
        self.assertIsNone(research.reusable(self.store,self.config,later))

    def test_weekly_keeps_issuer_of_failed_company_news_and_successful_empty_feed_separate(self):
        from ashare import external_news,research
        batch,_=research.begin_batch(self.store,self.config)
        def query(company):
            if company in ('NVIDIA','Nvidia'):raise ValueError('unavailable')
            return []
        with patch('ashare.external_news.us_company_headlines',side_effect=query), \
             patch('ashare.external_news.now',return_value=self.at),patch('ashare.storage.now',return_value=self.at):
            external_news.collect_company_news(self.store,batch['id'],self.config,market='US')
        counts=weekly_operations.activity(self.store,self.at,self.later(1))['sources_and_steps']['company_news_search']
        self.assertEqual(counts,{'FAILED':1,'OK':6})
        self.assertEqual(weekly_operations.issuer_source_gaps(self.store,self.at,self.later(1)),
            [{'source':'company_news_search','symbol':'US:NVDA','status':'FAILED','count':1}])

    def test_a_share_rechecks_changed_comparison_and_withdrawn_source(self):
        from ashare import demo, research
        from ashare.market_context import BENCHMARK
        self.config['watchlist'] = [{'symbol':demo.SYMBOL,'name':'合成股票'}]
        self.config['comparison_peers'] = {demo.SYMBOL: []}
        seed = demo.seed(self.store,self.config)
        stamp = seed['as_of']
        doc, _ = self.store.add_document(symbol=demo.SYMBOL,kind='company_report',title='补充报告',
            source='fixture',url='https://example.invalid/supplement',published_at=stamp,first_seen_at=stamp,
            ready_at=stamp,pages=[(1,'补充经营信息。')],raw_path='synthetic',cloud_allowed=True)
        features = seed['stocks'][0]['features']
        features['market_context']['市场与行业对照'] = [{'symbol':BENCHMARK['symbol'],
            '20日':{'收益（%）':1}, '获取时间':stamp,'原始资料':'first','来源批次':'batch1','使用方式':'本轮获取'}]
        with self.store.db:
            self.store.db.execute('UPDATE market_features SET payload=? WHERE symbol=?',(json.dumps(features),demo.SYMBOL))
        first = research.make_snapshot(self.store,self.config,demo.SYMBOL,at=stamp)
        original = research.study(self.store,self.config,first,model_fn=demo.research_model(first),
                                  at='2026-09-15T09:01:00+08:00')
        self.assertEqual(original['status'],'SUCCEEDED')
        def snapshot():
            return research.make_snapshot(self.store,self.config,demo.SYMBOL,at='2026-09-15T15:00:00+08:00',persist=False)
        later = snapshot()
        self.assertIn(doc,later['previous_research']['source_ids'])
        compare = later['stocks'][0]['features']['market_context']['市场与行业对照'][0]
        compare.update(获取时间=later['as_of'],原始资料='second',来源批次='batch2',使用方式='复用同交易日历史资料')
        self.assertIsNotNone(research.reusable(self.store,self.config,later))
        compare['20日']['收益（%）'] = -2
        self.assertIsNone(research.reusable(self.store,self.config,later))
        with self.store.db:
            self.store.db.execute('UPDATE documents SET cloud_allowed=0 WHERE id=?',(doc,))
        redacted = snapshot()
        self.assertEqual(redacted['previous_research']['source_ids'],[])
        self.assertIsNone(research.reusable(self.store,self.config,redacted))

    def test_same_second_retry_does_not_duplicate_an_immutable_failed_study(self):
        self.seed_issuers()
        symbol=self.symbols[0]
        def fail(*args):raise TimeoutError('failed')
        def run(stamp,model):
            return global_research.run(self.store,self.config,stamp,model_fn=model,fetch_quotes=False,only_symbols={symbol})
        initial=run(self.at,fail)
        again=run(self.at,fail)
        self.assertEqual((initial['model_calls'],again['model_calls']),(1,0))
        self.assertEqual(again['plans'][0]['status'],'DEFERRED')
        self.assertEqual(initial['plans'][0]['plan_id'],again['plans'][0]['plan_id'])
        self.assertEqual(run(self.later(1),self.model)['plans'][0]['status'],'SUCCEEDED')
