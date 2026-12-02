import json
import tempfile
import unittest
from unittest.mock import patch

from ashare import build, evaluation, experiment_runner, experiments, selfcheck
from ashare.experiment_measurement import CANDIDATE_INSTRUCTION
from ashare.storage import Store


class SelfcheckCapabilityTests(unittest.TestCase):
    at = '2026-09-30T12:00:00+00:00'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.addCleanup(self.store.close)
        self.config = {'data_dir': tmp.name, 'deployment_role': 'research', 'model_enabled': True,
                       'model_name': 'synthetic', 'watchlist': [{'symbol': 'sh600001'}]}
        self.build_id = build.info(self.config, self.store)['build_id']

    def signal(self, name, route):
        stamp = '2026-09-15T12:00:00+00:00'
        with self.store.db:
            evaluation._insert(self.store, name, route, name, name, stamp, stamp[:10], self.build_id, 3, None,
                               {'action': 'WATCH'}, research={'thesis': '合成判断'})
            score = {'entry_date': '2026-09-16', 'exit_date': '2026-09-18', 'return_bps': 0, 'excess_bps': 0}
            self.store.db.execute('INSERT INTO signal_scores VALUES(?,?,?,?,?)',
                                  (name, evaluation.SCORE_METHOD, 'SCORED', json.dumps(score), self.at))

    def test_unsupported_and_old_designs_leave_room_for_supported_hypothesis(self):
        self.signal('old', 'global')
        # An original global design is genuinely frozen before applying the capability filter.
        with patch('ashare.experiment_runner.design_blocker', return_value=None):
            selfcheck.run(self.store, self.config, self.at, generate=True)
        old = experiments.view(self.store)[0]
        self.assertEqual(old['status'], 'DESIGNED')
        self.assertEqual(old['runner_support']['status'], 'OBSERVATION_ONLY')
        self.assertIn('自选股', old['runner_support']['reason'])

        self.signal('new', 'watchlist')
        original_design = selfcheck.design
        def fixture_design(candidate, at):
            # Supply the exact runner contract only for the positive test case.
            spec = original_design(candidate, at)
            if spec['route'] == 'watchlist':
                spec['environment'] = 'ALL'
                spec['change']['text'] = CANDIDATE_INSTRUCTION
            return spec

        with patch.object(selfcheck, 'WEEKLY_BUDGET', 1), patch.object(selfcheck, 'design', fixture_design):
            result = selfcheck.run(self.store, self.config, self.at, generate=True)
            self.assertEqual(result['candidates']['used'], 1)
            report = selfcheck.status(self.store, result['id'])
            self.assertEqual([r['evidence_ids'] for r in report['candidate_observations']], [['old']])
            supported = [r for r in experiments.view(self.store) if r['runner_support']['status'] == 'SUPPORTED_DESIGN']
            self.assertEqual([r['spec']['route'] for r in supported], ['watchlist'])
            self.assertEqual(selfcheck.run(self.store, self.config, self.at, generate=True)['candidates']['updates'], [])
        self.assertFalse(self.store.db.execute('SELECT 1 FROM experiment_runs').fetchone())
        with self.assertRaisesRegex(ValueError, '自选股'):
            experiment_runner.start(self.store, self.config, old['id'], '合成授权', '2026-10-01T12:00:00+00:00')
        started = experiment_runner.start(self.store, self.config, supported[0]['id'],
                                          '合成授权', '2026-10-01T12:00:00+00:00')
        self.assertEqual(started['status'], 'RUNNING')

    def test_fresh_global_observation_is_queryable_without_a_draft(self):
        self.signal('gold', 'global')
        result = selfcheck.run(self.store, self.config, self.at, generate=True)
        self.assertEqual(result['candidates']['used'], 0)
        self.assertFalse(self.store.db.execute('SELECT 1 FROM strategy_proposals').fetchone())
        report = selfcheck.status(self.store, result['id'])
        observation, = report['candidate_observations']
        self.assertEqual(observation['status'], 'OBSERVATION_ONLY')
        self.assertEqual(observation['evidence_ids'], ['gold'])
        self.assertIn(observation['title'], selfcheck.markdown(report))
