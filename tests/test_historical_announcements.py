import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ashare.demo import SYMBOL, research_model, seed
from ashare.research import make_snapshot, price_plan, study
from ashare.sources import collect_announcements, select_announcements
from ashare.storage import Store, now
from test_config import load_config


class HistoricalAnnouncementsTests(unittest.TestCase):
    stamp = '2026-09-15T01:00:00+00:00'
    prefix = 'https://static.cninfo.com.cn/finalpage/2026-08-01/'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.addCleanup(self.store.close)
        self.cfg = load_config(Path(__file__).resolve().parents[1] / 'config.example.json')
        self.cfg.update(data_dir=self.temp.name, pdf_downloads_per_stock=1,
                        pdf_revision_checks_per_stock=0, watchlist=[{'symbol': SYMBOL, 'name': '测试公司'}])
        packet = seed(self.store, self.cfg)
        result = study(self.store, self.cfg, packet, model_fn=research_model(packet), at=self.stamp)
        self.plan = result['plan_id']
        with self.store.db:
            self.store.db.execute("INSERT INTO runs(id,job_key,kind,started_at,status) VALUES('r','r','collect',?,'RUNNING')", (now(),))

    def document(self, number, title='重大合同公告', symbol=SYMBOL, source='cninfo', url=None, allowed=True):
        return self.store.add_document(
            symbol=symbol, kind='announcement_metadata', title=title, source=source,
            url=url or self.prefix+str(number)+'.PDF', published_at='2026-07-31T16:00:00+00:00',
            time_precision='date', first_seen_at=self.stamp, ready_at=self.stamp,
            pages=[(None, title)], raw_path='test', quality='metadata_only', cloud_allowed=allowed)[0]

    def block(self, *ids):
        payload = json.dumps({'blockers': ['UNREAD_DOCUMENT:'+doc for doc in ids]})
        with self.store.db:
            self.store.db.execute('UPDATE plans SET payload_json=? WHERE id=?', (payload, self.plan))

    def choices(self, catalog=()):
        return select_announcements(self.store, catalog, SYMBOL, self.cfg)

    def fetch_catalog_or_pdf(self, url, **kwargs):
        if 'form' in kwargs:
            return b'{"announcements":[],"hasMore":false}'
        self.assertEqual(url, self.prefix+'1.PDF')
        return b'%PDF-mocked fixture'

    def collect(self, extraction):
        with patch('ashare.sources.fetch', side_effect=self.fetch_catalog_or_pdf), \
             patch('ashare.sources.pdf_pages', side_effect=extraction):
            collect_announcements(self.store, 'r', {'symbol': SYMBOL}, self.cfg,
                                  [{'code': SYMBOL[2:], 'orgId': 'issuer'}])

    def test_normal_collection_keeps_failure_then_research_can_read_recovered_body(self):
        doc = self.document(1)
        self.block(doc)
        self.collect(ValueError('扫描件未通过核验'))
        self.assertEqual(self.choices()[0]['_backfill_id'], doc)
        attempts = list(self.store.db.execute(
            "SELECT status FROM data_attempts WHERE source='cninfo_pdf' AND resource_key=?", (self.prefix+'1.PDF',)))
        self.assertEqual([r[0] for r in attempts], ['FAILED'])
        packet = make_snapshot(self.store, self.cfg, SYMBOL)
        before = price_plan(packet, self.cfg, {'action':'WATCH'}, 'SUCCEEDED')
        self.assertIn('UNREAD_DOCUMENT:'+doc, before['blockers'])

        self.collect(lambda *a, **kw: [(1,'原始公告。重大合同约定交付步骤和对应收款条件。')])
        body = self.store.db.execute(
            "SELECT * FROM documents WHERE symbol=? AND url=? AND kind='company_report'",
            (SYMBOL,self.prefix+'1.PDF')).fetchone()
        self.assertEqual(body['published_at'], '2026-07-31T16:00:00+00:00')
        self.assertGreater(body['available_at'], self.stamp)
        self.assertEqual(self.choices(), [])
        packet = make_snapshot(self.store, self.cfg, SYMBOL)
        coverage = next(m for m in packet['mandatory_coverage'] if m['url']==body['url'])
        self.assertEqual(coverage['doc_id'], body['id'])
        self.assertTrue(coverage['fulltext'])
        self.assertTrue(coverage['all_required_chunks_accounted'])
        self.assertNotIn('UNREAD_DOCUMENT:'+doc, price_plan(packet,self.cfg,{'action':'WATCH'},'SUCCEEDED')['blockers'])
        self.assertIn(doc, self.store.db.execute('SELECT payload_json FROM plans WHERE id=?',(self.plan,)).fetchone()[0])

    def test_single_slot_rotates_old_failures_and_keeps_current_catalog_work(self):
        old1, old2 = self.document(1), self.document(2)
        self.block(old1, old2)
        fresh = {'announcementTitle':'新公告','adjunctUrl':'finalpage/2026-12-01/3.PDF','announcementTime':3}
        self.assertEqual(self.choices([fresh])[0]['_backfill_id'], old1)
        self.store.record_attempt('cninfo_pdf',SYMBOL,'FAILED',resource_key=self.prefix+'1.PDF',run_id='first')
        self.assertEqual(self.choices([fresh]), [fresh])
        self.store.record_attempt('cninfo_pdf',SYMBOL,'FAILED',resource_key='https://static.cninfo.com.cn/'+fresh['adjunctUrl'],run_id='second')
        self.assertEqual(self.choices([fresh])[0]['_backfill_id'], old2)
        self.cfg['pdf_downloads_per_stock'] = 2
        self.assertEqual([v['adjunctUrl'] for v in self.choices([fresh])],[fresh['adjunctUrl'],self.prefix+'2.PDF'])
        self.cfg['pdf_downloads_per_stock'] = 0
        self.assertEqual(self.choices([fresh]), [])

    def test_cross_symbol_private_superseded_optional_and_non_catalog_documents_are_not_fetched(self):
        stale = self.document(1)
        self.document(1, title='已修订重大合同公告')
        private = self.document(2, allowed=False)
        other = self.document(3, symbol='sh600000')
        untrusted = self.document(4, url='https://www.cninfo.com.cn/unverified')
        imported = self.document(5, source='user_import')
        optional = self.document(6, title='公司章程')
        self.block(stale,private,other,untrusted,imported,optional)
        self.assertEqual(self.choices(), [])

    def test_permission_withdrawn_during_extraction(self):
        doc = self.document(1)
        self.block(doc)
        def revoke(*args, **kwargs):
            with self.store.db:
                self.store.db.execute('UPDATE documents SET cloud_allowed=0 WHERE id=?',(doc,))
            return [(1,'正文')]
        self.collect(revoke)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM documents WHERE url=? AND kind='company_report'",(self.prefix+'1.PDF',)).fetchone())
        self.assertEqual(self.choices(), [])

    def test_catalog_revision_can_return_to_prior_pdf_bytes(self):
        url = self.prefix+'1.PDF'
        item = {'secCode': SYMBOL[2:], 'announcementTime': 1785513600000,
                'announcementTitle': '重大合同公告', 'adjunctUrl': url}
        catalog_reply = json.dumps({'announcements':[item], 'hasMore':False}).encode()
        self.cfg.update(pdf_revision_checks_per_stock=1, document_recheck_hours=0)
        versions = iter([b'version A', b'version B', b'version A'])
        def fetch(url, **kwargs):
            return catalog_reply if 'form' in kwargs else next(versions)
        with patch('ashare.sources.fetch',side_effect=fetch), \
             patch('ashare.sources.pdf_pages',side_effect=lambda raw, **kw: [(1, raw.decode())]):
            for _ in range(3):
                collect_announcements(self.store, 'r', {'symbol':SYMBOL}, self.cfg,
                                      [{'code':SYMBOL[2:], 'orgId':'issuer'}])
        current = next(doc for doc in self.store.documents_as_of(now(),SYMBOL)
                       if doc['url']==url and doc['kind']=='company_report')
        text = self.store.db.execute("SELECT text FROM chunks WHERE doc_id=?", (current['id'],)).fetchone()[0]
        self.assertEqual(text, 'version A')
