"""Retire expired research files, with independent provenance checks for unique model prompts."""
import fcntl
import json
import os
import re
import sqlite3
import stat
from contextlib import contextmanager, closing, ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .evaluation import SCORE_METHOD, METHOD_SQL, method_params
from .storage import normalize_time

STATE = 'research_retention_cursor_v1'
# Scanning by SQLite rowid bounds the work even when no old files are present.
SOURCES = {
    'snapshots': ('created_at', 'snapshots', 'packet_json'),
    'studies': ('created_at', 'research', 'result_json'),
    'portfolio_decisions': ('created_at', 'portfolio-strategy', 'payload_json'),
    'global_plans': ('created_at', 'global-research', 'payload_json'),
    'selfcheck_runs': ('created_at', 'selfcheck', 'payload_json'),
}
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_FILE = 16 * 1024 * 1024


@contextmanager
def directory(parent, name):
    fd = os.open(name, DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _stat(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _version(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def decode_unique(body):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('duplicate JSON key')
        return result
    return json.loads(body, object_pairs_hook=unique)


def _snapshot_value(body):
    # Dumping sorted values preserves numeric and Boolean distinctions that Python == loses.
    return json.dumps(decode_unique(body), sort_keys=True, allow_nan=False)


def _restore(fd, pending, name):
    try:
        os.link(pending, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    except FileExistsError:
        staged, live = _stat(fd, pending), _stat(fd, name)
        if staged is None or live is None or not os.path.samestat(staged, live):
            return 'conflict'
        # Recovery itself may have stopped after link() and before removing the staging name.
    os.unlink(pending, dir_fd=fd)
    return 'changed'


def _retire(fd, name, validate, apply, cancel, *, recheck_bytes=False):
    """Quarantine before unlink. A replacement racing the rename is restored or kept."""
    pending = '.retention-pending-' + name
    stage = _stat(fd, pending)
    original = _stat(fd, name)
    if stage is None and original is None:
        return 'absent', 0
    current = pending if stage is not None else name
    st = stage if stage is not None else original
    if not stat.S_ISREG(st.st_mode):
        return 'retained', 0
    if st.st_size > MAX_FILE:
        if stage is not None and apply and original is None:
            return _restore(fd, pending, name), 0
        return 'retained', 0
    with os.fdopen(os.open(current, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), 'rb') as f:
        opened = os.fstat(f.fileno())
        if not stat.S_ISREG(opened.st_mode) or _version(opened) != _version(st):
            return 'changed', 0
        body = f.read(MAX_FILE + 1)
        if len(body) != opened.st_size or _version(os.fstat(f.fileno())) != _version(opened):
            return 'changed', 0
        try:
            rejection = validate(body)
        except (ValueError, TypeError):
            # A writer may have replaced the checked file before the earlier quarantine rename.
            # If this run cannot validate the staged bytes, return them to the ordinary path.
            if stage is not None and apply and original is None:
                return _restore(fd, pending, name), 0
            raise
        if rejection:
            if stage is not None and apply and original is None:
                return _restore(fd, pending, name), 0
            return rejection, 0
        if not apply:
            return 'eligible', opened.st_size
        if cancel and cancel.is_set():
            return 'cancelled', 0
        if current == name:
            os.rename(name, pending, src_dir_fd=fd, dst_dir_fd=fd)
        moved = _stat(fd, pending)
        if moved is None:
            return 'changed', 0
        if _version(moved) != _version(opened) or (cancel and cancel.is_set()):
            # Never overwrite a new publisher's filename. Leave any conflicting staged item for review.
            return _restore(fd, pending, name), 0
        if recheck_bytes:
            os.fsync(fd)
            f.seek(0)
            final = _stat(fd, pending)
            if (f.read(MAX_FILE + 1) != body or _version(os.fstat(f.fileno())) != _version(opened)
                    or final is None or _version(final) != _version(opened)
                    or _stat(fd, name) is not None or (cancel and cancel.is_set())):
                return _restore(fd, pending, name), 0
        os.unlink(pending, dir_fd=fd)
        if recheck_bytes:
            os.fsync(fd)
        return 'removed', opened.st_size


def _files(table, identity):
    if table in ('snapshots', 'selfcheck_runs'):
        return [identity + '.json']
    if table == 'studies':
        return ['result.json', 'model-result.json', 'plan.json']
    if table == 'global_plans':
        return ['plan.json']
    return ['validated.json']


def _reference(db, table, identity, name, body, cutoff):
    if table == 'studies' and name == 'plan.json':
        item = json.loads(body)
        if not isinstance(item, dict) or not isinstance(item.get('plan_id'), str):
            return None
        row = db.execute('SELECT id,activated_at,valid_until,payload_json FROM plans WHERE id=? AND study_id=?',
                         (item['plan_id'], identity)).fetchone()
        if not row or normalize_time(row[1]) >= cutoff:
            return None
        return json.dumps({'plan_id': row[0], 'activated_at': row[1], 'valid_until': row[2],
                           **json.loads(row[3])})
    col = SOURCES[table][2]
    row = db.execute(f'SELECT {col} FROM {table} WHERE id=?', (identity,)).fetchone()
    return row[0] if row else None


def protected_sources(db, cutoff):
    """Keep active and held-position baselines, order sources, experiments and open scoring obligations."""
    protected = {table: set() for table in SOURCES}
    watch_plans = {row[0] for row in db.execute(
        "SELECT id FROM plans WHERE status='ACTIVE' OR activated_at>=? OR valid_until>=?", (cutoff, cutoff))}
    watch_plans.update(row[0] for row in db.execute('SELECT DISTINCT plan_id FROM paper_orders'))
    watch_plans.update(row[0] for row in db.execute('SELECT DISTINCT plan_id FROM decisions WHERE plan_id IS NOT NULL'))
    watch_plans.update(row[0] for row in db.execute("""SELECT DISTINCT json_extract(item.value,'$.source_id')
        FROM portfolio_decisions d JOIN json_each(d.payload_json,'$.decisions') item
        WHERE (d.status='ACTIVE' OR d.created_at>=?) AND json_extract(item.value,'$.route')='watchlist'""", (cutoff,)))
    seen_symbols = set()
    for pid, symbol in db.execute('SELECT id,symbol FROM plans ORDER BY activated_at DESC,rowid DESC'):
        if symbol not in seen_symbols:
            seen_symbols.add(symbol)
            watch_plans.add(pid)
    watch_plans.update(row[0] for row in db.execute("""SELECT
        (SELECT id FROM plans WHERE symbol=l.symbol ORDER BY activated_at DESC,rowid DESC LIMIT 1)
        FROM (SELECT DISTINCT symbol FROM paper_lots WHERE qty>0) l"""))
    protected['global_plans'].update(row[0] for row in db.execute("""SELECT id FROM global_plans WHERE status='ACTIVE'
        UNION SELECT plan_id FROM global_orders
        UNION SELECT (SELECT id FROM global_plans WHERE symbol=l.symbol ORDER BY created_at DESC,rowid DESC LIMIT 1)
              FROM (SELECT DISTINCT symbol FROM global_lots WHERE qty>0) l"""))
    protected['portfolio_decisions'].update(row[0] for row in db.execute(
        "SELECT id FROM portfolio_decisions WHERE status='ACTIVE'"))
    by_route = {'watchlist': watch_plans, 'global': protected['global_plans'],
                'portfolio': protected['portfolio_decisions']}
    for route, sid in db.execute(f"""SELECT DISTINCT r.route,r.source_id FROM signal_registry r
        WHERE NOT EXISTS (SELECT 1 FROM signal_scores s WHERE s.signal_id=r.id AND s.method={METHOD_SQL})""", method_params(SCORE_METHOD)):
        if route in by_route:
            by_route[route].add(sid)
    protected['studies'].update(sid for pid, sid in db.execute('SELECT id,study_id FROM plans')
                                if pid in watch_plans)
    protected['snapshots'].update(row[0] for row in db.execute('SELECT DISTINCT snapshot_id FROM experiment_pairs'))
    # Preserve per-symbol latest successful reading baselines even when their authorization has expired.
    seen = set()
    for identity, symbol in db.execute("""SELECT id,symbol FROM studies WHERE model_status='SUCCEEDED'
        ORDER BY created_at DESC,rowid DESC"""):
        if symbol not in seen:
            seen.add(symbol)
            protected['studies'].add(identity)
    for sid, snap in db.execute('SELECT id,snapshot_id FROM studies'):
        if sid in protected['studies'] or snap in protected['snapshots']:
            protected['studies'].add(sid)
            protected['snapshots'].add(snap)
    return protected


def _scan_group(db, wf, table, cursor, cutoff, protected, apply, limit, cancel, report, candidates):
    clock, folder, _ = SOURCES[table]
    rows = db.execute(f'SELECT rowid,id,{clock} FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?',
                      (cursor, limit)).fetchall()
    last = cursor
    for rowid, identity, stamp in rows:
        if cancel and cancel.is_set():
            return last
        last = rowid
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', identity):
            continue
        try:
            recorded = normalize_time(stamp)
        except (ValueError, TypeError, AttributeError):
            report['errors'] += 1
            if len(report['error_examples']) < 5:
                report['error_examples'].append(f'{folder}/{identity}: invalid source timestamp')
            continue
        if recorded >= cutoff:
            continue
        if table == 'studies':
            candidates['studies'].append(identity)
        if identity in protected:
            report['protected_sources_visited'] += 1
            continue
        if table == 'snapshots':
            candidates['snapshots'].append(identity)
        if wf is None:
            continue
        try:
            with directory(wf, folder) as group:
                if table in ('snapshots', 'selfcheck_runs'):
                    _scan_files(db, group, table, identity, cutoff, apply, cancel, report)
                else:
                    with directory(group, identity) as run:
                        _scan_files(db, run, table, identity, cutoff, apply, cancel, report)
        except FileNotFoundError:
            continue
        except (ValueError, OSError, TypeError) as exc:
            report['errors'] += 1
            if len(report['error_examples']) < 5:
                report['error_examples'].append(f'{folder}/{identity}: {type(exc).__name__}')
    return last if len(rows) == limit else 0


def _scan_files(db, fd, table, identity, cutoff, apply, cancel, report):
    for name in _files(table, identity):
        if cancel and cancel.is_set():
            return
        def validate(body):
            reference = _reference(db, table, identity, name, body, cutoff)
            if reference is None or _snapshot_value(body) != _snapshot_value(reference):
                return 'retained'
        state, size = _retire(fd, name, validate, apply, cancel)
        if state != 'absent':
            report[state] = report.get(state, 0) + 1
            report['logical_bytes'] += size


def run(db, root, at, *, apply=False, limit=128, cancel=None):
    """One bounded pass per source. Resume via a compact cursor; dry runs never advance it."""
    if not 1 <= limit <= 4096:
        raise ValueError('retention batch must be between 1 and 4096 records per source')
    cutoff = normalize_time((datetime.fromisoformat(normalize_time(at)) - timedelta(days=14)).isoformat())
    report = {'mode': 'apply' if apply else 'plan', 'cutoff_exclusive': cutoff, 'batch_per_source': limit,
              'logical_bytes': 0, 'protected_sources_visited': 0, 'errors': 0,
              'error_examples': [], 'cursor_after_batch': {}}
    try:
        root_fd = os.open(root, DIRECTORY)
    except FileNotFoundError:
        return report
    try:
        with ExitStack() as stack:
            try:
                fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                report['skipped_locked'] = True
                return report
            wf = stack.enter_context(directory(root_fd, 'workflow')) if _stat(root_fd, 'workflow') else None
            saved = db.execute('SELECT value FROM service_state WHERE key=?', (STATE,)).fetchone()
            cursors = json.loads(saved[0]) if saved else {}
            if cancel and cancel.is_set():
                return report
            protected = protected_sources(db, cutoff)
            candidates = {'snapshots': [], 'studies': []}
            for table in SOURCES:
                if cancel and cancel.is_set():
                    break
                cursors[table] = _scan_group(db, wf, table, cursors.get(table, 0), cutoff, protected[table],
                                             apply, limit, cancel, report, candidates)
            from .prompt_retention import expire_prompts
            report['study_prompts'] = expire_prompts(db, wf, candidates['studies'], cutoff, apply, cancel)
            if 'resume_after_rowid' in report['study_prompts']:
                cursors['studies'] = report['study_prompts']['resume_after_rowid']
            from .snapshot_retention import expire
            report['snapshot_bodies'] = expire(db, candidates['snapshots'], at, cutoff, apply=apply, cancel=cancel,
                                                protected_sources=protected_sources)
            report['cursor_after_batch'] = cursors
            if apply:
                with db:
                    db.execute('INSERT OR REPLACE INTO service_state(key,value) VALUES(?,?)',
                               (STATE, json.dumps(cursors)))
    finally:
        os.close(root_fd)
    return report


def stale_export_cache(db, at, *, apply=False):
    """Only today's display ZIP is served. Preserve signed version/hash for anti-replay."""
    beijing = timezone(timedelta(hours=8))
    today = datetime.fromisoformat(normalize_time(at)).astimezone(beijing).replace(hour=0, minute=0, second=0)
    cutoff = normalize_time(today.isoformat())
    condition = "id=1 AND generated_at<? AND length(archive)>0"
    row = db.execute('SELECT generated_at,sha256,length(archive) FROM strategy_export_cache WHERE ' + condition,
                     (cutoff,)).fetchone()
    if not row:
        return {'eligible': False}
    updated = 0
    if apply:
        with db:
            updated = db.execute("UPDATE strategy_export_cache SET archive=x'' WHERE " + condition
                                 + ' AND generated_at=? AND sha256=?', (cutoff, row[0], row[1])).rowcount
    return {'eligible': True, 'removed': bool(updated), 'logical_bytes': row[2]}


def command(config, mode, at):
    root = Path(config['data_dir']).resolve()
    apply = mode == 'apply'
    if apply and config.get('research_retention_enabled') is not True:
        raise ValueError('执行清理需要先批准并启用 research_retention_enabled；可先运行 plan。')
    path = root / 'agent.sqlite3'
    flags = '?mode=rw' if apply else '?mode=ro'
    if not apply:
        # A WAL-mode main DB can create -shm on a nominally read-only open. Use the published
        # hourly SQLite copy instead so even a preview of a stopped service creates no files.
        with path.open('rb') as f:
            header = f.read(20)
        if header[18:20] == b'\x02\x02':
            copies = [p for p in (root / 'backups' / 'hourly').glob('*.sqlite3')
                      if re.fullmatch(r'\d{8}T\d{2}0000Z\.sqlite3', p.name) and not p.is_symlink()
                      and p.is_file() and not any(Path(str(p) + s).exists() for s in ('-wal','-shm','-journal'))]
            if not copies:
                raise ValueError('主库使用 WAL；只读预演需要一份已完成的小时备份。')
            path = max(copies)
            flags = '?mode=ro&immutable=1'
    with closing(sqlite3.connect(path.as_uri() + flags, uri=True)) as db:
        if not apply:
            db.execute('PRAGMA query_only=ON')
        if config.get('deployment_role') == 'cloud':
            result = stale_export_cache(db, at, apply=apply)
        else:
            result = run(db, root, at, apply=apply)
        return {**result, 'database': str(path)}
