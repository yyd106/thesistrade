"""Synthetic in-memory HTTP requests and temporary stores. No model or external network."""
import json
import tempfile
import unittest
from unittest.mock import patch

import test_dashboard as fixtures
from ashare import approvals, auth, cloud_dashboard, cloud_runtime, cloud_sync, manual_windows
from ashare import notices, privacy, research_progress as progress
from ashare.storage import Store

AT = '2026-12-13T12:10:00+00:00'
START = '2026-12-13T12:00:00+00:00'
EARLIER = '2026-12-12T11:00:00+00:00'


class NoticePageTests(unittest.TestCase):
    setUp = fixtures.DashboardTests.setUp
    tearDown = fixtures.DashboardTests.tearDown
    request = fixtures.DashboardTests.request

    @patch('ashare.notices.now', return_value=AT)
    def test_old_notices_and_first_page_cannot_block_current_approvals(self, _):
        store = Store(self.data)
        try:
            token, _ = auth.login(store, 'guest', 'test-guest-password', 'notice-guest')
            for i in range(25):
                notices.create(store, title='历史通知 %d' % i, body='合成通知内容，不涉及实际操作。', at=EARLIER,
                               kind='INFO', author='agent')
            ids = []
            for i in reversed(range(22)):
                stamp = f'2026-12-13T11:{i:02d}:00+00:00' if i else EARLIER
                req = approvals.create_request(store, kind='CONFIG', subject_id='example-%d' % i, action='APPLY',
                                               snapshot={}, summary={}, at=stamp)
                if i:
                    ids.insert(0, req['notice_id'])
            self.assertEqual([r['id'] for r in notices.open_for_display(store)], ids[:20])
            first, last = [json.loads(self.request('GET', '/api/notices?queue=approvals&offset='+offset)[1])
                           for offset in ('0', '20')]
            self.assertTrue(first['has_more'])
            self.assertFalse(last['has_more'])
            self.assertEqual([r['id'] for r in first['items'] + last['items']], ids)
            self.assertTrue(all(row['approval_request']['hash'] for row in last['items']))
            rest = json.loads(self.request('GET', '/api/notices?queue=other&offset=20')[1])
            self.assertEqual([n['title'] for n in rest['items']], ['历史通知 %d' % i for i in range(20, 25)])
            self.assertEqual(self.request('GET','/api/notices?offset=-1')[0],400)
            self.assertEqual(self.request('GET','/api/notices?queue=fake')[0],400)
            self.assertEqual(self.request('GET','/api/notices',headers={'Cookie':auth.COOKIE+'='+token})[0],403)
            self.assertEqual(self.request('GET','/api/notices',headers={'Origin':'https://other.example'})[0],403)
            self.assertEqual(store.db.execute("SELECT count(*) FROM approval_receipts").fetchone()[0],0)
        finally:
            store.close()

    def test_detail_skips_unrelated_dashboard_queries(self):
        from ashare.pipeline import load_config
        from ashare.stock_detail import detail
        cfg = load_config(self.path)
        cfg['watchlist'] = [{'symbol': 'sh600519', 'name': '测试股'}, {'symbol': 'sz000333', 'name': '其他股'}]
        with patch('ashare.dashboard.trade_effects', side_effect=AssertionError('whole dashboard')), \
             patch('ashare.review_presentation.listing', side_effect=AssertionError('all reviews')), \
             patch('ashare.dashboard.outstanding_failures', return_value=[]) as calls:
            result = detail(cfg, 'sh600519')
        self.assertEqual(result['stock']['symbol'], 'sh600519')
        self.assertIn('current_buy_blocker', result['stock'])
        self.assertEqual([c.args[1] for c in calls.call_args_list], ['sh600519'])
        self.assertEqual(result['history']['orders']['total'], 0)
        store = Store(self.data)
        try:
            with store.db:
                cloud_runtime.put(store, 'display', {'watchlist': cfg['watchlist']})
            with patch('ashare.review_presentation.refresh_accounting', side_effect=AssertionError('review accounting')):
                result = detail({**cfg, 'deployment_role': 'cloud'}, 'sh600519')
            self.assertEqual(result['stock']['symbol'], 'sh600519')
            self.assertIn('current_buy_blocker', result['stock'])
        finally:
            store.close()


class ProgressTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.addCleanup(self.store.close)
        self.cfg = {'manual_stock_scope':True, 'deployment_role':'research', 'sec_enabled':False}

    def test_strategy_times_latest_first_and_complete_history_for_old_or_unknown_members(self):
        store = self.store
        for i, (stamp, symbols) in enumerate(((EARLIER, ['removed']), (START, ['old', 'cn']),
                                               (AT, ['us', 'duplicate']), (AT, ['cn', 'duplicate']))):
            payload = json.dumps({'decisions':[{'symbol':s} for s in symbols]})
            store.db.execute('INSERT INTO portfolio_decisions VALUES (?,?,?,?,?,?)',
                             (str(i),stamp,stamp,'ACTIVE','test',payload))
        with patch('ashare.cloud_dashboard.json.loads', wraps=json.loads) as parse:
            cloud_dashboard.add_strategy_times(store, {})
            self.assertEqual(parse.call_count, 0)
            result = cloud_dashboard.add_strategy_times(store, {'watchlist':[{'symbol':'cn'},{'symbol':'duplicate'}],
                                                                 'observation':{'items':[{'asset':'cn'}]}})
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(result['observation']['items'][0]['last_strategy_updated_at'], AT)
        result = cloud_dashboard.add_strategy_times(store, {'watchlist':[{'symbol':s} for s in
            ('cn','us','duplicate','old','removed','missing')]})
        self.assertEqual([r['last_strategy_updated_at'] for r in result['watchlist']], [AT,AT,AT,START,EARLIER,None])

    def window(self):
        db = self.store.db
        with db:
            db.execute("INSERT INTO jobs (id,kind,status,scheduled_at) VALUES (?,'cycle','DEFERRED',?)",
                       (manual_windows.PREFIX+START,START))
            db.execute("INSERT INTO runs (id,job_key,kind,started_at,status) VALUES ('private','private','cycle',?,'PARTIAL')", (START,))
            manual_windows.save(self.store, manual_windows.PREFIX+START, {
                'stage':'MODEL_BACKOFF','next_retry_at':AT,'batch_id':'private',
                'expected':{'A':['private','private2'],'US':['private3']}, 'plans':{'A':{'private':'secret'},'US':{}},
                'studies':[{'path':'private','id':'secret'}], 'error':'secret'})
            for i,status in enumerate(('DEFERRED','PENDING','STALE','SUCCEEDED')):
                db.execute('''INSERT INTO supervision_reviews (id,kind,subject_id,input_hash,created_at,status,input_json)
                    VALUES (?, 'X', 'private', 'secret', ?, ?, '{}')''', (str(i),START,status))
            cloud_runtime.put(self.store,'remote_ledger_at',EARLIER)
        for status in ('OK','FAILED'):
            self.store.check('private','private',None,status,'private',track=False)

    def test_summary_only_transports_validated_counts_and_times_even_with_old_clients(self):
        initial = progress.collect(self.store,self.cfg,AT)
        self.assertIsNone(initial['scheduler_enabled'])
        self.assertIsNone(initial['heartbeat_at'])
        self.assertIsNone(initial['us_plans'])
        self.assertIsNone(initial['source_checks'])
        self.window()
        with self.store.db:
            self.store.db.execute("INSERT INTO service_state VALUES ('heartbeat',?)",(START,))
        self.cfg['scheduler_enabled']=False
        packet = progress.collect(self.store,self.cfg,AT)
        self.assertEqual(packet['heartbeat_at'],START)
        self.assertFalse(packet['scheduler_enabled'])
        self.assertNotIn('private',json.dumps(packet))
        self.assertNotIn('secret',json.dumps(packet))
        self.assertEqual((packet['a_expected'],packet['a_plans'],packet['us_plans'],packet['us_gaps']), (2,1,0,None))
        self.assertEqual((packet['source_ok'],packet['source_checks'],packet['supervision_pending']), (1,2,2))
        self.assertEqual((packet['stage'],packet['ledger_at'],packet['sec']), ('MODEL_BACKOFF',EARLIER,'SEC_DISABLED'))
        self.assertNotIn('research_progress',privacy.guest_status({'research_progress':packet}))
        self.assertIsNone(privacy.guest_status({})['documents'])
        with patch('ashare.cloud_sync.request') as send, patch('ashare.research_progress.now',return_value=AT):
            progress.deliver(self.store,self.cfg)
            send.assert_not_called()
            with self.store.db:
                cloud_runtime.put(self.store,'remote_features',[progress.FEATURE])
            send.return_value={'status':'ACCEPTED','research_progress':AT}
            progress.deliver(self.store,self.cfg)
            send.assert_called_once_with(self.cfg,'/api/sync/reviews',{'research_progress':packet})

    def test_summary_cannot_update_strategy_or_lease_or_roll_back_newer_progress(self):
        self.window()
        packet = progress.collect(self.store,self.cfg,AT)
        cfg = {'deployment_role':'cloud'}
        def receive(body):
            with self.store.db:
                return cloud_sync.handle(self.store,cfg,'/api/sync/reviews',body,AT)
        before = cloud_runtime.lease(self.store,cfg,AT)
        self.assertEqual(receive({'research_progress':packet})['research_progress'],AT)
        for invalid in ({'jobs':[]},{'stage':'private'},{'sec':'private'},{'scheduler_enabled':'secret'},{'ledger_at':'private'},
                        {'us_plans':True},{'a_plans':3},{'us_gaps':-1}):
            with self.assertRaises(ValueError):
                receive({'research_progress':{**packet, **invalid}})
        with self.assertRaises(ValueError):
            receive({'research_progress':packet,'display':[]})
        receive({'research_progress':{**packet,'stage':'MISSED','generated_at':START}})
        self.assertEqual(cloud_runtime.value(self.store,progress.STATE),{**packet,'received_at':AT})
        self.assertEqual(cloud_runtime.lease(self.store,cfg,AT),before)
        self.assertIsNone(cloud_runtime.value(self.store,'display'))
