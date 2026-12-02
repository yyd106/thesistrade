"""Expire the original text of a completed company-study call, keeping its persisted hash."""
import hashlib
import json
import os
import re
import sqlite3
import stat

from .research_retention import MAX_FILE, _restore, _retire, _stat, _version, decode_unique, directory, protected_sources
from .storage import normalize_time

NAME = 'prompt.txt'
PENDING = '.retention-pending-' + NAME
MAX_BATCH_BYTES = 24 * 1024 * 1024
MAX_RECEIPT_BYTES = 64 * 1024


def _receipt(fd):
    info = _stat(fd, 'meta.json')
    if not info or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RECEIPT_BYTES:
        return None
    handle = os.open('meta.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(handle, 'rb') as stream:
        raw = stream.read(MAX_RECEIPT_BYTES + 1)
        if len(raw) != info.st_size or _version(os.fstat(stream.fileno())) != _version(info):
            return None
    value = decode_unique(raw)
    return value if isinstance(value, dict) else None


def _original_calls(db, identities, cutoff):
    # Old stores have no index on plans.study_id. Scan the plan table once for the entire batch.
    plans = db.execute("""SELECT s.id,s.model_status,p.payload_json FROM plans p CROSS JOIN studies s
        WHERE p.study_id IN (SELECT value FROM json_each(?)) AND s.id=p.study_id
        AND p.symbol=s.symbol AND p.activated_at=s.created_at AND s.created_at<?""",
        (json.dumps(identities), cutoff))
    originals = {}
    for study, status, raw in plans:
        try:
            plan = decode_unique(raw)
        except (TypeError, ValueError):
            plan = None
        if not isinstance(plan, dict):
            originals[study] = None
            continue
        if 'research_reuse' not in plan:
            originals[study] = None if study in originals else (status, plan.get('model'))
    return originals


def _verify(original, fd, cutoff, body):
    if not original:
        return 'unverified_receipt'
    status, model = original
    if status not in ('SUCCEEDED', 'DEFERRED') or not isinstance(model, dict):
        return 'unverified_receipt'
    code = model.get('exit_code')
    timeout = model.get('timed_out')
    if ('exit_code' not in model or type(timeout) is not bool
            or (timeout and code is not None) or (not timeout and type(code) is not int)):
        return 'unverified_receipt'
    if status == 'SUCCEEDED' and (timeout or code != 0):
        return 'unverified_receipt'
    expected = model.get('prompt_sha256')
    meta = _receipt(fd)
    if (not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected) or not meta
            or meta.get('prompt_sha256') != expected or meta.get('timed_out') is not timeout
            or 'exit_code' not in meta or type(meta['exit_code']) is not type(code) or meta['exit_code'] != code):
        return 'unverified_receipt'
    try:
        started = normalize_time(meta.get('started_at'))
        finished = normalize_time(meta.get('finished_at'))
    except (TypeError, AttributeError, ValueError):
        return 'unverified_receipt'
    if finished < started:
        return 'unverified_receipt'
    if finished >= cutoff:
        return 'within_window'
    if hashlib.sha256(body).hexdigest() != expected:
        return 'hash_mismatch'
    if type(meta.get('prompt_chars')) is not int or len(body.decode('utf-8')) != meta['prompt_chars']:
        return 'unverified_receipt'


def expire_prompts(db, workflow, identities, cutoff, apply, cancel):
    """A bounded writer transaction freezes the live dependency set until the final unlink."""
    report = {'eligible': 0, 'removed': 0, 'protected': 0, 'logical_bytes': 0}
    if workflow is None or not identities or (cancel and cancel.is_set()) or _stat(workflow, 'research') is None:
        return report
    if db.in_transaction:
        raise ValueError('提示词留存须使用独立事务')
    timeout = db.execute('PRAGMA busy_timeout').fetchone()[0]
    try:
        db.execute('PRAGMA busy_timeout=200')
        try:
            db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        except sqlite3.OperationalError as exc:
            if 'locked' not in str(exc).lower() and 'busy' not in str(exc).lower():
                raise
            report['skipped_locked'] = True
            return report
        protected = protected_sources(db, cutoff)['studies']
        calls = _original_calls(db, identities, cutoff)
        read_bytes = 0
        with directory(workflow, 'research') as research:
            for identity in identities:
                if cancel and cancel.is_set():
                    report['cancelled'] = True
                    break
                try:
                    with directory(research, identity) as fd:
                        pending = _stat(fd, PENDING)
                        live = _stat(fd, NAME)
                        found = pending or live
                        if found is None:
                            continue
                        if identity in protected:
                            report['protected'] += 1
                            if apply and pending and stat.S_ISREG(pending.st_mode):
                                _restore(fd, PENDING, NAME)
                            continue
                        # A nominally large or unrecognized object is handled by the common safe-retire routine.
                        if stat.S_ISREG(found.st_mode) and found.st_size <= MAX_FILE:
                            if read_bytes + found.st_size > MAX_BATCH_BYTES:
                                report['byte_limit_reached'] = True
                                rowid = db.execute('SELECT rowid FROM studies WHERE id=?', (identity,)).fetchone()[0]
                                report['resume_after_rowid'] = rowid - 1
                                break
                            read_bytes += found.st_size
                        def validate(body):
                            try:
                                return _verify(calls.get(identity), fd, cutoff, body)
                            except (TypeError, ValueError, OSError):
                                return 'unverified_receipt'
                        state, size = _retire(fd, NAME, validate, apply, cancel, recheck_bytes=True)
                        report[state] = report.get(state, 0) + 1
                        report['logical_bytes'] += size
                except FileNotFoundError:
                    continue
                except OSError:
                    report['errors'] = report.get('errors', 0) + 1
        return report
    finally:
        if db.in_transaction:
            db.rollback()  # No database rows are changed by prompt expiry.
        db.execute(f'PRAGMA busy_timeout={timeout}')
