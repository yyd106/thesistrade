import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ashare import weekly_operations as ops
from ashare import weekly


class OperationTests(unittest.TestCase):
    start = '2026-11-14T02:00:00+00:00'
    end = '2026-11-21T02:00:00+00:00'

    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.store = SimpleNamespace(db=self.db)
        self.db.executescript("""
            CREATE TABLE data_attempts(source,status,detail,run_id,checked_at);
            CREATE TABLE jobs(id,kind,result_json,finished_at);
            CREATE TABLE plans(id PRIMARY KEY, study_id,symbol,payload_json,activated_at);
            CREATE TABLE reviews(window_start,window_end,ready_at,revision,payload_json);""")

    def test_attempts_exclude_future_and_separate_renewals_unknowns_and_fallbacks(self):
        self.db.executemany('INSERT INTO data_attempts VALUES(?,?,?,?,?)', [
            ('research_analysis','OK',ops.REUSE_DETAIL,None,self.start),
            ('research_analysis','OK','','study',self.start), ('research_analysis','OK','legacy',None,self.start),
            ('research_analysis','FAILED','error','study2',self.end),
            ('primary','FETCH_FAILED','','run',self.start), ('fallback','ACCEPTED','','run',self.start)])
        event = ops.activity(self.store,self.start,self.end)
        self.assertEqual(event['attempts'], {'research_analysis:OK': 1})
        self.assertEqual((event['renewal_receipts'], event['unclassified_research_receipts']), (1,1))
        self.assertEqual(event['sources_and_steps'], {'primary': {'FETCH_FAILED':1}, 'fallback': {'ACCEPTED':1}})

    def test_complete_prompt_and_distinct_studies_required_for_repeat_evidence(self):
        rows = []
        learning = {'mode':'DELTA','new_chunks':0,'new_documents':0,'required_pending_chunks':0,'revised_documents':[]}
        for study,symbol,stamp,effort in [('a','X','a','low'),('b','X','a','low'),('c','X','b','low'),
                                         ('d','Y','a','low'),('e','X','a','high'),('f','X','','low')]:
            meta = {'prompt_sha256':stamp*64,'actual_model':'model','actual_effort':effort}
            pid = 'p'+study
            self.db.execute('INSERT INTO plans VALUES(?,?,?,?,?)',(pid,study,symbol,json.dumps({'model':meta,'build':{'build_id':'build'}}),self.start))
            rows.append({'status':'SUCCEEDED','study_id':study,'plan_id':pid,
                         'learning':{**learning,'new_chunks':1 if study=='b' else 0}})
        self.db.executemany('INSERT INTO jobs VALUES(?,?,?,?)', [
            ('1','cycle',json.dumps({'studies':rows+[{'status':'REUSED','study_id':'z'}]}),self.start),
            ('2','repair',json.dumps(rows[0]),self.start),
            ('3','research',json.dumps([{'status':'SUCCEEDED','study_id':'legacy'}]),self.start),
            ('4','research','broken',self.start), ('5','cycle','broken',self.end)])
        result = ops.research_inputs(self.store,self.start,self.end)
        self.assertEqual(result, {'successful_studies_in_finished_jobs':7,'known_prompt_identity':5,
            'document_delta':{'no_document_delta':5,'with_document_delta':1,'other_or_unknown':1},
            'extra_studies_with_identical_prompt':1,'unreadable_job_receipts':1})

    def test_each_review_window_uses_only_its_latest_revision_ready_by_cutoff(self):
        for offset,revision,status,ready in [(0,1,'ERROR',self.start),(0,2,'PASS',self.start),
                                              (1,1,'INSUFFICIENT',self.start),(1,2,'PASS',self.end)]:
            end = '2026-11-1'+str(5+offset)+'T00:00:00+00:00'
            self.db.execute('INSERT INTO reviews VALUES(?,?,?,?,?)',(self.start,end,ready,revision,
                json.dumps({'consistency_checks':[{'check':'coverage','status':status}]})))
        self.assertEqual(ops.execution_checks(self.store,self.start,self.end), {
            'review_windows':2,'without_checks':0,'exceptions_by_check':{'coverage / INSUFFICIENT':1}})

    def test_delayed_job_keeps_scheduled_week_while_selfcheck_observes_current_date(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        later = '2026-11-24T00:00:00+00:00'
        with TemporaryDirectory() as temp:
            store = SimpleNamespace(root=Path(temp))
            def make_report(path, data):
                path.parent.mkdir(parents=True)
            with patch('ashare.weekly.collect',return_value={}) as collect, patch('ashare.selfcheck.run') as check, \
                 patch('ashare.weekly.json_write',side_effect=make_report), patch('ashare.weekly.markdown',return_value='summary'):
                result = weekly.weekly_report(store,{},later,window_end=self.end)
            collect.assert_called_once_with(store,{},later,window_end=self.end)
            check.assert_called_once_with(store,{},later,generate=True)
            self.assertTrue(result['week'].startswith('2026-W47-'))

    def test_unreadable_review_is_visible_without_hiding_other_reviews(self):
        for day, payload in [('15', '{'), ('16', '[]'), ('17', '{"consistency_checks":[null,{"status":"PASS"}]}')]:
            end = '2026-11-' + day + 'T00:00:00+00:00'
            self.db.execute('INSERT INTO reviews VALUES(?,?,?,?,?)', (self.start, end, self.start, 1, payload))
        self.assertEqual(ops.execution_checks(self.store, self.start, self.end), {
            'review_windows': 3, 'without_checks': 2, 'exceptions_by_check': {'UNKNOWN / UNKNOWN': 1}})


class ReportWindowTests(unittest.TestCase):
    def test_real_collector_excludes_later_attempts_and_portfolio_outcomes(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from ashare.storage import Store
        from test_config import load_config
        start, end = OperationTests.start, OperationTests.end
        later = '2026-11-24T00:00:00+00:00'
        with TemporaryDirectory() as folder:
            store = Store(folder)
            self.addCleanup(store.close)
            cfg = load_config(Path(__file__).resolve().parents[1] / 'config.example.json')
            cfg['data_dir'] = folder
            store.record_attempt('research_analysis','X','FAILED','before',run_id='1',at=start)
            store.record_attempt('research_analysis','X','FAILED','after',run_id='2',at=later)
            with store.db:
                store.db.execute("INSERT INTO portfolio_runs VALUES(?,?,?,'SUCCEEDED',NULL,'{}')", ('strategy',start,later))
            result = weekly.collect(store, cfg, later, window_end=end)
            self.assertEqual(result['window'], {'from':start,'to':end})
            self.assertEqual(result['model_usage']['attempts'], {'research_analysis:FAILED':1})
            self.assertEqual(result['model_usage']['portfolio_runs'], {'NO_FINAL_STATUS_IN_WINDOW':1})
            self.assertIn('北京时间 2026-11-14 10:00:00', weekly.markdown(result))
            self.assertFalse(result['operations']['morning_readiness'])
            # Historical manual windows must remain visible after the profile is switched off.
            from ashare.manual_windows import PREFIX
            from ashare.scheduler import enqueue
            window = '2026-11-16T00:00:00+00:00'
            enqueue(store, 'cycle', window, PREFIX + window)
            rebuilt = weekly.collect(store, cfg, later, window_end=end)
            self.assertTrue(rebuilt['operations']['manual_windows'])
            self.assertTrue(rebuilt['operations']['morning_readiness']['days'])
