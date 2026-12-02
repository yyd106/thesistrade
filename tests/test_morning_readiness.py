import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from ashare.morning_readiness import morning, period
from ashare.manual_windows import PREFIX


class OpeningChecks(unittest.TestCase):
    day = date(2026,11,24)
    start = '2026-11-24T00:00:00+00:00'
    ready = '2026-11-24T00:20:00+00:00'
    sent = '2026-11-24T00:30:00+00:00'
    end = '2026-11-24T02:00:00+00:00'
    until = '2026-11-24T12:00:00+00:00'
    key = PREFIX + start

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        db = sqlite3.connect(':memory:'); self.addCleanup(db.close)
        self.store = SimpleNamespace(root=Path(tmp.name),db=db)
        db.executescript("""
        create table jobs(id, scheduled_at, started_at, status, result_json);
        create table job_inputs(job_id, payload_json);
        create table portfolio_decisions(id,created_at,valid_until,payload_json);
        create table plans(id,symbol,activated_at,valid_until,payload_json);
        create table global_plans(id,symbol,created_at,valid_until,payload_json);
        create table runs(id, job_key);
        create table data_attempts(id integer primary key,run_id,symbol,source,resource_key,status,checked_at);
        create table batch_stocks(batch_id,symbol,ready_at,checks_json);
        """)
        self.state = {'scheduled_at':self.start,'expected':{'A':['sh600001'],'US':[]},
                      'plans':{'A':{'sh600001':'plan'},'US':{}},'research_only':[],
                      'a_batches':{'sh600001':'batch'},'stage':'PUBLISH_PENDING','decision_id':'version1'}
        db.execute('insert into jobs values(?,?,?,?,?)',(self.key,self.start,self.start,'DONE','{}'))
        db.execute('insert into job_inputs values(?,?)',(self.key,json.dumps(self.state)))
        db.execute('insert into runs values(?,?)',('batch',self.key+':collect:1'))
        checks = [{'source':s,'status':'OK'} for s in ['daily_bars','financials','cninfo_catalog']]
        db.execute('insert into batch_stocks values(?,?,?,?)',('batch','sh600001',self.start,json.dumps(checks)))
        payload = {'basis':{'last_complete_date':'2026-11-23'},'kind':'NO_ENTRY','blockers':['RESEARCH_VETO','TREND_NOT_CONFIRMED']}
        db.execute('insert into plans values(?,?,?,?,?)',('plan','sh600001',self.ready,self.until,json.dumps(payload)))
        decisions = [{'symbol':'sh600001','route':'watchlist','source_id':'plan','action':'PAUSE'}]
        db.execute('insert into portfolio_decisions values(?,?,?,?)',('version1',self.sent,self.until,json.dumps({'decisions':decisions})))
        self.file = self.store.root/'workflow/cloud-sync/version1/receipt.json'
        self.file.parent.mkdir(parents=True)
        self.response = {'bundle_id':'version1','status':'ACCEPTED','completed_at':self.sent,'received_at':self.sent}
        self.file.write_text(json.dumps(self.response))

    def check(self):
        self.store.db.execute('update job_inputs set payload_json=?',(json.dumps(self.state),))
        return morning(self.store,self.day,self.end)

    def test_valid_wait_zero_us_and_boundaries(self):
        self.assertEqual(self.check()['status'],'READY')
        deadline = '2026-11-24T01:25:00+00:00'
        self.assertFalse(period(self.store,self.start,deadline)['days'])
        self.assertEqual(period(self.store,deadline,self.end)['counts'],{'READY':1})

    def test_old_decision_wrong_plan_and_wrong_receipt_never_pass(self):
        self.response['bundle_id']='other'
        self.file.write_text(json.dumps(self.response))
        self.assertIn('NO_TIMED_CLOUD_ACK',self.check()['reasons'])
        self.store.db.execute("update portfolio_decisions set created_at='2026-11-23T12:00:00+00:00',payload_json='{}'")
        row=self.check()
        self.assertIn('NO_CURRENT_DECISION',row['reasons'])
        self.assertEqual(row['unmatched_sources'],['sh600001'])

    def test_critical_gap_or_incomplete_retry(self):
        self.store.db.execute("update batch_stocks set checks_json='[]'")
        self.assertIn('SOURCE_GAP:financials',self.check()['data_gaps']['sh600001'])
        self.state['plans']['A']={}
        self.assertEqual(self.check()['missing_plans'],['sh600001'])

    def test_last_night_or_another_batch_cannot_satisfy_freshness(self):
        self.store.db.execute('update runs set job_key=?',(PREFIX+'yesterday:collect:1',))
        self.assertIn('BATCH_UNVERIFIED',self.check()['data_gaps']['sh600001'])

    def test_input_changes_during_research_leave_opening_incomplete(self):
        self.store.db.execute("update plans set payload_json=json_set(payload_json,'$.blockers',json(?))",
                              (json.dumps(['SOURCE_CHANGED_DURING_RESEARCH']),))
        row = self.check()
        self.assertEqual(row['a_status'],'INCOMPLETE')
        self.assertIn('SOURCE_CHANGED_DURING_RESEARCH',row['data_gaps']['sh600001'])

    def test_configured_company_news_requires_a_dated_matching_lookup_for_each_market(self):
        self.state.update(company_news_enabled=True,batch_id='batch',a_priority=True,a_decision_id='version1')
        self.state['expected']['US'] = ['US:ABC']
        self.state['plans']['US'] = {'US:ABC':'us-plan'}
        self.state['us_rechecked_at'] = {'US:ABC':self.ready}
        self.store.db.execute('insert into global_plans values(?,?,?,?,?)',('us-plan','US:ABC',
                              self.ready,self.until,json.dumps({'model_status':'SUCCEEDED'})))
        self.store.db.execute("insert into data_attempts values(1, 'batch', 'US:ABC', 'company_news_search', '', 'OK', ?)",(self.sent,))
        gaps = self.check()['data_gaps']
        self.assertEqual(gaps,{'sh600001':['SOURCE_GAP:company_news_search'],'US:ABC':['SOURCE_GAP:company_news_search']})
        self.store.db.execute("update batch_stocks set checks_json=json_insert(checks_json,'$[#]',json(?))",
                              (json.dumps({'source':'company_news_search','status':'OK'}),))
        self.store.db.execute('update data_attempts set checked_at=?',(self.ready,))
        self.assertEqual(self.check()['data_gaps'],{})

    def test_missing_and_late_receipt_times(self):
        self.response.pop('received_at')
        self.file.write_text(json.dumps(self.response))
        self.assertIn('NO_TIMED_CLOUD_ACK',self.check()['reasons'])
        self.state.update(stage='PUBLISHED',cloud_ack_at='2026-11-24T01:26:00+00:00')
        self.assertIn('ACK_OBSERVED_AFTER_DEADLINE',self.check()['reasons'])
        self.response['received_at']='2026-11-24T01:24:59+00:00'
        self.file.write_text(json.dumps(self.response))
        self.assertEqual(self.check()['status'],'READY')

    def test_research_only_not_required_in_decision(self):
        self.state['research_only']=['sh600001']
        self.store.db.execute("update portfolio_decisions set payload_json=?", (json.dumps({'decisions':[]}),))
        self.assertEqual(self.check()['status'],'READY')


    def test_us_plan_reuse_requires_in_window_recheck_and_same_source(self):
        self.state['expected']['US'] = ['US:ABC']
        self.state['plans']['US'] = {'US:ABC': 'us-plan'}
        self.state['us_rechecked_at'] = {'US:ABC': self.ready}
        self.store.db.execute('insert into global_plans values(?,?,?,?,?)',
                              ('us-plan','US:ABC','2026-11-23T22:00:00+00:00',self.until,
                               json.dumps({'model_status':'SUCCEEDED'})))
        decisions = [{'route':'watchlist','symbol':'sh600001','source_id':'plan'},
                     {'route':'global','symbol':'US:ABC','source_id':'us-plan'}]
        self.store.db.execute('update portfolio_decisions set payload_json=?',(json.dumps({'decisions':decisions}),))
        self.assertEqual(self.check()['status'],'READY')
        self.state['us_rechecked_at']['US:ABC'] = '2026-11-23T23:59:00+00:00'
        self.assertIn('US_RECHECK_UNVERIFIED',self.check()['data_gaps']['US:ABC'])

    def test_a_priority_cloud_coverage_survives_incomplete_or_later_us_work(self):
        self.state.update(a_priority=True, a_decision_id='version1', a_cloud_ack_at=self.sent, stage='US_INCOMPLETE_AFTER_A')
        self.state['expected']['US'] = ['US:ABC']
        self.file.unlink()
        self.state['started_at']=self.start
        # The last retry concerns US only. Its scheduler start cannot replace the original morning start.
        self.store.db.execute('update jobs set started_at=?', ('2026-11-24T01:15:00+00:00',))
        self.store.db.execute("update portfolio_decisions set payload_json=json_set(payload_json,'$.manual_window',json(?))",
                              (json.dumps({'key':self.key,'a_priority':True}),))
        r = self.check()
        self.assertEqual((r['a_status'],r['research_status'],r['publication_scope']),
                         ('READY','INCOMPLETE','A_ONLY_US_DEFERRED'))
        self.assertEqual(r['missing_plans'],['US:ABC'])
        self.state['plans']['US'] = {'US:ABC':'us-plan'}
        self.store.db.execute('insert into global_plans values(?,?,?,?,?)',('us-plan','US:ABC',
            self.ready,self.until,json.dumps({'model_status':'SUCCEEDED'})))
        self.state['us_rechecked_at']={'US:ABC':'2026-11-24T01:24:59+00:00'}
        r = self.check()
        self.assertEqual((r['research_status'],r['ready_plans'],r['publication_scope']),
                         ('READY',{'A':1,'US':1},'A_ONLY_US_DEFERRED'))
        self.state['us_rechecked_at']['US:ABC'] = '2026-11-24T01:25:01+00:00'
        self.assertEqual(self.check()['ready_plans'],{'A':1,'US':0})
        self.state['a_cloud_ack_at']=None
        self.assertEqual(self.check()['a_status'],'INCOMPLETE')

    def test_cutoff_and_right_day_wrong_window_cannot_prove_opening(self):
        self.response['received_at']='2026-11-24T01:25:00+00:00'
        self.file.write_text(json.dumps(self.response))
        self.assertIn('CLOUD_RECEIVED_LATE',self.check()['reasons'])
        self.state.update(a_priority=True,a_decision_id='version1')
        self.assertIn('DECISION_WINDOW_MISMATCH',self.check()['reasons'])

    def test_a_priority_rejects_unexpected_us_buy_permission(self):
        self.state.update(a_priority=True,a_decision_id='version1')
        decisions=[{'route':'watchlist','symbol':'sh600001','source_id':'plan'},
                   {'route':'global','symbol':'US:ABC','action':'ALLOW'}]
        self.store.db.execute('update portfolio_decisions set payload_json=?',(json.dumps({'decisions':decisions}),))
        self.assertIn('MORNING_US_BUY_AUTHORIZATION',self.check()['reasons'])
        self.assertEqual(self.check()['a_status'],'INCOMPLETE')

    def test_future_cloud_ack_not_used_in_historical_report(self):
        self.response['received_at'] = '2026-11-24T03:00:00+00:00'
        self.file.write_text(json.dumps(self.response))
        row = self.check()
        self.assertIsNone(row['cloud_at'])
        self.assertIn('NO_TIMED_CLOUD_ACK',row['reasons'])
