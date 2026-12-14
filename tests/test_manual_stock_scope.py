import copy
import json
import unittest
from unittest.mock import patch

import test_cloud_sync as cloud_fixtures
import test_execution_safety as safety
import test_investment_policy as investments
from us_company_fixtures import issuer_data, us_bars
from ashare import cloud_runtime, dynamic_paper, global_market, global_paper, global_research, paper, stock_scope, universe

OTHER = {'symbol': 'sz000001', 'name': '另一家公司'}
US = {'symbol': 'US:TEST', 'name': 'Test Company'}


class ManualStockScopeTests(unittest.TestCase):
    @staticmethod
    def window_fixture(body, key, a_priority):
        # CloudSyncTests.publication predates scheduled portfolio jobs. Emulate its
        # signed decision field here; the A-priority integration test runs the real job.
        payload = json.loads(body['decision']['payload_json'])
        payload['manual_window'] = {'key': 'cycle:manual-stocks:' + key, 'a_priority': a_priority}
        body['decision']['payload_json'] = json.dumps(payload)
        return body

    def fixture(self, cls):
        case = cls()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        return case

    def test_input_and_manual_members(self):
        case = self.fixture(safety.ExecutionSafetyTests)
        config = dict(case.cfg, deployment_role='research', manual_stock_scope=True,
                      manual_us_stocks=[US], industry_enabled=True)
        with patch('ashare.observation.all_items', side_effect=AssertionError('no discovery')):
            self.assertEqual({r['symbol'] for r in universe.company_targets(case.store, config)}, {safety.SYMBOL})
            self.assertEqual(set(global_market.targets(case.store, config, case.at)), {US['symbol']})
            self.assertEqual({r['symbol'] for r in universe.membership(case.store, config)}, {US['symbol'], safety.SYMBOL})
        for bad in [[US] * 2, [{'symbol': f'US:T{i}', 'name': 'T'} for i in range(11)], ['US:QQQ'], [dict(US, symbol='BTC')]]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                stock_scope.us_symbols(dict(config, manual_us_stocks=bad))
        with patch('ashare.global_research.refresh', side_effect=AssertionError('no FX or asset requests')):
            result = global_research.run(case.store, dict(config, manual_us_stocks=[]), case.at)
        self.assertEqual(result['plans'], [])

    def test_legacy_receipt_replays_and_new_signed_scope_is_sticky(self):
        case = self.fixture(cloud_fixtures.CloudSyncTests)
        old = case.publication()
        self.assertEqual(case.receive(old)['status'], 'ACCEPTED')
        case.cfg.update(manual_stock_scope=True, manual_us_stocks=[US], watchlist=[OTHER])
        with case.store.db:cloud_runtime.put(case.store, 'remote_features', [stock_scope.FEATURE])
        body = case.publication(case.later(90))
        with self.assertRaisesRegex(ValueError, '研究窗口'):
            case.receive(body, case.later(90))
        self.window_fixture(body, case.later(-7200), True)
        bad = copy.deepcopy(body)
        bad['research_membership']['core'] = []
        with self.assertRaises(ValueError):case.receive(bad, case.later(90))
        self.assertFalse(stock_scope.enabled(stock_scope.effective_config(case.cloud, case.cloud_cfg)))
        self.assertEqual(case.receive(body, case.later(90))['status'], 'ACCEPTED')
        self.assertEqual(set(global_market.targets(case.cloud, case.cloud_cfg, case.later(90))), {US['symbol']})
        self.assertEqual([r['symbol'] for r in universe.company_targets(case.cloud, case.cloud_cfg)], [OTHER['symbol']])
        self.assertEqual(case.receive(old, case.later(95))['status'], 'ALREADY_RECEIVED')
        case.cfg['manual_stock_scope'] = False
        later = case.publication(case.later(180))
        with self.assertRaisesRegex(ValueError, '拒绝缺少名单'):
            case.receive(later, case.later(180))
        self.assertTrue(stock_scope.enabled(stock_scope.effective_config(case.cloud, case.cloud_cfg)))

    def test_pending_watchlist_buy_cancelled_after_removal(self):
        case = self.fixture(safety.ExecutionSafetyTests)
        _, order = case.watchlist_buy()
        with case.store.db:cloud_runtime.put(case.store, stock_scope.FEATURE, {'watchlist': [OTHER], 'manual_us_stocks': []})
        case.quote(seconds=30)
        self.assertEqual(paper.settle(case.store, case.cfg, case.later(30)), [])
        case.assert_cancelled('paper_orders', order)

    def test_even_listed_company_cannot_open_via_legacy_dynamic_route(self):
        case = self.fixture(safety.ExecutionSafetyTests)
        candidate, order = case.dynamic_buy()
        with case.store.db:cloud_runtime.put(case.store, stock_scope.FEATURE, stock_scope.publication(case.cfg))
        q = case.quote(seconds=30, route='dynamic')
        self.assertEqual(dynamic_paper.settle(case.store, case.cfg, case.later(30)), [])
        case.assert_cancelled('dynamic_orders', order)
        decision = dynamic_paper.submit(case.store, case.cfg, candidate, 'BUY', q, case.later(30), 'test')
        self.assertEqual(decision['reason'], 'MANUAL_STOCK_SCOPE')

    def test_removed_asset_gets_no_new_research_and_still_sells_on_stop(self):
        case = self.fixture(investments.InvestmentTests)
        _, plan, item = case.buy('BTC')
        case.quote(at=case.later(20))
        self.assertTrue(global_paper.settle(case.store, case.cfg, case.later(20), {'BTC': item}))
        config = dict(case.cfg, manual_stock_scope=True, manual_us_stocks=[])
        self.assertIn('BTC', global_market.targets(case.store, config, case.later(30)))
        with patch('ashare.global_research.refresh', side_effect=AssertionError('no retired-asset research')):
            self.assertEqual(global_research.run(case.store, config, case.later(30))['plans'], [])
        q = case.quote(price=85, at=case.later(90))
        self.assertEqual(global_paper.submit(case.store, config, 'BTC', 'BUY', q, plan, item, case.later(90))['reason'], 'MANUAL_STOCK_SCOPE')
        result = global_paper.tick(case.store, config, case.later(90), fetch_quotes=False)
        self.assertEqual(result['submitted'], 1, result)
        case.quote(price=85, at=case.later(120))
        self.assertTrue(global_paper.settle(case.store, config, case.later(120), {}))
        self.assertEqual(case.store.db.execute("SELECT count(*) FROM global_fills WHERE side='SELL'").fetchone()[0], 1)


    def test_manual_us_missing_evidence_waits_and_disclosure_unlocks_research(self):
        case = self.fixture(investments.InvestmentTests)
        cfg = dict(case.cfg, manual_stock_scope=True, manual_us_stocks=[US], industry_enabled=False,
                   sec_enabled=True, sec_contact_email='test@example.com', model_enabled=True)
        symbol = US['symbol']
        bars = us_bars('2026-09-22')
        with case.store.db:
            case.store.db.execute('INSERT INTO global_market VALUES(?,?,?)', (symbol, case.at, json.dumps({'status': 'OK', 'bars': bars})))
        def no_model(*args):
            self.fail('缺少公司证据时应记录WAIT')
        first = global_research.run(case.store, cfg, case.at, model_fn=no_model, fetch_quotes=False)
        self.assertEqual([(p['symbol'], p['kind']) for p in first['plans']], [(symbol, 'WAIT')])
        for kind, body in [('us_financial_data', json.dumps(issuer_data(symbol))),
                           ('company_report', 'Company revenue and cash from continuing operations increased. Material uncertainty remains.')]:
            doc_id, _ = case.store.add_document(symbol=symbol, kind=kind, title=kind, source='SEC',
                url='https://example.test/'+kind, published_at=case.at, first_seen_at=case.at, ready_at=case.at,
                pages=[(1, body)], raw_path='synthetic', quality='structured_source', cloud_allowed=True)
        evidence_id = case.store.db.execute('SELECT id FROM chunks WHERE doc_id=? ORDER BY ordinal', (doc_id,)).fetchone()[0]
        def model(prompt, *args):
            self.assertIn(evidence_id, prompt)
            return {'stance':'LONG','thesis':'现金流改善','counterpoints':['单次披露不能外推'], 'holding_days':5,
                    'evidence_ids':[evidence_id],'next_checks':[]}
        second = global_research.run(case.store, cfg, case.later(10), model_fn=model, fetch_quotes=False)
        self.assertEqual(second['plans'][0]['kind'], 'PAPER_TRADE', second)
        reused = global_research.run(case.store, cfg, case.later(20), model_fn=no_model, fetch_quotes=False)
        self.assertEqual(reused['plans'][0]['status'], 'REUSED', reused)

    def test_a_priority_publication_revokes_prior_us_buy_until_full_us_decision(self):
        from datetime import datetime
        from ashare import cloud_ledger, cloud_sync, manual_windows, portfolio_strategy
        case = self.fixture(cloud_fixtures.CloudSyncTests)
        symbol = US['symbol']
        case.cfg.update(manual_stock_scope=True, manual_us_stocks=[US])
        with case.store.db:
            cloud_runtime.put(case.store, 'remote_features', [stock_scope.FEATURE])
        plan, _ = case.plan(symbol)
        with case.store.db:
            payload = json.loads(plan['payload_json'])
            payload['scope_version'] = stock_scope.FEATURE
            case.store.db.execute('UPDATE global_plans SET payload_json=? WHERE id=?', (json.dumps(payload), plan['id']))
        timestamp = int(datetime.fromisoformat(case.at).timestamp())
        session = json.dumps({'session': {'start': timestamp - 60, 'end':timestamp + 12 * 3600}})
        def quote(store, at, price=100):
            with store.db:
                store.db.execute('INSERT INTO global_quotes VALUES(?,?,?,?,?,?,?,?)',
                                 ('quote:'+at, symbol, at, at, price * 10**6, 7 * 10**6, at, session))
            return global_market.latest(store, symbol, at)
        quote(case.store, case.at)
        q = quote(case.cloud, case.at)
        previous = case.publication(overrides={'global:'+symbol:{'action':'ALLOW','target_bps':500}})
        self.window_fixture(previous, case.later(-14 * 3600), False)
        self.assertEqual(case.receive(previous)['status'], 'ACCEPTED')
        old_plan = global_research.active_plan(case.cloud, symbol, case.at)
        item = global_market.targets(case.cloud, case.cloud_cfg, case.at)[symbol]
        order = global_paper.submit(case.cloud, case.cloud_cfg, symbol, 'BUY', q, old_plan, item, case.at)
        self.assertEqual(order['status'], 'OPEN', order)
        mirrored = case.transact(lambda:cloud_ledger.export_ledger(case.cloud, {}, case.later(1)))
        cloud_ledger.import_ledger(case.store, case.cfg, mirrored)
        def publish(at, key, a_priority):
            state = {'a_priority':a_priority, 'expected':{'A':[], 'US':[symbol]}, 'research_only':[],
                     'plans':{'A':{}, 'US':{} if a_priority else {symbol:plan['id']}}}
            from ashare.scheduler import enqueue
            enqueue(case.store, "cycle", at, key)
            with case.store.db:manual_windows.save(case.store, key, state)
            def model(prompt, *args):
                packet = json.loads(prompt.split('<UNTRUSTED_INPUT>')[1].split('</UNTRUSTED_INPUT>')[0])
                us = next(item for item in packet['candidates'] if item['symbol']==symbol)
                self.assertEqual(us['can_increase'], not a_priority)
                return case.output(packet, {} if a_priority else {'global:'+symbol:{'action':'ALLOW','target_bps':500}})
            result = portfolio_strategy.run(case.store, case.cfg, at, model_fn=model, clock=lambda:at, window_key=key)
            self.assertEqual(result['status'], 'SUCCEEDED', result)
            with patch('ashare.cloud_sync.display_packet', return_value={}), patch('ashare.cloud_sync.now',return_value=at):
                cloud_sync.queue_publication(case.store, case.cfg, result['decision_id'])
            return json.loads(case.store.db.execute('SELECT payload_json FROM cloud_outbox WHERE id=?',(result['decision_id'],)).fetchone()[0])
        morning = publish(case.later(10), manual_windows.PREFIX + case.later(-7200), True)
        attempted = copy.deepcopy(morning)
        payload = json.loads(attempted['decision']['payload_json'])
        next(d for d in payload['decisions'] if d['symbol']==symbol)['can_increase'] = True
        attempted['decision']['payload_json'] = json.dumps(payload)
        with self.assertRaisesRegex(ValueError, '晨间'):
            case.receive(attempted, case.later(10))
        receipt = case.receive(morning, case.later(10))
        self.assertEqual(receipt['cancelled_buys'], 1)
        self.assertEqual(tuple(case.cloud.db.execute('SELECT status,reserved_cents FROM global_orders WHERE id=?',(order['id'],)).fetchone()), ('CANCELLED',0))
        stopped = global_paper.submit(case.cloud, case.cloud_cfg, symbol, 'BUY', q, old_plan, item, case.later(11))
        self.assertIn('晨间', stopped['reason'])
        mirrored = case.transact(lambda:cloud_ledger.export_ledger(case.cloud, {}, case.later(12)))
        cloud_ledger.import_ledger(case.store, case.cfg, mirrored)
        noon = publish(case.later(7220), manual_windows.PREFIX + case.later(7200), False)
        expired = copy.deepcopy(noon)
        data = json.loads(expired['decision']['payload_json'])
        next(d for d in data['decisions'] if d['symbol']==symbol)['source_valid_until'] = case.later(7220)
        expired['decision']['payload_json'] = json.dumps(data)
        with self.assertRaisesRegex(ValueError, '过期'):
            case.receive(expired, case.later(7220))
        self.assertEqual(case.receive(noon, case.later(7220))['status'], 'ACCEPTED')
        q = quote(case.cloud, case.later(7221))
        reopened = global_paper.submit(case.cloud, case.cloud_cfg, symbol, 'BUY', q, old_plan, item, case.later(7221))
        self.assertEqual(reopened['status'], 'OPEN', reopened)

    def test_yesterdays_unexpired_lease_cannot_open_a_but_today_noon_can(self):
        from ashare.manual_windows import PREFIX
        from ashare.storage import normalize_time
        case = self.fixture(safety.ExecutionSafetyTests)
        plan, order = case.watchlist_buy()
        yesterday = normalize_time('2026-09-14T22:25:00+08:00')
        now = case.at  # 10:00 Beijing, still inside the previous 12-hour lease
        noon = normalize_time('2026-09-15T12:00:00+08:00')
        def set_window(key, at):
            row = case.store.db.execute('SELECT payload_json FROM portfolio_decisions WHERE id=?', ('portfolio',)).fetchone()
            payload = json.loads(row[0]);payload['manual_window'] = {'key':PREFIX+key, 'a_priority':False}
            with case.store.db:
                case.store.db.execute('UPDATE portfolio_decisions SET created_at=?,payload_json=? WHERE id=?',(at,json.dumps(payload),'portfolio'))
                cloud_runtime.put(case.store, 'research_completed_at', at)
        with case.store.db:cloud_runtime.put(case.store, stock_scope.FEATURE, stock_scope.publication(case.cfg))
        cfg = stock_scope.effective_config(case.store, case.cfg)
        set_window(normalize_time('2026-09-14T20:00:00+08:00'), yesterday)
        self.assertTrue(cloud_runtime.lease(case.store, case.cfg, now)['active'])
        self.assertTrue(stock_scope.a_entry_window_missing(case.store, cfg, now))
        q = case.quote(10)
        with self.assertRaisesRegex(ValueError, 'A_SHARE_WINDOW_PENDING'):
            paper.buy_order_terms(case.store, case.cfg, plan, q, case.later(10))
        self.assertEqual(paper.settle(case.store, case.cfg, case.later(10)), [])
        case.assert_cancelled('paper_orders', order)
        set_window(noon, noon)
        self.assertFalse(stock_scope.a_entry_window_missing(case.store, cfg, normalize_time('2026-09-15T13:01:00+08:00')))

    def test_previous_a_window_never_blocks_held_a_risk_exit(self):
        case = self.fixture(safety.ExecutionSafetyTests)
        case.watchlist_buy()
        case.quote(10)
        self.assertTrue(paper.settle(case.store, case.cfg, case.later(10)))
        with case.store.db:cloud_runtime.put(case.store, stock_scope.FEATURE, {'watchlist':[OTHER], 'manual_us_stocks': []})
        case.quote(86400, 935)
        result = case.watchlist_slot(86400)
        self.assertEqual(next(d for d in result['decisions'] if d['symbol']==safety.SYMBOL)['status'],'SUBMITTED',result)
        case.quote(86410, 935)
        self.assertEqual([(f['side'],f['qty']) for f in paper.settle(case.store, case.cfg, case.later(86410))], [('SELL',100)])

    def test_us_existing_holding_exits_even_while_morning_buy_is_paused(self):
        from datetime import datetime
        from ashare.storage import normalize_time
        case = self.fixture(investments.InvestmentTests)
        case.at = normalize_time('2026-09-23T22:00:00+08:00')
        symbol = US['symbol']
        config = dict(case.cfg, manual_stock_scope=True, manual_us_stocks=[US])
        plan, item = case.plan(symbol)
        terms = json.loads(plan['payload_json']);terms['scope_version']=stock_scope.FEATURE
        with case.store.db:case.store.db.execute('UPDATE global_plans SET payload_json=? WHERE id=?',(json.dumps(terms),plan['id']))
        stamp = int(datetime.fromisoformat(case.at).timestamp())
        session = json.dumps({'session':{'start':stamp-60,'end':stamp+3600}})
        def put_quote(sec, price):
            at = case.later(sec)
            with case.store.db:
                case.store.db.execute('INSERT INTO global_quotes VALUES(?,?,?,?,?,?,?,?)',
                                      (at,symbol,at,at,price*10**6,7*10**6,at,session))
            return global_market.latest(case.store,symbol,at)
        q=put_quote(0,100)
        self.assertEqual(global_paper.submit(case.store,config,symbol,'BUY',q,plan,item,case.at)['status'],'OPEN')
        put_quote(5,100)
        self.assertTrue(global_paper.settle(case.store,config,case.later(5),{symbol:item}))
        with case.store.db:case.store.db.execute('INSERT INTO portfolio_decisions VALUES(?,?,?,?,?,?)',
            ('morning',case.at,case.later(600),'ACTIVE','cross_research_v1',json.dumps({'manual_window':{'a_priority':True}})))
        put_quote(10,85)
        self.assertEqual(global_paper.tick(case.store,config,case.later(10),fetch_quotes=False)['submitted'],1)
        put_quote(20,85)
        self.assertTrue(global_paper.settle(case.store,config,case.later(20),{symbol:item}))
        self.assertEqual(case.store.db.execute("SELECT count(*) FROM global_fills WHERE side='SELL'").fetchone()[0],1)

    def test_share_class_provider_spelling_and_existing_exposure_use_one_instrument(self):
        from datetime import datetime
        from ashare import us_company

        case = self.fixture(investments.InvestmentTests)
        symbol = 'US:BRK.B'
        dotted = {'symbol': symbol, 'name': 'Berkshire Hathaway Class B'}
        dashed = {**dotted, 'symbol': 'US:BRK-B'}
        cfg = dict(case.cfg, manual_stock_scope=True, manual_us_stocks=[dotted],
                   sec_enabled=True, sec_contact_email='research@example.com')
        with self.assertRaisesRegex(ValueError, '重复'):
            stock_scope.us_symbols(dict(cfg, manual_us_stocks=[dotted, dashed]))
        stamp = int(datetime.fromisoformat(case.at).timestamp())

        def chart(url):
            fx = 'CNY%3DX' in url
            if not fx:
                self.assertIn('/BRK-B?', url)
            meta = {'symbol': 'CNY=X' if fx else 'BRK-B', 'currency':'CNY' if fx else 'USD',
                    'regularMarketPrice':7 if fx else 100,'regularMarketTime':stamp,'instrumentType':'EQUITY'}
            return {'chart':{'result':[{'meta':meta,'timestamp':[],'indicators':{'quote':[{'close':[]}]}}]}}
        with patch('ashare.global_market.now', return_value=case.at):
            got = global_market.refresh(case.store, [symbol], case.at, fetch=chart, listed_adrs={symbol})
        self.assertEqual(got['updated'], 1, got)
        self.assertEqual(global_market.latest(case.store, symbol, case.at)['symbol'], symbol)

        def filings(url, **kwargs):
            if 'company_tickers' in url:
                data = {'0':{'ticker':'BRK-A','cik_str':1067983}, '1':{'ticker':'BRK-B','cik_str':1067983}}
            elif '/companyfacts/' in url:
                data = {'cik':1067983, 'facts':{}}
            elif '/submissions/' in url:
                data = {'tickers':['BRK-A','BRK-B'], 'name':dotted['name'], 'filings':{'recent':{'form':[]}}}
            else:
                self.fail(url)
            return json.dumps(data).encode()
        packet = us_company.collect(case.store, symbol, case.at, fetch_fn=filings, config=cfg)
        self.assertEqual((packet['cik'],packet['symbol']), (1067983, symbol))
        self.assertTrue(stock_scope.allows_entry(cfg, 'global', symbol, case.store))
        with case.store.db:
            case.store.db.execute('INSERT INTO global_orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                ('old-class','old-class',None,dashed['symbol'],'BUY',100,0,100,100,case.at,case.later(60),'OPEN','{}'))
        self.assertFalse(stock_scope.allows_entry(cfg, 'global', symbol, case.store))
        q = global_market.latest(case.store, symbol, case.at)
        result = global_paper.submit(case.store, cfg, symbol, 'BUY', q, None, {}, case.at)
        self.assertEqual(result['reason'], 'MANUAL_STOCK_SCOPE')

    def test_manually_selected_listed_usd_adr_quotes_without_accepting_funds(self):
        from datetime import datetime
        case = self.fixture(investments.InvestmentTests)
        stamp = int(datetime.fromisoformat(case.at).timestamp())
        def feed(url):
            fx = 'CNY%3DX' in url
            meta = {'symbol':'CNY=X' if fx else 'TSM', 'currency':'CNY' if fx else 'USD',
                    'regularMarketPrice': 7 if fx else 150, 'regularMarketTime':stamp,
                    'instrumentType':'CURRENCY' if fx else kind, 'exchangeName':exchange}
            return {'chart':{'result':[{'meta': meta, 'timestamp':[], 'indicators':{'quote':[{'close':[]}]}}]}}
        for kind, exchange, selected, expected in [('EQUITY','NYQ',set(),1), ('ADR','NYQ',{'US:TSM'},1),
                ('ADR','NYQ',set(),0), ('ADR','UNKNOWN',{'US:TSM'},0), ('ETF','NYQ',{'US:TSM'},0)]:
            with self.subTest(kind=kind, exchange=exchange, selected=selected), patch('ashare.global_market.now',return_value=case.at):
                self.assertEqual(global_market.refresh(case.store,['US:TSM'],case.at,fetch=feed,listed_adrs=selected)['updated'], expected)
