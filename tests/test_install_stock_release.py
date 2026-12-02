import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import install_stock_release as release


class FakeService:
    def __init__(self, old_code):
        self.running=(release.BASE_VERSION,old_code)
        self.stops=0
        self.reject_new=False

    def check(self,version,code):
        if self.running!=(version,code):raise RuntimeError('unhealthy')

    def stop(self):
        self.running=None
        self.stops+=1

    def start(self,version,code):
        if self.reject_new and version==release.VERSION:
            raise RuntimeError('startup failed')
        self.running=version,code


class StockReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/'runtime'
        self.root.mkdir()
        self.old={'ashare/a.py':(b'print(1)',0o644),'ashare/gone.py':(b'old',0o644)}
        self.new={'ashare/a.py':(b'print(2)',0o644),'ashare/added.py':(b'new',0o644)}
        self.service=FakeService(release.code_hash(self.old))
        self.state=self.root.parent/'journal'
        self.commit='a'*40
        self.protected={'config.json':b'{"deployment_role":"research"}','.venv/keep':b'virtualenv',
                        'private-key':b'test-fixture','data/agent.sqlite3':b'test-ledger'}
        release.install_files(self.root,{},self.old)
        for name,raw in self.protected.items():
            path=self.root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)

    def action(self,rollback=False):
        return release.transact(self.root,self.old,self.new,self.commit,self.state,self.service,rollback=rollback)

    def test_install_retry_and_native_rollback_preserve_private_runtime(self):
        self.assertEqual(self.action(),'INSTALLED')
        self.assertEqual(self.action(),'ALREADY_INSTALLED')
        self.assertEqual(self.service.stops,1)
        self.assertEqual(self.action(True),'ROLLED_BACK')
        release.verify(self.root,self.old,self.new)
        for name,raw in self.protected.items():
            self.assertEqual((self.root/name).read_bytes(),raw)

    def test_failed_restart_and_interrupted_mixed_copy_restore_base(self):
        self.service.reject_new=True
        with self.assertRaisesRegex(RuntimeError,'startup failed'):
            self.action()
        self.service.check(release.BASE_VERSION,release.code_hash(self.old))
        self.assertEqual(json.loads(self.state.read_text())['phase'],'ROLLED_BACK')
        self.state.write_text(json.dumps({'base':release.BASE,'release':self.commit,'phase':'PREPARED'}))
        (self.root/'ashare/a.py').write_bytes(self.new['ashare/a.py'][0])
        self.assertEqual(self.action(True),'ROLLED_BACK')
        release.verify(self.root,self.old,self.new)

    def test_partial_rollback_refuses_modified_source_and_keeps_active_profile_stopped(self):
        self.action()
        changed=self.root/'ashare/a.py';changed.write_bytes(b'unrelated edits')
        with self.assertRaisesRegex(RuntimeError,'differs'):self.action(True)
        self.assertEqual(changed.read_bytes(),b'unrelated edits')
        changed.write_bytes(self.new['ashare/a.py'][0])
        (self.root/'config.json').write_text('{"manual_stock_scope":true}')
        self.assertEqual(self.action(True),'BASE_RESTORED_STOPPED_PROFILE_ACTIVE')
        self.assertIsNone(self.service.running)
        self.assertTrue(json.loads((self.root/'config.json').read_text())['manual_stock_scope'])

    def test_reject_untracked_collision_or_symlink_before_stopping(self):
        extra=self.root/'ashare/added.py'
        extra.write_bytes(b'local')
        with self.assertRaises(RuntimeError):self.action()
        extra.unlink()
        extra.symlink_to(self.root/'private-key')
        with self.assertRaisesRegex(RuntimeError,'symlink'):self.action()
        self.assertEqual(self.service.stops,0)
        self.assertFalse(self.state.exists())

    def test_cloud_identity_requires_role_version_feature_and_code(self):
        health={'role':'cloud','ok':True,'version':release.VERSION,'features':[release.FEATURE],'code':'abcd'}
        release.verify_health(health,'cloud',release.VERSION,'abcd')
        for change in ({'role':'research'},{'ok':False},{'features':[]},{'version':release.BASE_VERSION},{'code':'other'}):
            with self.subTest(change=change),self.assertRaises(RuntimeError):
                release.verify_health({**health,**change},'cloud',release.VERSION,'abcd')

    def test_installer_hash_matches_runtime_path_order_for_modules_and_subdirectories(self):
        files = {'ashare/sector.py': (b'module', 0o644),
                 'ashare/sector/source.py': (b'source', 0o644),
                 'ashare/__pycache__/ignored.py': (b'cache', 0o644)}
        expected = hashlib.sha256(b'sector/source.py\0source\0sector.py\0module\0').hexdigest()[:12]
        self.assertEqual(release.code_hash(files), expected)

    def test_native_ocr_source_is_part_of_install_and_research_fingerprints(self):
        from ashare import build
        package = self.root / 'ashare'
        def fingerprints():
            build.code_fingerprint.cache_clear()
            with patch.object(build,'__file__',str(package/'build.py')):
                runtime = build.code_fingerprint()
            files = {str(p.relative_to(self.root)): (p.read_bytes(),0o644)
                     for p in package.iterdir() if p.is_file()}
            self.assertEqual(runtime,release.code_hash(files))
            return runtime, build.behavior_code_fingerprint(package)
        self.addCleanup(build.code_fingerprint.cache_clear)
        original = fingerprints()
        (package/'macos_pdf_ocr.js').write_text('ocr helper one')
        changed = fingerprints()
        self.assertNotEqual(original[0],changed[0])
        self.assertNotEqual(original[1],changed[1])
        (package/'macos_pdf_ocr.js').write_text('ocr helper two')
        self.assertNotEqual(changed[0],fingerprints()[0])

    def test_only_a_tree_visible_on_official_main_can_be_installed(self):
        repo=self.root.parent/'repo';repo.mkdir()
        def git(*args):
            return subprocess.check_output(['git','-C',str(repo),*args]).decode().strip()
        git('init','--quiet','-b','main')
        def commit(text):
            (repo/'message').write_text(text);git('add','message')
            git('-c','user.name=fixture','-c','user.email=test@example.invalid','commit','-qm',text)
            return git('rev-parse','HEAD')
        main=commit('original')
        git('checkout','--quiet','-b','candidate');candidate=commit('changed')
        base_tree=git('rev-parse',main+'^{tree}')
        with patch.object(release,'BASE',base_tree):
            self.assertEqual(release.reviewed_base(repo,candidate),base_tree)
            self.assertEqual(release.reviewed_base(repo,main),base_tree)
        with patch.object(release,'BASE',git('rev-parse',candidate+'^{tree}')):
            with self.assertRaisesRegex(RuntimeError,'production base tree'):
                release.reviewed_base(repo,main)
        with patch.object(release,'UPSTREAM',str(repo)):
            self.assertEqual(release.merged_release(repo,main),main)
            with self.assertRaisesRegex(RuntimeError,'official main'):release.merged_release(repo,candidate)
            git('checkout','--quiet','main');git('merge','--quiet','--ff-only',candidate)
            self.assertEqual(release.merged_release(repo,candidate),candidate)
