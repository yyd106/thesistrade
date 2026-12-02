"""Replay the same synthetic research, position and market tape across snapshot expiry."""
import json

from ashare import demo, evaluation, paper, research, research_retention, shadow
from ashare.slots import run_slot
from ashare.storage import normalize_time
from test_evaluation import Fixture


class RetentionReplayTests(Fixture):
    def test_scored_snapshot_expires_but_held_and_unscored_replay_identically(self):
        self.cfg.update(evaluation_horizon_days=20, paper_max_fill_qty=10000, shadow_start_date='2026-09-15')

        def publish(day, time):
            at = f'{day}T{time}:00+08:00'
            packet = research.make_snapshot(self.store, self.cfg, demo.SYMBOL, at=at)
            result = research.study(self.store, self.cfg, packet, model_fn=demo.research_model(packet), at=at)
            self.assertEqual(result['status'], 'SUCCEEDED')
            return result

        closed = publish('2026-09-15', '09:01')
        held = publish('2026-09-15', '09:05')
        buy_at = '2026-09-15T10:00:00+08:00'
        demo.put_quote(self.store, buy_at)
        slot = run_slot(self.store, self.cfg, buy_at, clock=lambda:buy_at, model_fn=demo.decision_model('BUY'),
                        refresh_fn=lambda *_:{'quote_status':'OK','event_status':{demo.SYMBOL:'OK'}})
        self.assertEqual(slot['decisions'][0]['status'], 'SUBMITTED')
        fill_at = '2026-09-15T10:00:10+08:00'
        demo.put_quote(self.store, fill_at)
        self.assertEqual(len(paper.settle(self.store, self.cfg, fill_at)), 1)
        pending = publish('2026-09-16', '09:05')

        # The first two plans mature on Oct 20. The Sep 16 judgment needs Oct 21's close.
        cutoff = '2026-10-20T20:00:00+08:00'
        maturity = '2026-10-21T20:00:00+08:00'
        days = shadow.days_between('2026-06-01', '2026-10-21')
        bars = []
        for i, day in enumerate(days):
            price = 9.3 + .01*i if day < '2026-09-15' else 10 if day == '2026-09-15' else 8.9
            bars.append((day, price, price, price+.03, price-.03))
        self.features(bars, created_at=normalize_time(maturity))
        self.benchmark(days, [4000+i for i in range(len(days))])

        def rows(sql, params=()):
            return [tuple(row) for row in self.store.db.execute(sql, params)]

        def snapshot(result):
            return json.loads(rows('SELECT packet_json FROM snapshots WHERE id=?', (result['snapshot_id'],))[0][0])

        def position_sources():
            return rows('''SELECT l.qty,l.cost_cents,l.acquired_day,f.id,o.id,p.id,s.id,n.id,n.packet_hash,n.packet_json
                FROM paper_lots l JOIN paper_fills f ON f.id=l.id JOIN paper_orders o ON o.id=f.order_id
                JOIN plans p ON p.id=o.plan_id JOIN studies s ON s.id=p.study_id
                JOIN snapshots n ON n.id=s.snapshot_id WHERE l.qty>0 ORDER BY l.id''')

        def replay():
            result = shadow.run(self.store, self.cfg, '2026-09-16T20:00:00+08:00')
            self.assertEqual(result['days'], ['2026-09-15','2026-09-16'])
            return (result['run_id'], rows('SELECT * FROM shadow_days_v2 ORDER BY book,day'),
                    rows('SELECT * FROM shadow_trades_v2 ORDER BY book,day,id'))

        self.assertEqual(evaluation.score(self.store,self.cfg,cutoff), {'scored':2,'pending':1,'unscorable':0})
        registry = rows('SELECT * FROM signal_registry ORDER BY id')
        source = position_sources()
        self.assertEqual(len(source), 1)
        self.assertEqual(source[0][5:8], (held['plan_id'],held['study_id'],held['snapshot_id']))
        open_packet = snapshot(pending)
        baseline = replay()
        self.assertEqual(rows("SELECT side,reason FROM shadow_trades_v2 WHERE book='B-lot' ORDER BY day"),
                         [('BUY','ENTRY'),('SELL','STOP')])
        self.assertEqual(evaluation.score(self.store,self.cfg,maturity)['scored'], 1)
        scores = rows('SELECT * FROM signal_scores ORDER BY signal_id')
        signal_id = 'watchlist:' + pending['plan_id']
        score = json.loads(rows('SELECT score_json FROM signal_scores WHERE signal_id=?',(signal_id,))[0][0])
        self.assertEqual((score['entry_date'],score['exit_date']), ('2026-09-16','2026-10-21'))

        # Rewind only derived outputs from this temporary fixture's forward run. Both
        # passes now start with identical plan IDs, market tape, costs and open judgment.
        with self.store.db:
            self.store.db.execute('DELETE FROM signal_scores WHERE signal_id=?', (signal_id,))
            self.store.db.execute('DELETE FROM shadow_evaluations WHERE id=?', (baseline[0],))
            self.store.db.execute('DELETE FROM shadow_days_v2 WHERE run_id=?', (baseline[0],))
            self.store.db.execute('DELETE FROM shadow_trades_v2 WHERE run_id=?', (baseline[0],))

        report = research_retention.run(self.store.db, self.store.root, cutoff, apply=True)
        self.assertEqual(report['errors'], 0)
        self.assertEqual(report['snapshot_bodies']['expired'], 1)
        self.assertEqual(snapshot(closed)['retention']['status'], 'EXPIRED')
        self.assertEqual(rows('SELECT * FROM signal_registry ORDER BY id'), registry)
        self.assertEqual(position_sources(), source)
        self.assertEqual(snapshot(pending), open_packet)
        self.assertEqual(evaluation.score(self.store,self.cfg,cutoff), {'scored':0,'pending':1,'unscorable':0})
        self.assertEqual(evaluation.score(self.store,self.cfg,maturity)['scored'], 1)
        self.assertEqual(rows('SELECT * FROM signal_scores ORDER BY signal_id'), scores)
        self.assertEqual(replay(), baseline)
