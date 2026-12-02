import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch

from approval_fixture import grant
from ashare import config_journal, config_ops
from ashare.pipeline import load_config
from ashare.storage import Store
from tools.manual_stock_profile import REASON, main, prepare


class ManualStockProfileTests(unittest.TestCase):
    def run_cli(self, path, action, *args):
        output = io.StringIO()
        with patch.object(sys, 'argv', ['profile', action, '--config', str(path), *args]), redirect_stdout(output):
            main()
        return json.loads(output.getvalue())

    def test_cli_retry_completes_the_same_approval_on_either_side_of_file_publication(self):
        template = Path(__file__).resolve().parents[1] / 'config.example.json'
        for interrupted_step in ('_publish', '_append_log'):
            with self.subTest(interrupted_step=interrupted_step), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'config.json'
                raw = json.loads(template.read_text())
                raw.update(deployment_role='research', data_dir=str(Path(directory) / 'data'))
                path.write_text(json.dumps(raw))
                request = self.run_cli(path, 'request')
                db = Store(raw['data_dir'])
                try:
                    grant(db, request)
                    with patch.object(config_journal, interrupted_step, side_effect=KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            self.run_cli(path, 'apply', '--approval', request['id'])
                    self.run_cli(path, 'preview')
                    row = db.db.execute('SELECT id,status FROM config_apply_journal').fetchone()
                    self.assertEqual(row['status'], 'APPLYING')
                    result = self.run_cli(path, 'apply', '--approval', request['id'])
                    self.assertEqual(result['recovered_operations'], [row['id']])
                    self.assertEqual(db.db.execute('SELECT status FROM config_apply_journal').fetchone()[0], 'COMPLETE')
                    consumed = db.db.execute('SELECT request_id FROM approval_consumptions').fetchall()
                    self.assertEqual([r[0] for r in consumed], [request['id']])
                    self.assertEqual(self.run_cli(path, 'apply', '--approval', request['id'])['status'], 'ALREADY_ENABLED')
                finally:
                    db.close()

    def test_preview_of_existing_a_share_only_profile(self):
        template = Path(__file__).resolve().parents[1] / 'config.example.json'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            raw = json.loads(template.read_text())
            raw.update(deployment_role='research', manual_stock_scope=True, data_dir=str(Path(directory) / 'data'))
            path.write_text(json.dumps(raw))
            self.assertEqual(self.run_cli(path, 'preview')['US'], [])
            self.assertFalse(Path(raw['data_dir']).exists())

    def test_approved_transition_preserves_a_share_flags_and_later_manual_edits(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            raw = json.loads((root / 'config.example.json').read_text())
            raw.update(deployment_role='research', data_dir=str(Path(directory) / 'data'))
            raw['watchlist'][0]['research_only'] = True
            path.write_text(json.dumps(raw))
            config = load_config(path, configure_model=False)
            changes = prepare(config)
            request = config_ops.request_change(path, changes, reason=REASON)
            self.assertEqual(json.loads(path.read_text()), raw)
            db = Store(raw['data_dir'])
            try:
                grant(db, request)
            finally:
                db.close()
            config_ops.apply(path, changes, reason=REASON, approval_id=request['id'])
            updated = load_config(path, configure_model=False)
            self.assertEqual(updated['watchlist'], raw['watchlist'])
            self.assertEqual({r['symbol'] for r in updated['manual_us_stocks']},
                             {'US:' + s for s in ('AMZN','HPQ','INTC','NVDA','TSLA','MRVL','TSM')})
            self.assertEqual(updated['collection_times'], ['08:00','12:00','20:00'])
            self.assertFalse(updated['global_macro_context_enabled'] or updated['dynamic_enabled'] or updated['industry_enabled'])
            updated['manual_us_stocks'].pop()
            self.assertEqual(prepare(updated), {})

    def test_invalid_issuer_name_is_rejected_before_the_approval_request(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            raw = json.loads((root / 'config.example.json').read_text())
            raw.update(manual_stock_scope=True, data_dir=str(Path(directory) / 'data'))
            path.write_text(json.dumps(raw))
            for name in (None, '  ', 'A' * 201):
                watchlist = [{**raw['watchlist'][0], 'name': name}]
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, '手工 A 股名称'):
                    config_ops.request_change(path, {'watchlist': watchlist}, reason='test')
            self.assertEqual(json.loads(path.read_text()), raw)
