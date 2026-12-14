import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from ashare import research_retention as retain
from ashare import snapshot_retention
from ashare.storage import digest


AT = '2026-11-26T00:00:00+00:00'
OLD = '2026-11-11T23:59:59+00:00'
EDGE = '2026-11-12T00:00:00+00:00'


class ResearchRetentionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.wf = self.root / 'workflow'
        self.wf.mkdir()
        self.db = sqlite3.connect(self.root / 'agent.sqlite3')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE service_state(key PRIMARY KEY,value)')
        for table, (clock, _, body) in retain.SOURCES.items():
            self.db.execute(f'CREATE TABLE {table}(id PRIMARY KEY,{clock},{body})')
        self.db.executescript("""
            ALTER TABLE snapshots ADD COLUMN symbol;
            ALTER TABLE snapshots ADD COLUMN as_of;
            ALTER TABLE snapshots ADD COLUMN batch_id;
            ALTER TABLE snapshots ADD COLUMN packet_hash;
            ALTER TABLE studies ADD COLUMN symbol;
            ALTER TABLE studies ADD COLUMN model_status;
            ALTER TABLE studies ADD COLUMN snapshot_id;
            ALTER TABLE global_plans ADD COLUMN status;
            ALTER TABLE global_plans ADD COLUMN symbol;
            ALTER TABLE portfolio_decisions ADD COLUMN status;
            CREATE TABLE plans(id PRIMARY KEY,study_id,activated_at,valid_until,payload_json,status,symbol);
            CREATE TABLE paper_orders(plan_id);
            CREATE TABLE paper_lots(symbol,qty);
            CREATE TABLE decisions(plan_id);
            CREATE TABLE global_orders(plan_id);
            CREATE TABLE global_lots(symbol,qty);
            CREATE TABLE experiment_pairs(snapshot_id);
            CREATE TABLE signal_registry(id,route,source_id,symbol);
            CREATE TABLE signal_scores(signal_id,method);
        """)
        self.db.execute(snapshot_retention.LEGACY_TRIGGER)
        self.db.execute('CREATE TABLE strategy_export_cache(id PRIMARY KEY,generated_at,sha256,archive)')

    def add(self, table, identity, name, value, at=OLD):
        _, folder, _ = retain.SOURCES[table]
        target = self.wf / folder
        if name.startswith(identity + '.'):
            path = target / name
        else:
            path = target / identity / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2))
        clock, _, body = retain.SOURCES[table]
        self.db.execute(f'INSERT INTO {table}(id,{clock},{body}) VALUES(?,?,?)', (identity, at, json.dumps(value, sort_keys=True)))
        self.db.commit()
        return path

    def run_batch(self, apply=False, **kwargs):
        return retain.run(self.db, self.root, AT, apply=apply, **kwargs)

    def test_preview_apply_retry_and_calendar_boundary(self):
        old = self.add('snapshots','a','a.json',{'fact':1,'next':['ok']})
        edge = self.add('snapshots','b','b.json',{'fact':2},EDGE)
        study = self.add('studies','s','result.json',{'result':3})
        plan = study.parent / 'plan.json'
        plan.write_text(json.dumps({'plan_id':'p','activated_at':OLD,'valid_until':OLD,'stock':'t'}))
        self.db.execute('INSERT INTO plans VALUES(?,?,?,?,?,?,?)',('p','s',OLD,OLD,'{"stock":"t"}','SUPERSEDED','t'))
        self.db.execute('INSERT INTO plans VALUES(?,?,?,?,?,?,?)',('new','other',AT,AT,'{}','ACTIVE','t'))
        self.db.commit()
        cfg = {'data_dir': str(self.root), 'deployment_role':'research'}
        self.assertEqual(retain.command(cfg, 'plan', AT)['eligible'], 3)
        self.assertIsNone(self.db.execute('SELECT 1 FROM service_state').fetchone())
        self.assertTrue(old.exists())
        self.assertEqual(self.run_batch(True)['removed'], 3)
        self.assertTrue(edge.exists())
        self.assertFalse(old.exists())
        self.assertFalse(study.exists())
        self.assertFalse(plan.exists())
        self.assertEqual(self.db.execute('SELECT count(*) FROM snapshots').fetchone()[0],2)
        self.assertEqual(self.run_batch(True).get('removed',0),0)

    def test_mismatch_unrecognized_files_do_not_delete(self):
        path = self.add('portfolio_decisions','abc','validated.json',{'value':True})
        path.write_text('{"value":1}')
        unique = path.with_name('input.json')
        unique.write_text('unique')
        self.assertEqual(self.run_batch(True)['retained'],1)
        path.write_text('{"value":3,"value":true}')
        self.assertEqual(self.run_batch(True)['errors'],1)
        self.assertTrue(unique.exists())
        self.assertTrue(path.exists())

    def test_retry_after_quarantine_and_racing_replacement(self):
        path = self.add('global_plans','p','plan.json',{'v':1})
        original_rename = os.rename
        def race(src, dst, **kwargs):
            path.write_text('{"value":"different"}')
            original_rename(src, dst, **kwargs)
        with patch.object(retain.os,'rename',side_effect=race):
            self.assertEqual(self.run_batch(True)['changed'],1)
        self.assertEqual(json.loads(path.read_text()),{'value':'different'})
        path.write_text('{"v":1}')
        path.rename(path.with_name('.retention-pending-plan.json'))
        self.assertEqual(self.run_batch(True)['removed'],1)
        self.assertEqual(list(path.parent.iterdir()),[])

    def test_restart_restores_an_unparseable_quarantined_original(self):
        path = self.add('global_plans', 'p', 'plan.json', {'v': 1})
        staged = path.with_name('.retention-pending-plan.json')
        path.rename(staged)
        staged.write_bytes(b'incomplete JSON')
        self.assertEqual(self.run_batch(True)['changed'], 1)
        self.assertEqual(path.read_bytes(), b'incomplete JSON')
        self.assertFalse(staged.exists())

    def test_unknown_source_time_preserves_legacy_file_and_other_rows_continue(self):
        unknown = self.add('snapshots', 'unknown', 'unknown.json', {'v': 1}, 'no timestamp')
        known = self.add('snapshots', 'known', 'known.json', {'v': 2})
        report = self.run_batch(True)
        self.assertEqual((report['errors'], report['removed']), (1, 1))
        self.assertTrue(unknown.exists())
        self.assertFalse(known.exists())

    def create_prompt(self, identity, *, status='SUCCEEDED', finished=OLD):
        folder = self.wf / 'research' / identity
        folder.mkdir(parents=True)
        prompt = folder / 'prompt.txt'
        prompt.write_bytes('研究\r\n原始提示\n'.encode())
        model = dict(prompt_sha256=hashlib.sha256(prompt.read_bytes()).hexdigest(),
                     timed_out=status == 'DEFERRED', exit_code=None if status == 'DEFERRED' else 0)
        meta = {**model, 'started_at': OLD, 'finished_at': finished,
                'prompt_chars': len(prompt.read_bytes().decode())}
        (folder / 'meta.json').write_text(json.dumps(meta))
        self.db.execute('INSERT INTO studies VALUES(?,?,?,?,?,?)', (identity, OLD, '{}', 't', status, identity))
        self.db.execute('INSERT INTO plans VALUES(?,?,?,?,?,?,?)',
                        (identity, identity, OLD, OLD, json.dumps({'model':model}), 'DRAFT', 't'))
        self.db.execute('INSERT OR IGNORE INTO studies VALUES(?,?,?,?,?,?)', ('current', AT, '{}', 't', 'SUCCEEDED', 'current'))
        self.db.execute('INSERT OR IGNORE INTO plans VALUES(?,?,?,?,?,?,?)', ('current', 'current', AT, AT, '{}', 'ACTIVE', 't'))
        self.db.commit()
        return prompt

    def test_unique_prompts_use_original_calls_keep_receipts_and_observe_the_actual_cutoff(self):
        succeeded = self.create_prompt('done')
        failed = self.create_prompt('failed', status='DEFERRED')
        edge = self.create_prompt('edge', finished=EDGE)
        original = self.db.execute("SELECT payload_json FROM plans WHERE id='done'").fetchone()[0]
        self.db.execute('INSERT INTO plans VALUES(?,?,?,?,?,?,?)',
                        ('renewed', 'done', OLD, OLD, '{"research_reuse":{},"model":{}}', 'SUPERSEDED', 't'))
        self.db.commit()
        self.assertEqual(self.run_batch()['study_prompts']['eligible'], 2)
        self.assertTrue(succeeded.exists())
        report = self.run_batch(True)['study_prompts']
        self.assertEqual((report['removed'], report['within_window']), (2, 1))
        self.assertEqual(self.db.execute("SELECT payload_json FROM plans WHERE id='done'").fetchone()[0], original)
        self.assertTrue(succeeded.with_name('meta.json').exists())
        self.assertFalse(succeeded.exists())
        self.assertFalse(failed.exists())
        self.assertTrue(edge.exists())
        self.assertEqual(self.run_batch(True)['study_prompts']['removed'], 0)

    def test_unverified_and_unscored_prompts_are_preserved(self):
        mismatch = self.create_prompt('different')
        mismatch.write_bytes(mismatch.read_bytes().replace(b'\r\n', b'\n'))
        orphan = self.create_prompt('nooriginal')
        self.db.execute("""UPDATE plans SET payload_json=json_set(payload_json,'$.research_reuse',1) WHERE id='nooriginal'""")
        ambiguous = self.create_prompt('ambiguous')
        self.db.execute("""INSERT INTO plans SELECT 'extra',study_id,activated_at,valid_until,payload_json,status,symbol FROM plans WHERE id='ambiguous'""")
        last = self.create_prompt('held')
        self.db.execute('INSERT INTO signal_registry VALUES(?,?,?,?)', ('open','watchlist','held','t'))
        self.db.commit()
        staged = last.with_name('.retention-pending-prompt.txt')
        last.rename(staged)
        report = self.run_batch(True)['study_prompts']
        self.assertEqual((report['hash_mismatch'], report['unverified_receipt'], report['protected']), (1,2,1))
        self.assertTrue(all(p.exists() for p in [mismatch,orphan,ambiguous,last]))
        self.assertFalse(staged.exists())

    def test_prompt_restart_revalidates_bytes_even_when_mtime_is_preserved(self):
        prompt = self.create_prompt('raced')
        original = prompt.read_bytes()
        rename = os.rename
        def race(name, pending, **kwargs):
            ts = prompt.stat()
            prompt.write_bytes(b'x' * len(original))
            os.utime(prompt, ns=(ts.st_atime_ns, ts.st_mtime_ns))
            rename(name, pending, **kwargs)
        with patch.object(retain.os, 'rename', side_effect=race):
            self.assertEqual(self.run_batch(True)['study_prompts']['changed'], 1)
        self.assertEqual(prompt.read_bytes(), b'x' * len(original))
        prompt.write_bytes(original)
        prompt.rename(prompt.with_name('.retention-pending-prompt.txt'))
        self.assertEqual(self.run_batch(True)['study_prompts']['removed'], 1)

    def test_prompt_byte_budget_advances_past_persistent_unverified_files(self):
        from ashare import prompt_retention
        one = self.create_prompt('one')
        self.create_prompt('two')
        one.with_name('meta.json').unlink()
        with patch.object(prompt_retention, 'MAX_BATCH_BYTES', one.stat().st_size):
            self.assertTrue(self.run_batch(True)['study_prompts']['byte_limit_reached'])
            self.assertEqual(self.run_batch(True)['study_prompts']['removed'], 1)
        self.assertTrue(one.exists())

    def test_busy_cancel_and_alternating_batches(self):
        old = self.add('snapshots','one','one.json',{'n':1})
        newer = self.add('snapshots','two','two.json',{'n':2})
        with retain.directory(None,str(self.root)) as fd:
            fcntl.flock(fd,fcntl.LOCK_EX)
            self.assertTrue(self.run_batch(True)['skipped_locked'])
        flag = threading.Event()
        flag.set()
        self.assertNotIn('removed',self.run_batch(True,cancel=flag))
        self.assertTrue(old.exists())
        self.assertTrue(newer.exists())
        self.assertEqual(self.run_batch(True,limit=1)['removed'],1)
        self.assertEqual(self.run_batch(True,limit=1)['removed'],1)

    def test_symlink_and_unsafe_row_ids(self):
        path = self.add('global_plans','p','plan.json',{'v':1})
        separate = self.root/'unique.json'
        path.rename(separate)
        path.symlink_to(separate)
        self.db.execute('INSERT INTO global_plans(id,created_at,payload_json) VALUES(?,?,?)',('../outside',OLD,'{}'))
        self.db.commit()
        self.assertEqual(self.run_batch(True)['retained'],1)
        self.assertTrue(path.is_symlink())
        self.assertTrue(separate.is_file())

    def test_cache_preserves_watermark_and_current_day_zip(self):
        self.db.execute('INSERT INTO strategy_export_cache VALUES(1,?,?,?)',('2026-11-25T15:59:59+00:00','hash',b'zip'))
        self.db.commit()
        self.assertEqual(retain.stale_export_cache(self.db,AT)['logical_bytes'],3)
        self.assertTrue(retain.stale_export_cache(self.db,AT,apply=True)['removed'])
        self.assertEqual(self.db.execute('SELECT sha256,archive FROM strategy_export_cache').fetchone(),('hash',b''))
        self.db.execute('UPDATE strategy_export_cache SET generated_at=?,archive=?',('2026-11-25T16:00:00+00:00',b'new'))
        self.assertFalse(retain.stale_export_cache(self.db,AT,apply=True)['eligible'])

    def test_activation_requires_own_strategy_approval_and_preview_creates_nothing(self):
        from ashare.config_ops import classify
        from ashare.settings import DEFAULTS, validate_settings
        self.assertEqual(classify('research_retention_enabled'), 'STRATEGY')
        self.assertIs(DEFAULTS['research_retention_enabled'], False)
        with self.assertRaisesRegex(ValueError, 'research_retention_enabled'):
            validate_settings({'research_retention_enabled':'true'})
        cfg = {'data_dir':str(self.root), 'manual_stock_scope':True}
        with self.assertRaisesRegex(ValueError, 'research_retention_enabled'):
            retain.command(cfg, 'apply', AT)
        nowhere = self.root / 'absent' / 'data'
        with self.assertRaises(FileNotFoundError):
            retain.command({'data_dir':str(nowhere)}, 'plan', AT)
        self.assertFalse(nowhere.parent.exists())
        self.assertFalse(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='snapshot_expiry_request'").fetchone())

    def test_cancellation_after_rename_and_database_guard_migration(self):
        path = self.add('global_plans','p','plan.json',{'v':1})
        original_rename = os.rename
        stop = threading.Event()
        def interrupt(*args, **kwargs):
            original_rename(*args, **kwargs)
            stop.set()
        with patch.object(retain.os,'rename',side_effect=interrupt):
            self.run_batch(True,cancel=stop)
        self.assertEqual(json.loads(path.read_text()),{'v':1})
        self.db.execute("CREATE TRIGGER extra AFTER UPDATE ON snapshots BEGIN SELECT 1; END")
        with self.assertRaisesRegex(ValueError,'触发器'):
            snapshot_retention.install_guard(self.db)
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='snapshot_expiry_request'").fetchone())

    def test_database_expiry_keeps_identity_and_unique_sources_of_live_obligations(self):
        for identity in ('closed','order','experiment','scoring','active','latest'):
            packet = {'snapshot_id':identity, 'symbol':'t', 'as_of':OLD, 'mode':'paper', 'schema_version':'0.2',
                      'evidence':[{'doc_id':'doc','body':'x'*1100}]}
            raw = json.dumps(packet)
            self.db.execute('INSERT INTO snapshots VALUES(?,?,?,?,?,?,?)',
                            (identity,OLD,raw,'t',OLD,None,digest(raw)))
            self.db.execute('INSERT INTO studies VALUES(?,?,?,?,?,?)', (identity,OLD,'{}','t','SUCCEEDED',identity))
            self.db.execute('INSERT INTO plans VALUES(?,?,?,?,?,?,?)',
                            (identity,identity,OLD,OLD,'{}','ACTIVE' if identity == 'active' else 'SUPERSEDED','t'))
        self.db.execute("INSERT INTO paper_orders VALUES('order')")
        self.db.execute("INSERT INTO experiment_pairs VALUES('experiment')")
        self.db.execute("INSERT INTO signal_registry VALUES('signal','watchlist','scoring','t')")
        self.db.commit()
        dry = self.run_batch()['snapshot_bodies']
        self.assertEqual((dry['eligible'],dry['expired']),(1,0))
        before = self.db.execute("SELECT packet_hash FROM snapshots WHERE id='closed'").fetchone()[0]
        self.assertEqual(self.run_batch(True)['snapshot_bodies']['expired'],1)
        h, raw = self.db.execute("SELECT packet_hash,packet_json FROM snapshots WHERE id='closed'").fetchone()
        saved = json.loads(raw)
        self.assertEqual(saved['memory_source_ids'],['doc'])
        self.assertEqual((h,saved['retention']['original_sha256']),(before,before))
        self.assertNotIn('evidence', saved)
        self.assertEqual(self.db.execute('SELECT count(*) FROM snapshots').fetchone()[0],6)
        self.assertEqual(self.db.execute('SELECT count(*) FROM snapshot_expiry_request').fetchone()[0],0)
        with self.assertRaisesRegex(sqlite3.IntegrityError,'immutable'):
            self.db.execute("UPDATE snapshots SET packet_json='{}' WHERE id='closed'")
        self.db.rollback()
        self.assertEqual(self.run_batch(True)['snapshot_bodies']['expired'],0)

    def test_unknown_packet_extension_or_hash_mismatch_remains_in_full(self):
        packet = {'schema_version':'0.2','mode':'paper','snapshot_id':'a','symbol':'t','as_of':OLD,
                  'evidence':[],'external_annotations':['unique']}
        raw = json.dumps(packet)
        self.assertIsNone(snapshot_retention.receipt(('a','t',OLD,digest(raw),raw),AT))
        del packet['external_annotations']
        raw = json.dumps(packet)
        self.assertIsNone(snapshot_retention.receipt(('a','t',OLD,'not-the-packet-hash',raw),AT))
