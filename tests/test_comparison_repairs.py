import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from approval_fixture import grant
from ashare import calendar, market_context as market, sources
from ashare.storage import Store
from tools.manual_stock_profile import PEER_PRICES, main, prepare_peer_prices


def bars_ending(day):
    result = []
    while len(result) < 85:
        if calendar.trading_day(day):
            result.append([day.isoformat(), '10', '10', '11', '9', '16'])
        day -= timedelta(days=1)
    return list(reversed(result))


class ComparisonRepairTests(unittest.TestCase):
    symbol = 'sh688062'
    cutoff = '2026-12-02'

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        self.addCleanup(self.store.close)
        with self.store.db:
            self.store.db.execute("INSERT INTO runs(id,job_key,kind,started_at,status) "
                                  "VALUES('r','r','cycle','2026-12-01T10:00:00Z','RUNNING')")
        self.bars = bars_ending(date(2026,12,1))
        self.calls = []

    def collect(self, revise=None, *, run_id="r", symbol=None, cutoff=None):
        def fetch(url, **kwargs):
            params = parse_qs(urlparse(url).query)
            exchange,code = params['secid'][0].split('.')
            self.calls.append((exchange,code,params['fqt'][0]))
            data = {'code':code, 'market':int(exchange),'klines':[','.join(b) for b in self.bars]}
            if revise:revise(code,data)
            return json.dumps({'data':data}).encode()
        symbol = symbol or self.symbol
        raw = sources.tencent_wrap(symbol,'day',self.bars)
        with patch.object(sources,'fetch',side_effect=fetch):
            return market.collect_context(self.store,{},run_id,symbol,raw,cutoff or self.cutoff,'tencent_daily')

    def test_unadjusted_primary_uses_one_verified_vendor_for_target_index_and_peers(self):
        result = self.collect()
        self.assertFalse(result['缺口'])
        self.assertEqual(result['个股对照行情来源'],'eastmoney_daily')
        self.assertEqual(self.calls,[('1','688062','1'),('1','000300','0'),('1','688180','1'),('1','688235','1')])
        self.assertTrue((self.store.root/result['raw_path']).exists())
        for row in result['市场与行业对照']:
            self.assertEqual(row['行情来源'],'eastmoney_daily')
            self.assertEqual(row['60日']['截止日'],'2026-12-01')
            self.assertTrue((self.store.root/row['原始资料']).exists())
        self.collect()
        self.assertEqual(len(self.calls),4)

    def test_identity_market_suspension_stale_or_pre_listing_gap_stays_blocked(self):
        def change(code,data):
            if code!='688235':return
            if self.problem=='code':data['code']='688062'
            elif self.problem=='market':data['market']=0
            elif self.problem=='suspension':data['klines'].pop(-11)
            elif self.problem=='zero_volume':data['klines'][-4]=data['klines'][-4].rsplit(',',1)[0]+',0'
            elif self.problem=='short':data['klines']=data['klines'][-59:]
            elif self.problem=='old':data['klines'].pop()
        for self.problem in ('code','market','suspension','zero_volume','short','old'):
            with self.subTest(self.problem):
                with self.store.db:self.store.db.execute('DELETE FROM comparison_series')
                result=self.collect(change)
                peer=result['市场与行业对照'][-1]
                self.assertEqual(peer['symbol'],'sh688235')
                self.assertIsNone(peer['60日'])
                self.assertTrue(result['缺口'])
                self.assertNotIn('60日收益（%）',result['业务参考篮子'])

    def test_shared_benchmark_failure_is_attempted_once_per_batch_and_cutoff(self):
        def offline(code, data):
            if code=='000300':
                raise OSError('fixture: unavailable')
        self.collect(offline)
        second=self.collect(offline, symbol='sh600519')
        self.assertIsNone(second['市场与行业对照'][0]['60日'])
        count=lambda: sum(code=='000300' for _,code,_ in self.calls)
        self.assertEqual(count(),1)
        attempts=lambda: [tuple(row) for row in self.store.db.execute(
            "SELECT run_id,status FROM data_attempts WHERE source='comparison_series' "
            "AND resource_key='eastmoney:sh000300' ORDER BY id")]
        self.assertEqual(attempts(),[('r','FAILED')])
        self.collect(cutoff='2026-12-01')
        self.assertEqual(count(),2)
        with self.store.db:
            self.store.db.execute("INSERT INTO runs(id,job_key,kind,started_at,status) "
                                  "VALUES('r2','r2','cycle','2026-12-01T11:00:00Z','RUNNING')")
        recovered=self.collect(run_id='r2')
        self.assertFalse(recovered['缺口'])
        self.assertEqual(count(),3)
        self.assertEqual(attempts()[-1],('r2','OK'))

    def test_primary_qfq_fallback_requires_matching_vendor_identity(self):
        for wrong in ({'code':'wrong'},{'market':0},{'code':None},{'market':None}):
            def fetch(url,**kwargs):
                if 'eastmoney' not in url:
                    raise OSError('fixture: primary unavailable')
                data={'code':self.symbol[2:],'market':1,'klines':[','.join(b) for b in self.bars]}
                return json.dumps({'data':{**data,**wrong}}).encode()
            with self.subTest(wrong=wrong), patch.object(sources,'fetch',side_effect=fetch):
                raw,source,_=sources.qfq_daily(self.store,'r',self.symbol,self.cutoff)
                self.assertIsNone(raw)
                self.assertIsNone(source)

    def test_all_three_missing_keys_merge_by_approval_preserving_existing_selections(self):
        path=self.store.root/'config.json'
        raw=json.loads((Path(__file__).resolve().parents[1]/'config.cloud.json').read_text())
        raw.update(deployment_role='research',data_dir=str(self.store.root))
        raw['comparison_peers']['sz000001']=[]
        before=dict(raw['comparison_peers'])
        path.write_text(json.dumps(raw))
        def cli(action,*extra):
            out=io.StringIO()
            with patch.object(sys,'argv',['profile',action,'--profile','peer-prices','--config',str(path),*extra]), redirect_stdout(out):
                main()
            return json.loads(out.getvalue())
        preview=cli('preview')['changes']
        self.assertEqual(set(preview),{'comparison_peers'})
        self.assertEqual(set(preview['comparison_peers'])-before.keys(),set(PEER_PRICES))
        request=cli('request')
        self.assertEqual(json.loads(path.read_text()),raw)
        grant(self.store,request)
        cli('apply','--approval',request['id'])
        updated=json.loads(path.read_text())
        self.assertEqual(updated['watchlist'],raw['watchlist'])
        self.assertEqual(updated['comparison_peers'],preview['comparison_peers'])
        self.assertEqual(prepare_peer_prices(updated),{})
        custom={**raw,'comparison_peers':{**before,'sz301563':[]},'watchlist':[{'symbol':'sz301563','name':'云汉'}]}
        self.assertEqual(prepare_peer_prices(custom),{})
