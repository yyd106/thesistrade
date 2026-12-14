"""Repeated low confidence remains an explicit unread-document failure."""
import json
import tempfile
import unittest
from unittest.mock import patch

from ashare import pdf_ocr, presentation, recovery, research_only, sources
from ashare.storage import Store, digest
from test_announcement_ocr import pdf_fixture

AT = '2026-12-11T12:00:00+00:00'
SYMBOL = 'sh600001'
URL = 'https://static.cninfo.com.cn/finalpage/2026-11-03/0123456789.PDF'


class AnnouncementRetry(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        self.addCleanup(self.store.close)
        self.enterContext(patch.object(sources, 'now', return_value=AT))
        self.cfg = {'watchlist':[{'symbol':SYMBOL,'research_only':True}], 'manual_stock_scope':True,
                    'pdf_downloads_per_stock':1, 'max_announcement_pages':1, 'announcement_lookback_days':3}
        stamp = '2026-11-03T05:00:00+00:00'
        self.doc, _ = self.store.add_document(
            symbol=SYMBOL, kind='announcement_metadata', title='重大合同公告', source='cninfo', url=URL,
            published_at=stamp, first_seen_at=stamp, ready_at=stamp, pages=[(1,'重大合同公告')],
            raw_path='synthetic', cloud_allowed=True)
        self.plan = research_only.enforce_plan(self.store,self.cfg,SYMBOL,
            {'kind':'NO_ENTRY','blockers':['UNREAD_DOCUMENT:'+self.doc]})
        with self.store.db:
            self.store.db.execute("INSERT INTO runs(id,job_key,kind,started_at,status) VALUES('r','r','cycle',?,'RUNNING')", (AT,))
            self.store.db.execute("INSERT INTO snapshots VALUES('snap',NULL,?,?,?,'stub','{}')", (SYMBOL,AT,AT))
            self.store.db.execute("INSERT INTO studies VALUES('study','snap',?,?,'SUCCEEDED','{}')", (SYMBOL,AT))
            self.store.db.execute("INSERT INTO plans VALUES('plan','study',?,?,'2026-12-12T00:00:00+00:00','ACTIVE','demo',?)",
                                  (SYMBOL,AT,json.dumps(self.plan)))

    def collect(self, raw):
        def fetch(url, **kwargs):
            if 'form' in kwargs:
                return b'{"announcements":[],"hasMore":false}'
            self.assertEqual(url, URL)
            return raw
        with patch.object(sources,'fetch', side_effect=fetch):
            sources.collect_announcements(self.store,'r',{'symbol':SYMBOL},self.cfg,
                                          [{'code':SYMBOL[2:],'orgId':'fixture'}])

    def test_research_only_keeps_document_unread_until_new_bytes_pass(self):
        raw = pdf_fixture('native', 'scan')
        self.assertEqual(self.plan['kind'], 'RESEARCH_ONLY')
        self.assertEqual(sources.historical_announcements(self.store,SYMBOL)[0]['_backfill_id'], self.doc)
        self.assertEqual(recovery.recovery_need(self.store,self.cfg,SYMBOL,AT)['action'], 'collect')
        def low(document, pages):
            return {2:pdf_ocr.checked_text([['不确定的识别内容', 0.45]], 2)}
        with patch.object(pdf_ocr, 'recognize_pages', side_effect=low) as recognize:
            self.collect(raw)
            self.collect(raw)
            recognize.assert_called_once_with(raw, [2])
        self.assertIsNone(self.store.db.execute("SELECT id FROM documents WHERE kind='company_report'").fetchone())
        failures = self.store.db.execute("SELECT status,detail FROM data_attempts WHERE source='cninfo_pdf' AND resource_key=?", (URL,)).fetchall()
        self.assertEqual(len(failures), 2)
        for status, detail in failures:
            self.assertEqual(status, 'FAILED')
            self.assertIn('第2页', detail)
            self.assertEqual(presentation.ocr_issue('cninfo_pdf', detail), 'DOCUMENT')
        key = self.store.db.execute("SELECT key FROM service_state WHERE key LIKE 'ocr:low:%'").fetchone()[0]
        self.assertIn(digest(raw), key)
        self.assertTrue(key.endswith(':2'))
        revised = pdf_fixture('native','scan','blank')
        with patch.object(pdf_ocr,'recognize_pages',return_value={2:'已经核验的中文公告正文，重大合同签署日期'}) as recognize:
            self.collect(revised)
            recognize.assert_called_once_with(revised,[2])
        self.assertFalse(sources.historical_announcements(self.store,SYMBOL))
        self.assertEqual(recovery.recovery_need(self.store,self.cfg,SYMBOL,AT)['action'], 'research')
        self.assertEqual(self.plan, json.loads(self.store.db.execute("SELECT payload_json FROM plans").fetchone()[0]))

    def test_timeout_retries_and_new_recognizer_invalidates_page_verdict(self):
        raw = pdf_fixture('native', 'scan')
        with patch.object(pdf_ocr,'recognize_pages', side_effect=[
                ValueError('第2页本机OCR超时，保留待核验'), pdf_ocr.LowConfidence(2,'内容或置信度不足'),
                {2:'已经核验的中文公告正文，重大合同签署日期'}]) as recognize:
            self.collect(raw)
            self.collect(raw)
            self.collect(raw)
            self.assertEqual(recognize.call_count, 2)
            with patch.object(pdf_ocr,'recognition_version',return_value='revised'):
                self.collect(raw)
            self.assertEqual(recognize.call_count, 3)
        self.assertFalse(sources.historical_announcements(self.store,SYMBOL))
