"""Synthetic notice grammar and isolated exchange-boundary rehearsals. No next-year dates inferred."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from ashare import calendar, manual_windows, paper, scheduler
from ashare.cloud_runtime import put
from ashare.storage import normalize_time
from tools import prepare_calendar as prepare
import test_execution_safety as safety


EXISTING = json.loads(calendar.DATA.read_text())['2026']
URL = EXISTING['source']
# Synthetic prior-year fixture limited to the last trading day of the year.
PRIOR = {2025: {'version': 'SIMULATED', 'source': 'fixture', 'holidays': []}}


def fixture():
    """Derive compact test clauses from the calendar already distributed with the project."""
    def fmt(day):
        weekday = '一二三四五六日'[day.weekday()]
        return f'{day.month}月{day.day}日(星期{weekday})'

    parts = ['关于上海证券交易所2026年部分节假日休市安排的通知', '上证公告〔2025〕45号', '一、休市安排']
    names = ['元旦', '春节', '清明节', '劳动节', '端午节', '中秋节', '国庆节']
    for index, name, (start, end) in zip('一二三四五六七', names, EXISTING['holidays']):
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        after = last + timedelta(days=1)
        while after.weekday() >= 5:
            after += timedelta(days=1)
        parts.append(f'({index}){name}:{fmt(first)}至{fmt(last)}休市,{fmt(after)}起照常开市。')
    return '\n'.join(parts + ['二、其他', '上海证券交易所', '2025年12月22日'])


class CalendarPreparationTests(unittest.TestCase):
    def test_parse_and_rehearse_without_installing(self):
        year, entry, reopen = prepare.parse_notice(fixture(), URL)
        self.assertEqual((year, entry), (2026, EXISTING))
        before = calendar.DATA.read_bytes()
        result = prepare.rehearse(PRIOR, year, entry, reopen)
        self.assertEqual(result['first_session'], '2026-01-05')
        self.assertEqual(result['prior_session'], '2025-12-31')
        self.assertEqual(result['following_year'], 'CALENDAR_UNKNOWN')
        self.assertEqual(calendar.DATA.read_bytes(), before)

    def test_reject_source_or_notice_identity_mismatch(self):
        for bad in (URL.replace('https:', 'http:'), URL.replace('.cn/', '.cn.example.org/'), URL + '?copy',
                    URL.replace('20251222', '20251223')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                prepare.parse_notice(fixture(), bad)
        for wrong in ('上海证券交易所2026', '〔2025〕45', '上海证券交易所\n2025年'):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                prepare.parse_notice(fixture().replace(wrong, 'X'), URL)

    def test_reject_missing_duplicated_or_inconsistent_clauses(self):
        for item, change in [('端午节', '劳动节'), ('(七)', '(八)'), ('1月5日(星期一)', '1月6日(星期二)'),
                             ('1月3日(星期六)', '1月3日(星期五)'), ('春节:', '春节:无效条款'),
                             ('10月1日', '13月1日'), ('二、其他', '另增休市安排。二、其他')]:
            with self.subTest(item=item), self.assertRaises(ValueError):
                prepare.parse_notice(fixture().replace(item, change), URL)
        with self.assertRaises(ValueError):
            prepare.rehearse({}, *prepare.parse_notice(fixture(), URL))

    def test_only_adjacent_annual_candidate_and_exclusive_write(self):
        with self.assertRaisesRegex(ValueError, '相邻|紧邻'):
            prepare.prepare(fixture(), URL)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / 'data').mkdir()
            (path / 'data/cn_a_calendar.json').write_text(json.dumps(PRIOR))
            (path / 'calendar.py').write_bytes(prepare.CALENDAR.read_bytes())
            notice = path / 'notice.txt'
            notice.write_text(fixture())
            output = path / 'candidate.json'
            args = ['prepare_calendar', '--notice', str(notice), '--url', URL, '--output', str(output)]
            with patch.object(prepare, 'CALENDAR', path / 'calendar.py'), patch.object(sys, 'argv', args):
                prepare.main()
                first = json.loads(output.read_text())
                self.assertEqual(first['status'], 'REVIEW_REQUIRED')
                self.assertEqual(first['candidate'], {'2026': EXISTING})
                output.write_text('untouched')
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    prepare.main()
                self.assertEqual(output.read_text(), 'untouched')

    def test_rollover_closed_day_no_slot_then_cost_stop_exit_and_unknown_year(self):
        case = safety.ExecutionSafetyTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.at = normalize_time('2025-12-31T10:00:00+08:00')
        case.end = normalize_time('2025-12-31T17:00:00+08:00')
        with case.store.db:
            for key in ('research_completed_at', 'research_received_at'):
                put(case.store, key, case.at)
        # The public 2026 calendar is the candidate. Unknown 2027 must stay closed.
        with patch.object(calendar, 'YEARS', {**PRIOR, 2026: EXISTING}):
            case.watchlist_buy()
            case.quote(10)
            self.assertTrue(paper.settle(case.store, case.cfg, case.later(10)))
            self.assertEqual(case.watchlist_slot(86400)['status'], 'CLOSED')
            seconds = 5 * 86400
            with case.store.db:
                case.store.db.execute("INSERT OR REPLACE INTO service_state VALUES('last_scan',?)", (case.end,))
            slots = scheduler.schedule_due(case.store, case.cfg, case.later(seconds))
            self.assertEqual({calendar.local(t).date() for key, t in slots if key == 'slot'}, {date(2026, 1, 5)})
            case.quote(seconds, 935)
            exit_order = case.watchlist_slot(seconds)['decisions'][0]
            self.assertEqual((exit_order['action'], exit_order['status']), ('SELL', 'SUBMITTED'))
            case.quote(seconds + 10, 935)
            fills = paper.settle(case.store, case.cfg, case.later(seconds + 10))
            self.assertEqual([(f['side'], f['qty']) for f in fills], [('SELL', 100)])
            self.assertEqual(manual_windows.times(date(2027, 1, 8)), ('20:00',))
            self.assertEqual(calendar.phase('2027-01-08T10:00:00+08:00'), 'CALENDAR_UNKNOWN')
