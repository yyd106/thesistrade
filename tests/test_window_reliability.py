"""Exercise the scheduler checkpoint with 22 synthetic stocks and no external calls."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ashare import manual_windows as w, model, workflow, scheduler, maintenance, research
from ashare.storage import Store
from test_manual_windows import when
from test_config import load_config


class WindowReliability(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.addCleanup(self.store.close)
        self.cfg = load_config(Path(__file__).resolve().parents[1] / 'config.example.json')
        self.stocks = [dict(symbol=f'sh600{i:03d}', name='测试') for i in range(22)]
        self.cfg.update(data_dir=tmp.name,manual_stock_scope=True,deployment_role='research',
                        scheduler_enabled=True, watchlist=self.stocks,model_enabled=True,
                        research_attempts=2,manual_us_stocks=[])
        self.at = when('2026-12-11','08:00')
        self.key = w.PREFIX + self.at
        scheduler.enqueue(self.store,'cycle',self.at,self.key)
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET status='RUNNING',attempts=1 WHERE id=?", (self.key,))

    def test_only_terminal_routing_diagnostic_counts(self):
        log = self.store.root/'synthetic.log'
        self.assertFalse(model.routing_unavailable(log))
        for diagnostic in ('failed','timed out'):
            log.write_text('input'*2000 + '\nERROR: workspace routing discovery ' + diagnostic+'\n')
            self.assertTrue(model.routing_unavailable(log))
            with log.open('a') as stream:
                stream.write('ERROR: different failure\n')
            self.assertFalse(model.routing_unavailable(log))
        log.write_text('prompt: ERROR: workspace routing discovery failed')
        self.assertFalse(model.routing_unavailable(log))

    def test_common_outage_stops_at_first_affected_stock_not_44_calls(self):
        def collect(store, batch, config, on_ready):
            for item in self.stocks:
                on_ready(item)
        with patch('ashare.manual_windows.now',return_value=self.at), patch('ashare.pipeline.collect',side_effect=collect), \
             patch('ashare.workflow.make_snapshot',return_value={}), patch('ashare.research.persist_snapshot'), \
             patch('ashare.research.reusable',return_value=None), patch('ashare.experiment_runner.enroll'), \
             patch('ashare.workflow.study',return_value={'status':'DEFERRED','failure_code':model.ModelRouteUnavailable.code}) as study, \
             patch('ashare.cloud_sync.pull') as pull:
            result=workflow.execute(self.cfg,'cycle',key=self.key,scheduled_at=self.at)
        self.assertEqual(study.call_count,1)
        pull.assert_not_called()
        state=result['manual_window']
        self.assertEqual(state['stage'],'MODEL_BACKOFF')
        self.assertEqual(state['plans']['A'],{})
        self.assertEqual(self.store.db.execute('SELECT status FROM batches').fetchone()[0],'PARTIAL')
        self.assertEqual(state['next_retry_at'],when('2026-12-11','08:02'))

    def test_resume_preserves_success_and_applies_backoff_across_restart(self):
        current = [self.at]
        seen = []
        def collect(store, batch, config, on_ready):
            for item in self.stocks:
                if item['symbol'] not in config['_manual_completed_symbols']:
                    on_ready(item)
        def study(symbol, batch):
            seen.append(symbol)
            if symbol == 'sh600001' and len(seen) < 5:
                return {'status':'DEFERRED','failure_code':model.ModelRouteUnavailable.code}
            if symbol == 'sh600000':
                with self.store.db:
                    self.store.db.execute("INSERT INTO snapshots VALUES('X',?,?,?,?,?,?)",(batch,symbol,self.at,self.at,'t','{}'))
                    self.store.db.execute("INSERT INTO studies VALUES('S','X',?,?,'SUCCEEDED','{}')",(symbol,self.at))
                    self.store.db.execute("INSERT INTO plans VALUES('P','S',?,?,?,'ACTIVE','test','{}')",(symbol,self.at,when('2026-12-11','20:00')))
            return {'status':'SUCCEEDED','plan_id':'P' if symbol=='sh600000' else symbol}
        with patch('ashare.manual_windows.now',side_effect=lambda:current[0]), patch('ashare.pipeline.collect',side_effect=collect), \
             patch('ashare.cloud_sync.pull'), patch('ashare.portfolio_strategy.run',return_value={}) as portfolio:
            for i, clock in enumerate(('08:02','08:06','08:14'),1):
                answer=w.run(self.store,self.cfg,self.key,study)['manual_window']
                self.assertEqual(answer['next_retry_at'],when('2026-12-11',clock))
                with self.store.db:
                    self.store.db.execute("UPDATE jobs SET status='DEFERRED',attempts=?,finished_at=? WHERE id=?",(i,current[0],self.key))
                w.recover_pending(self.store,current[0])
                self.assertEqual(self.store.db.execute('SELECT status FROM jobs').fetchone()[0],'DEFERRED')
                w.run(self.store,self.cfg,self.key,study)
                self.assertEqual(len(seen),i+1)
                current[0]=when('2026-12-11',clock)
                w.recover_pending(self.store,current[0])
                self.assertEqual(self.store.db.execute('SELECT status FROM jobs').fetchone()[0],'PENDING')
            result=w.run(self.store,self.cfg,self.key,study)
            self.assertEqual(len(result['manual_window']['plans']['A']),22)
            portfolio.assert_called_once()
        self.assertEqual(seen.count('sh600000'),1)
        self.assertEqual(len(seen),25)

    def test_expired_superseded_or_too_short_us_ids_only_are_evicted(self):
        at = when('2026-12-11','20:25')
        state={'plans':{'US':{},'A':{}},'research_only':[]}
        for symbol, end, status, kind in [
            ('A','20:25','ACTIVE','WAIT'),('B','23:00','SUPERSEDED','WAIT'),
            ('C','20:50','ACTIVE','PAPER_TRADE'),('D','20:50','ACTIVE','WAIT')]:
            state['plans']['US'][symbol]=symbol
            self.store.db.execute("INSERT INTO global_plans VALUES(?,?,?,?,?,?,?)",
                (symbol,symbol,self.at,when('2026-12-11',end),'f',status,json.dumps({'kind':kind})))
        w.invalidate_expired(self.store,state,at)
        self.assertEqual(state['plans']['US'],{'D':'D'})
        w.invalidate_expired(self.store,state,when('2026-12-11','20:51'))
        self.assertEqual(state['plans']['US'],{})

    def test_deadline_stops_research_and_rejects_late_commit(self):
        clock = [self.at]
        def collect(store,batch,config,on_ready):
            clock[0]=when('2026-12-11','09:25')
            on_ready(self.stocks[0])
        with patch('ashare.manual_windows.now',side_effect=lambda:clock[0]), patch('ashare.pipeline.collect',side_effect=collect):
            result=w.run(self.store,self.cfg,self.key,None)
        self.assertEqual(result['manual_window']['stage'],'MISSED')
        with self.assertRaises(w.WindowEnded):
            w.bind_decision(self.store,self.key,'id',[],clock[0])

    def test_contact_never_part_of_batch_snapshot(self):
        batch,_=research.begin_batch(self.store,dict(self.cfg,sec_contact_email='test@example.invalid'))
        raw=self.store.db.execute('SELECT config_json FROM batches WHERE id=?',(batch['id'],)).fetchone()[0]
        self.assertNotIn('test@example.invalid',raw)
        self.assertTrue(json.loads(raw)['sec_contact_configured'])

    def test_distinguish_budget_from_free_space_and_measure_weekly_change(self):
        disk=maintenance.disk_status(self.store,dict(self.cfg,storage_budget_gb=0.00001,db_size_warn_gb=5,disk_free_warn_gb=0))
        self.assertEqual(disk['warning_reasons'],['PROGRAM_BUDGET'])
        self.assertIn('预算',maintenance.disk_label({'budget_pct':99.3,'free_gb':38.7,'db_gb':3.90}))
        for day, size in [('04',10),('11',30)]:
            with self.store.db:
                rows=maintenance.growth_snapshot(self.store,{'generated_at':when('2026-12-'+day,'22:00'),
                   'program_bytes':size, 'top':{'raw':{'bytes':size}}})
            self.assertEqual(rows[0]['delta_7d_bytes'],None if day=='04' else 20)
