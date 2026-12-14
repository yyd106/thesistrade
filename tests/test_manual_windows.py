import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ashare import manual_windows as windows
from ashare import scheduler, portfolio_strategy
from ashare.cloud_runtime import put
from ashare.storage import Store, normalize_time
from test_config import load_config


def when(day,hour):
    return normalize_time(f'{day}T{hour}:00+08:00')


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.addCleanup(self.store.close)
        self.config = load_config(Path(__file__).resolve().parents[1] / 'config.example.json')
        self.config.update(data_dir=self.tmp.name,manual_stock_scope=True,deployment_role='research',scheduler_enabled=True,
                           watchlist=[{'symbol':'sh600519','name':'测试'}],manual_us_stocks=[{'symbol':'US:AAPL','name':'测试美股'}])
        self.day = '2026-11-25'
        self.morning = when(self.day,'08:00')
        self.key = windows.PREFIX+self.morning

    def test_holiday_saturday_and_open_day_use_beijing_slots_only(self):
        for day,expected in [('2026-10-01', ['20:00']),('2026-11-21',['20:00']),
                             (self.day,['08:00','12:00','20:00'])]:
            with self.subTest(day=day):
                with self.store.db:
                    self.store.db.execute("INSERT OR REPLACE INTO service_state VALUES('last_scan',?)",(when(day,'00:00'),))
                items = scheduler.schedule_due(self.store,self.config,when(day,'20:01'))
                times = [windows.local(at).strftime('%H:%M') for kind,at in items if kind=='cycle']
                self.assertEqual(times,expected)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM jobs WHERE kind='global_research'").fetchone())

    def test_wake_after_open_never_runs_expired_morning_or_legacy_automatic_jobs(self):
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO service_state VALUES('last_scan',?)",(when(self.day,'06:00'),))
            for kind in ('repair','portfolio_strategy','industry_research','dynamic_cycle','global_research'):
                scheduler.enqueue(self.store,kind,self.morning,kind+':legacy')
            scheduler.enqueue(self.store,'slot',self.morning,'slot:keep')
            scheduler.enqueue(self.store,'review',self.morning,'review:keep')
        scheduler.schedule_due(self.store,self.config,when(self.day,'09:30'))
        windows.recover_pending(self.store,when(self.day,'09:30'))
        states = dict(self.store.db.execute('SELECT id,status FROM jobs'))
        self.assertEqual(states[self.key],'MISSED')
        self.assertTrue(all(v=='SKIPPED_CATCHUP' for k,v in states.items() if k.endswith(':legacy')))
        self.assertEqual(states['slot:keep'],'PENDING')
        self.assertEqual(states['review:keep'],'PENDING')
        with self.store.db:put(self.store,'reconnect_pending',self.morning)
        scheduler.schedule_reconnected(self.store,self.config,when(self.day,'09:31'))
        scheduler.schedule_dynamic_due(self.store,self.config,when(self.day,'09:32'))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM jobs WHERE id LIKE 'reconnect:%' OR (kind='dynamic_cycle' AND status='PENDING')").fetchone())
        self.assertIsNone(portfolio_strategy.request(self.store,self.config,self.morning,changed=True))

    def test_restart_requeues_only_same_window_within_budget(self):
        scheduler.enqueue(self.store,'cycle',self.morning,self.key)
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET status='INTERRUPTED',attempts=1,finished_at=? WHERE id=?",(self.morning,self.key))
        windows.recover_pending(self.store,when(self.day,'08:01'))
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs').fetchone()[0],'INTERRUPTED')
        windows.recover_pending(self.store,when(self.day,'08:03'))
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs').fetchall()[0][0],'PENDING')
        with self.store.db:self.store.db.execute("UPDATE jobs SET status='INTERRUPTED',attempts=3 WHERE id=?",(self.key,))
        windows.recover_pending(self.store,when(self.day,'08:05'))
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs').fetchone()[0],'INTERRUPTED')

    def test_paused_window_with_no_checkpoint_can_resume_only_while_current(self):
        scheduler.enqueue(self.store,'cycle',self.morning,self.key,'RUNNING')
        paused = {**self.config,'scheduler_enabled':False}
        worker = scheduler.Scheduler.__new__(scheduler.Scheduler)
        worker.config_path = 'synthetic'
        with patch('ashare.scheduler.load_config',return_value=paused), patch('ashare.scheduler.now',return_value=self.morning), \
             patch('ashare.scheduler.execute',side_effect=AssertionError('paused research must not run')):
            worker.work(dict(self.store.db.execute('SELECT * FROM jobs WHERE id=?',(self.key,)).fetchone()))
        status = lambda: self.store.db.execute('SELECT status FROM jobs WHERE id=?',(self.key,)).fetchone()[0]
        self.assertEqual(status(),'DEFERRED')
        windows.recover_pending(self.store,when(self.day,'08:03'),scheduler_enabled=False)
        self.assertEqual(status(),'DEFERRED')
        windows.recover_pending(self.store,when(self.day,'08:04'))
        self.assertEqual(status(),'PENDING')
        windows.recover_pending(self.store,when(self.day,'09:25'))
        self.assertEqual(status(),'MISSED')

    def run_research(self,us_plan='U1',cloud_status='ACCEPTED',slow_us=False,postcommit_failure=False):
        scheduler.enqueue(self.store,'cycle',self.morning,self.key)
        calls = []
        clock={'at':self.morning}
        def collect(store, config, key, ready):
            from ashare.research import begin_batch
            batch,_ = begin_batch(store,config,key)
            calls.append('collect')
            if windows.local(self.morning).hour==8:self.assertEqual(config.get('_manual_news_market'),'A')
            ready('sh600519')
            return {'batch_id':batch['id'],'status':'READY'}
        def study(symbol,batch):
            calls.append('A')
            with self.store.db:
                self.store.db.execute("INSERT INTO snapshots VALUES('X1',?,?,?,?,?,?)",(batch,symbol,self.morning,self.morning,'test','{}'))
                self.store.db.execute("INSERT INTO studies VALUES('S1','X1',?,?,'SUCCEEDED','{}')",(symbol,self.morning))
                self.store.db.execute("INSERT INTO plans VALUES('A1','S1',?,?,?,'ACTIVE','test','{}')",(symbol,self.morning,when(self.day,'21:00')))
            return {'status':'SUCCEEDED','plan_id':'A1','study_id':'S1'}
        def global_run(store,config,*,only_symbols,window_open):
            self.assertEqual(only_symbols,{'US:AAPL'})
            calls.append('US')
            if slow_us:
                clock['at']=when(self.day,'10:00')
                raise TimeoutError('SEC or market provider unavailable')
            return {'status':'SUCCEEDED','plans':[{'symbol':'US:AAPL','status':'REUSED','plan_id':us_plan}]}
        def portfolio_run(store,config,*,window_key):
            calls.append('portfolio')
            items = [{'route':'watchlist','symbol':'sh600519','source_id':'A1','source_valid_until':when(self.day,'21:00')},
                     {'route':'global','symbol':'US:AAPL','source_id':'U1','source_valid_until':when(self.day,'21:00'),'action':'PAUSE','can_increase':False}]
            with store.db:windows.bind_decision(store,window_key,'D1',items,self.morning)
            if postcommit_failure:
                raise OSError('simulated audit-file write failure after commit')
            return {'status':'SUCCEEDED','decision_id':'D1'}
        def flush(store,config):
            calls.append('flush')
            with store.db:put(store,'last_upload',{'at':self.morning,'bundle_id':'D1','result':{'bundle_id':'D1','status':cloud_status}})
        with patch('ashare.manual_windows.now',side_effect=lambda:clock['at']),patch('ashare.research.collect_batch',side_effect=collect),              patch('ashare.external_news.collect_company_news',side_effect=lambda *a,market:calls.append('news:'+market)), \
             patch('ashare.global_research.run',side_effect=global_run),patch('ashare.portfolio_strategy.run',side_effect=portfolio_run), \
             patch('ashare.cloud_sync.pull'),patch('ashare.cloud_sync.queue_publication'),patch('ashare.cloud_sync.flush',side_effect=flush):
            result = windows.run(self.store,self.config,self.key,study)
        return result,calls

    def test_committed_decision_survives_postcommit_error_and_external_flush(self):
        first,calls = self.run_research(postcommit_failure=True,cloud_status='IGNORED')
        self.assertEqual(first['manual_window']['decision_id'],'D1')
        self.assertEqual(first['manual_window']['stage'],'PUBLISH_PENDING')
        self.assertEqual(calls.count('portfolio'),1)
        with self.store.db:
            put(self.store,'last_upload',{'at':self.morning,'bundle_id':'D1',
                                         'result':{'bundle_id':'D1','status':'ALREADY_RECEIVED'}})
        with patch('ashare.cloud_sync.queue_publication',side_effect=AssertionError):
            second,calls = self.run_research()
        self.assertEqual(second['manual_window']['stage'],'PUBLISHED')
        self.assertEqual(calls,['news:US','US'])

    def test_archived_receipt_matches_decision_and_time_before_reusing(self):
        with self.store.db:
            self.store.db.execute('INSERT INTO portfolio_decisions VALUES(?,?,?,?,?,?)',
                                  ('D1',self.morning,when(self.day,'20:00'),'ACTIVE','v1','{}'))
            put(self.store,'last_upload',{'at':self.morning,'bundle_id':'D2','result':{'bundle_id':'D2','status':'ACCEPTED'}})
        path = self.store.root/'workflow/cloud-sync/D1/receipt.json'
        path.parent.mkdir(parents=True)
        receipt = {'bundle_id':'D1','status':'ACCEPTED','completed_at':self.morning,
                   'received_at':when(self.day,'08:03'),'acknowledged_at':when(self.day,'08:04')}
        path.write_text(json.dumps(receipt))
        self.assertEqual(windows.acknowledged_at(self.store,'D1'),receipt['acknowledged_at'])
        path.write_text(json.dumps({**receipt,'completed_at':when(self.day,'07:59')}))
        self.assertIsNone(windows.acknowledged_at(self.store,'D1'))

    def test_cross_market_sources_publish_once_only_after_both_plans_and_matching_ack(self):
        self.morning = when(self.day,'12:00')
        self.key = windows.PREFIX+self.morning
        result,calls = self.run_research(cloud_status='IGNORED')
        self.assertEqual(calls,['collect','A','US','portfolio','flush'])
        self.assertEqual(result['status'],'DEFERRED')
        self.assertEqual(result['manual_window']['stage'],'PUBLISH_PENDING')
        self.assertNotIn('cloud_ack_at',result['manual_window'])
        result,calls=self.run_research()
        self.assertEqual(calls,['flush'])
        self.assertEqual(result['manual_window']['stage'],'PUBLISHED')
        self.assertEqual(result['manual_window']['plans'],{'A':{'sh600519':'A1'},'US':{'US:AAPL':'U1'}})
        self.assertEqual(result['manual_window']['cloud_ack_at'],self.morning)
        _,calls=self.run_research()
        self.assertEqual(calls,[])

    def test_missing_us_plan_does_not_publish_and_retry_keeps_completed_a_share(self):
        self.morning = when(self.day,'12:00')
        self.key = windows.PREFIX+self.morning
        result,calls=self.run_research(us_plan=None)
        self.assertEqual(calls,['collect','A','US'])
        self.assertEqual(result['status'],'DEFERRED')
        self.assertEqual(result['manual_window']['stage'],'INCOMPLETE_RESEARCH')
        result,calls=self.run_research()
        self.assertEqual(calls,['US','portfolio','flush'])
        self.assertEqual(result['status'],'SUCCEEDED')

    def test_portfolio_commit_requires_same_live_source_for_each_tradable_symbol(self):
        self.run_research()
        with self.assertRaisesRegex(ValueError,'组合未引用'):
            with self.store.db:windows.bind_decision(self.store,self.key,'D2',[],self.morning)
        state = windows.checkpoint(self.store,self.key)
        self.assertEqual(state['decision_id'],'D1')
        self.assertEqual(state['stage'],'PUBLISHED')

    def test_morning_a_ack_is_durable_before_slow_us_provider_and_never_republished(self):
        first,calls = self.run_research(slow_us=True)
        self.assertEqual(calls,['collect','A','portfolio','flush','news:US','US'])
        self.assertEqual(first['status'],'DEFERRED')
        state = first['manual_window']
        self.assertEqual(state['stage'],'US_INCOMPLETE_AFTER_A')
        self.assertEqual(state['a_decision_id'],'D1')
        self.assertEqual(state['a_cloud_ack_at'],self.morning)
        self.assertEqual(state['us_stage'],'INCOMPLETE')
        second,calls = self.run_research()
        self.assertEqual(calls,['US'])
        self.assertEqual(second['manual_window']['a_cloud_ack_at'],self.morning)
        self.assertEqual(second['manual_window']['plans']['US'],{'US:AAPL':'U1'})

    def test_cli_and_api_request_join_existing_slot_or_report_next_slot(self):
        from ashare import pipeline, workflow
        outside = when(self.day,'09:40')
        with patch('ashare.pipeline.now',return_value=outside),patch('ashare.pipeline.run_codex',side_effect=AssertionError):
            self.assertEqual(pipeline.run(self.config)['scheduled_at'],when(self.day,'12:00'))
        with patch('ashare.workflow.now',return_value=outside):
            for kind in windows.WINDOW_COMMANDS:
                self.assertEqual(workflow.execute(self.config,kind)['status'],'WINDOW_INFO')
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM jobs").fetchone())
        first = windows.request(self.store,self.config,self.morning)
        second = windows.request(self.store,self.config,self.morning)
        self.assertEqual(first['job_id'],second['job_id'])
        self.assertTrue(second['reused'])

    def test_morning_us_allow_rejects_entire_decision_transaction(self):
        self.run_research()
        items=[{'route':'watchlist','symbol':'sh600519','source_id':'A1','source_valid_until':when(self.day,'20:00')},
               {'route':'global','symbol':'US:AAPL','source_id':'old','action':'ALLOW','can_increase':True}]
        with self.assertRaisesRegex(ValueError,'晨间美股'):
            with self.store.db:windows.bind_decision(self.store,self.key,'wrong',items,self.morning)
        self.assertEqual(windows.checkpoint(self.store,self.key)['a_decision_id'],'D1')

    def test_twenty_two_a_and_seven_us_opening_acceptance_survives_us_timeout(self):
        from ashare.research import begin_batch
        a_names = [f'sh{600000+i}' for i in range(22)]
        us_names = ['US:AAPL','US:MSFT','US:TSLA','US:NVDA','US:GOOG','US:META','US:AMD']
        self.config.update(watchlist=[{'symbol':s,'name':s} for s in a_names],
                           manual_us_stocks=[{'symbol':s,'name':s} for s in us_names])
        scheduler.enqueue(self.store,'cycle',self.morning,self.key)
        timestamp=[self.morning]
        def batch(store,config,key,ready):
            self.assertEqual(config['_manual_news_market'],'A')
            saved,_=begin_batch(store,config,key)
            for s in a_names:ready(s)
            timestamp[0]=when(self.day,'09:10')
            return {'status':'READY','batch_id':saved['id']}
        def publish(store,config,*,window_key):
            assertions = [{'route':'watchlist','symbol':s,'source_id':'plan-'+s,'source_valid_until':when(self.day,'20:00')} for s in a_names]
            assertions.extend({'route':'global','symbol':s,'action':'PAUSE','can_increase':False,'target_bps':0} for s in us_names)
            with store.db:windows.bind_decision(store,window_key,'D22',assertions,timestamp[0])
            return {'status':'SUCCEEDED','decision_id':'D22'}
        def confirm(store,config):
            receipt={'bundle_id':'D22','status':'ACCEPTED'}
            with store.db:put(store,'last_upload',{'at':timestamp[0],'bundle_id':'D22','result':receipt})
        def timeout(store,config,*,only_symbols,window_open):
            self.assertEqual(only_symbols,set(us_names))
            self.assertEqual(windows.checkpoint(store,self.key)['a_cloud_ack_at'],when(self.day,'09:10'))
            timestamp[0]=when(self.day,'10:05')
            raise TimeoutError
        with patch('ashare.manual_windows.now',side_effect=lambda:timestamp[0]), patch('ashare.research.collect_batch',side_effect=batch), \
             patch('ashare.external_news.collect_company_news'),patch('ashare.global_research.run',side_effect=timeout), \
             patch('ashare.portfolio_strategy.run',side_effect=publish),patch('ashare.cloud_sync.pull'), \
             patch('ashare.cloud_sync.queue_publication'),patch('ashare.cloud_sync.flush',side_effect=confirm):
            result=windows.run(self.store,self.config,self.key,lambda sym,bid:{'status':'SUCCEEDED','plan_id':'plan-'+sym})
        self.assertEqual(result['status'],'DEFERRED')
        self.assertEqual(len(result['manual_window']['plans']['A']),22)
        self.assertEqual(result['manual_window']['plans']['US'],{})
        self.assertLess(result['manual_window']['a_cloud_ack_at'],when(self.day,'09:25'))
