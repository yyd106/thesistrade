"""Install the merged stock-research release on the existing Mac research service."""
import argparse
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import subprocess
import tarfile
import tempfile
import time
from urllib.request import urlopen

# The Mac still has the pre-PR28 frontend. The web-only cloud hotfix is part of this release.
BASE = 'c733b989ac56b25e525fbd3fdb94b148a7380d3f'
BASE_VERSION = '0.23.1'
UPSTREAM = 'https://github.com/yyd106/thesistrade.git'
CLOUD = 'https://thesistrade-production.up.railway.app/health'
VERSION = '0.24.0'
FEATURE = 'manual_stock_scope_v1'
RUNTIME = Path.home()/'Documents/Codex/Agents/ashare-agent'
LABEL = 'local.dean.ashare-agent'
FILES = ('agent','ashare','pyproject.toml','requirements.lock','tools/manual_stock_profile.py','tools/install_stock_release.py')


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def git(repo, *args):
    return subprocess.check_output(['git','-C',str(repo),*args],timeout=90)


def image(repo, commit):
    """Read only tracked runtime files from an immutable Git object."""
    paths = git(repo,'ls-tree','--name-only',commit,'--',*FILES).decode().splitlines()
    # Optional release tools are selected by path, not by an entire tools directory.
    paths = [p for p in paths if p not in ('tools',*FILES[-2:])]
    for name in FILES[-2:]:
        if git(repo,'ls-tree',commit,'--',name):paths.append(name)
    contents = {}
    with tarfile.open(fileobj=io.BytesIO(git(repo,'archive',commit,'--',*paths))) as archive:
        for entry in archive:
            if entry.isdir():continue
            name = PurePosixPath(entry.name)
            require(entry.isfile() and not name.is_absolute() and '..' not in name.parts and
                    (entry.name in FILES or name.parts[0]=='ashare'), 'Unrecognized release path: '+entry.name)
            contents[entry.name] = (archive.extractfile(entry).read(), entry.mode & 0o777)
    return contents


def code_hash(files):
    h = hashlib.sha256()
    for name in sorted(files, key=PurePosixPath):
        raw, _ = files[name]
        p = PurePosixPath(name)
        if (p.parts[0]=='ashare' and '__pycache__' not in p.parts
                and (p.suffix=='.py' or name=='ashare/macos_pdf_ocr.js' or p.parent==PurePosixPath('ashare/data') and p.suffix=='.json')):
            h.update(str(p.relative_to('ashare')).encode()+b'\0'+raw+b'\0')
    return h.hexdigest()[:12]


def atomic(path, raw, mode):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(raw); f.flush(); os.fsync(f.fileno()); os.fchmod(f.fileno(),mode)
        except BaseException:
            temp.unlink(missing_ok=True);raise
    try:
        if path.suffix=='.py' and path.exists() and path.stat().st_size==len(raw):
            # Timestamp-based bytecode must be invalidated even on immediate rollback.
            stamp=max(int(time.time()),int(path.stat().st_mtime)+1)
            os.utime(temp,(stamp,stamp))
        os.replace(temp,path)
        sync_directory(path.parent)
    finally:temp.unlink(missing_ok=True)


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_file(root, name):
    path = root / name
    for parent in (path,*path.parents):
        require(not parent.is_symlink(),'Refusing a symlink in the install destination: '+str(parent))
        if parent == root:break
    require(not path.exists() or path.is_file(),'Unexpected local path: '+name)
    return path


def verify(root, before, after, *, mixed=False):
    """A recovery may encounter either release at each changed path, never unrelated bytes."""
    require(root.is_dir() and not root.is_symlink(),'Missing or linked runtime directory')
    for name in before.keys() | after.keys():
        path = check_file(root,name)
        raw = path.read_bytes() if path.is_file() else None
        allowed = [before[name][0] if name in before else None]
        if mixed:allowed.append(after[name][0] if name in after else None)
        require(raw in allowed,'Local runtime differs at '+name)
    for path in [*(root/'ashare').rglob('*.py'),*(root/'ashare/data').glob('*.json')]:
        require(str(path.relative_to(root)) in before.keys() | after.keys(), 'Unknown runtime source: '+str(path))


def install_files(root, before, after):
    for name in sorted(before.keys() | after.keys()):
        if before.get(name)==after.get(name):continue
        path=check_file(root,name)
        if name in after:
            raw,mode=after[name]
            atomic(path,raw,mode)
        elif path.exists():
            path.unlink()
            sync_directory(path.parent)


def verify_health(data, role, version, expected_code):
    require(data.get('ok') is True and data.get('role')==role and data.get('version')==version
            and data.get('code')==expected_code,'Unexpected '+role+' /health identity')
    if version==VERSION:
        require(FEATURE in data.get('features',[]),role+' lacks '+FEATURE)


def health(url):
    with urlopen(url,timeout=7) as response:
        require(response.geturl()==url,'Unexpected health redirect')
        return json.load(response)


def reviewed_base(repo, release):
    # GitHub's merge commit and the local release commit can have different parents.
    require(BASE in git(repo,'log','--format=%T',release).decode().splitlines(),
            'The release history does not contain the reviewed production base tree')
    return BASE


def merged_release(repo, commit):
    tree=git(repo,'rev-parse',commit+'^{tree}').decode().strip()
    # Fetch into an empty temporary repository: a previously fetched main ref can be stale.
    with tempfile.TemporaryDirectory() as tmp:
        git(tmp,'init','--quiet')
        git(tmp,'fetch','--quiet','--depth=1','--no-tags',UPSTREAM,'refs/heads/main')
        merged=git(tmp,'rev-parse','FETCH_HEAD').decode().strip()
        require(git(tmp,'rev-parse','FETCH_HEAD^{tree}').decode().strip()==tree,
                'The reviewed tree is not the current official main tree')
        return merged


class Service:
    def __init__(self, root):
        self.root=root
        self.target='gui/'+str(os.getuid())
        self.label=self.target+'/'+LABEL
        self.plist=Path.home()/'Library/LaunchAgents'/(LABEL+'.plist')
        data=plistlib.loads(self.plist.read_bytes())
        require(not self.plist.is_symlink() and data.get('Label')==LABEL and data.get('WorkingDirectory')==str(root)
                and data.get('ProgramArguments')==[str(root/'.venv/bin/python'),'-m','ashare.cli','--config',str(root/'config.json'),'serve'],
                'Existing LaunchAgent does not identify the expected research runtime')
        self.plist_bytes=self.plist.read_bytes()
        cfg=json.loads((root/'config.json').read_bytes())
        require(cfg.get('deployment_role')=='research','Unexpected local deployment role')
        self.data=(root/cfg['data_dir']).resolve()
        self.url='http://127.0.0.1:'+str(int(cfg['ui_port']))+'/health'

    def check_idle(self):
        import sqlite3
        db = sqlite3.connect((self.data/'agent.sqlite3').as_uri()+'?mode=ro',uri=True,timeout=4)
        try:
            require(not db.execute("SELECT 1 FROM jobs WHERE status='RUNNING' LIMIT 1").fetchone(),
                    'A research job is running. Wait until it finishes, then retry this release.')
        finally:
            db.close()

    def pid(self):
        p=subprocess.run(['/bin/launchctl','print',self.label],capture_output=True,text=True,timeout=12)
        if p.returncode:
            require('could not find service' in (p.stdout+p.stderr).lower(),'Cannot inspect launchd service')
            return None
        m=re.search(r'^\s*pid = (\d+)\s*$',p.stdout,re.M)
        return int(m[1]) if m else 0

    def check(self, version, code):
        require(self.pid(),'Research service is not running')
        verify_health(health(self.url),'research',version,code)

    def stop(self):
        pid=self.pid()
        if pid is None:return
        subprocess.run(['/bin/launchctl','bootout',self.label],check=True,timeout=45)
        deadline=time.monotonic()+35
        while time.monotonic()<deadline:
            if self.pid() is None:
                if not pid:return
                try:os.kill(pid,0)
                except ProcessLookupError:return
            time.sleep(0.4)
        raise RuntimeError('Existing process did not exit')

    def start(self,version,expected_code):
        require(self.plist_bytes==self.plist.read_bytes(),'LaunchAgent plist changed')
        subprocess.run(['/bin/launchctl','bootstrap',self.target,str(self.plist)],check=True,timeout=45)
        deadline=time.monotonic()+150
        while time.monotonic()<deadline:
            try:
                verify_health(health(self.url),'research',version,expected_code)
                require(self.pid(),'Research service is not registered')
                return
            except (OSError,ValueError,RuntimeError):
                time.sleep(1)
        raise RuntimeError('Research /health did not match the installed version')


def transact(root, old, new, commit, state, service, *, rollback=False):
    old_code,new_code=code_hash(old),code_hash(new)
    def mark(phase):
        atomic(state,json.dumps({'base':BASE,'release':commit,'phase':phase},sort_keys=True).encode()+b'\n',0o600)
    def restore():
        verify(root,old,new,mixed=True)
        service.stop()
        install_files(root,new,old)
        verify(root,old,new)
        if ('ashare/stock_scope.py' not in old and
                json.loads((root/'config.json').read_bytes()).get('manual_stock_scope') is True):
            mark('BASE_RESTORED_STOPPED_PROFILE_ACTIVE')
            return 'BASE_RESTORED_STOPPED_PROFILE_ACTIVE'
        service.start(BASE_VERSION,old_code)
        mark('ROLLED_BACK')
        return 'ROLLED_BACK'
    if rollback:
        receipt=json.loads(state.read_bytes())
        require(receipt.get('base')==BASE and receipt.get('release')==commit,'Rollback journal identity differs')
        return restore()
    if state.is_file():
        receipt=json.loads(state.read_bytes())
        require(receipt.get('base')==BASE and receipt.get('release')==commit,'Deployment journal identity differs')
        if receipt.get('phase')=='INSTALLED':
            verify(root,new,old)
            service.check(VERSION,new_code)
            return 'ALREADY_INSTALLED'
        require(receipt.get('phase')=='ROLLED_BACK','Unfinished installation; run rollback for this release first')
    verify(root,old,new)
    service.check(BASE_VERSION,old_code)
    if isinstance(service, Service):service.check_idle()
    mark('PREPARED')
    try:
        service.stop()
        verify(root,old,new)
        install_files(root,old,new)
        verify(root,new,old)
        service.start(VERSION,new_code)
        mark('INSTALLED')
        return 'INSTALLED'
    except BaseException:
        restore()
        raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['check-local','preflight','install','rollback'])
    parser.add_argument('--release',required=True,help='Reviewed full Git commit SHA')
    parser.add_argument('--repo',type=Path,default=Path(__file__).resolve().parents[1])
    parser.add_argument('--runtime',type=Path,default=RUNTIME,help='Alternative directory for read-only checks')
    args=parser.parse_args()
    require(re.fullmatch(r'[0-9a-f]{40}',args.release),'Use a full immutable commit SHA')
    old,new=image(args.repo,reviewed_base(args.repo,args.release)),image(args.repo,args.release)
    require(new['requirements.lock'][0]==old['requirements.lock'][0],'This code-only release cannot change dependencies')
    require(('__version__ = "'+VERSION+'"').encode() in new['ashare/__init__.py'][0].splitlines(),'Wrong reviewed version')
    require(FEATURE.encode() in new['ashare/stock_scope.py'][0],'Missing scope feature')
    root=args.runtime.absolute()
    result={'release':args.release,'code':code_hash(new),'action':args.action}
    if args.action in ('check-local','preflight'):
        verify(root,old,new)
    if args.action in ('preflight','install'):
        result['merged_main']=merged_release(args.repo,args.release)
        verify_health(health(CLOUD),'cloud',VERSION,result['code'])
        if args.action=='preflight' and root==RUNTIME:Service(root).check(BASE_VERSION,code_hash(old))
    if args.action in ('install','rollback'):
        require(root==RUNTIME,'Production operations require the existing research service directory')
        state_dir=root.parent/'code-backups'
        require(state_dir.is_dir() and not state_dir.is_symlink(),'Existing code-backups directory required')
        lock=state_dir/'stock-release.lock'
        fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'r+b') as guard:
            fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
            state=state_dir/('stock-release-'+args.release+'.json')
            require(not state.is_symlink(),'Invalid deployment journal')
            result['status']=transact(root,old,new,args.release,state,Service(root),rollback=args.action=='rollback')
    print(json.dumps(result,sort_keys=True))


if __name__=='__main__':
    main()
