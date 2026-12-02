"""End-of-life projection for historical paper research inputs. Identity and membership remain immutable."""
import json
import sqlite3

from .storage import digest

LEGACY_TRIGGER = """CREATE TRIGGER frozen_snapshot_update BEFORE UPDATE ON snapshots
 BEGIN SELECT RAISE(ABORT,'snapshots are immutable'); END"""
GUARDED_TRIGGER = """CREATE TRIGGER frozen_snapshot_update BEFORE UPDATE ON snapshots
 WHEN NOT EXISTS (
   SELECT 1 FROM snapshot_expiry_request r WHERE r.snapshot_id=OLD.id AND r.original_hash=OLD.packet_hash
     AND NEW.id IS OLD.id AND NEW.batch_id IS OLD.batch_id AND NEW.symbol IS OLD.symbol
     AND NEW.as_of IS OLD.as_of AND NEW.created_at IS OLD.created_at AND NEW.packet_hash IS OLD.packet_hash
     AND r.receipt=NEW.packet_json AND json_extract(r.receipt,'$.retention.status')='EXPIRED'
     AND json_extract(r.receipt,'$.retention.original_sha256')=OLD.packet_hash
     AND json_extract(r.receipt,'$.snapshot_id')=OLD.id AND json_type(r.receipt,'$.memory_source_ids')='array'
     AND julianday(json_extract(r.receipt,'$.retention.expired_at'))-julianday(OLD.created_at)>14
     AND json_extract(OLD.packet_json,'$.retention.status') IS NULL
 )
 BEGIN SELECT RAISE(ABORT,'snapshots are immutable'); END"""
MAX_BATCH_BYTES = 24 * 1024 * 1024
MAX_PACKET_BYTES = 8 * 1024 * 1024
PACKET_FIELDS = set("""schema_version mode snapshot_id symbol as_of batch_id strategy_version stocks evidence
    source_checks limitations internal_lessons local_only_document_count local_only_required_count
    mandatory_coverage document_manifest background_events company_dossier event_profile event_reviews
    external_events learning memory_source_ids previous_research research_policy adopted_guidance
    industry_hypotheses research_membership sizing scope_version""".split())


def install_guard(db):
    """The schema change and expiry run under the same SQLite writer transaction."""
    others = db.execute("""SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='snapshots'
        AND name NOT IN ('frozen_snapshot_update','frozen_snapshot_delete') LIMIT 1""").fetchone()
    if others:
        raise ValueError('快照具有未核对的触发器；未执行到期处理')
    row = db.execute("SELECT sql FROM sqlite_master WHERE name='frozen_snapshot_update'").fetchone()
    if row and row[0] == GUARDED_TRIGGER:
        return
    if not row or ' '.join(row[0].split()) != ' '.join(LEGACY_TRIGGER.split()):
        raise ValueError('无法确认研究快照的原始保护规则')
    db.execute("""CREATE TABLE snapshot_expiry_request(
        snapshot_id TEXT PRIMARY KEY, original_hash TEXT NOT NULL, receipt TEXT NOT NULL)""")
    db.execute('DROP TRIGGER frozen_snapshot_update')
    db.execute(GUARDED_TRIGGER)


def receipt(row, at):
    identity, symbol, as_of, original_hash, raw = row
    packet = json.loads(raw)
    if not isinstance(packet, dict) or packet.get('retention') is not None:
        return None
    # Never retire external/cloud projections, unknown formats, or packets whose identity has drifted.
    if (str(packet.get('schema_version')) != '0.2' or packet.get('mode') != 'paper'
            or packet.get('snapshot_id') != identity or packet.get('symbol') != symbol
            or packet.get('as_of') != as_of or set(packet) - PACKET_FIELDS or digest(raw) != original_hash):
        return None
    source_ids = packet.get('memory_source_ids')
    if source_ids is None:
        source_ids = [item['doc_id'] for item in packet['evidence']]
    if not isinstance(source_ids, list) or any(not isinstance(item, str) for item in source_ids):
        return None
    return json.dumps({'snapshot_id': identity, 'symbol': symbol, 'as_of': as_of,
                       'memory_source_ids': source_ids,
                       'retention': {'status': 'EXPIRED', 'expired_at': at, 'original_sha256': original_hash,
                                     'original_bytes': len(raw.encode()), 'window_days': 14}},
                      ensure_ascii=False, separators=(',', ':'))


def expire(db, ids, at, cutoff, *, apply, cancel, protected_sources):
    """Recheck all live dependency roots under a writer lock before changing the first body."""
    report = {'eligible': 0, 'expired': 0, 'original_logical_bytes': 0, 'receipt_logical_bytes': 0,
              'protected': 0, 'unsupported_or_unpublished': 0}
    if not ids or (cancel and cancel.is_set()):
        return report
    if db.in_transaction:
        raise ValueError('快照留存须使用独立事务')
    wait_ms = db.execute('PRAGMA busy_timeout').fetchone()[0]
    try:
        db.execute('PRAGMA busy_timeout=200')
        try:
            db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        except sqlite3.OperationalError as exc:
            if 'locked' not in str(exc).lower() and 'busy' not in str(exc).lower():
                raise
            report['skipped_locked'] = True
            return report
        protected = protected_sources(db, cutoff)['snapshots']
        for identity in ids:
            if cancel and cancel.is_set():
                report['cancelled'] = True
                break
            if identity in protected:
                report['protected'] += 1
                continue
            # Only a finished, older study qualifies. A snapshot awaiting publication remains intact.
            finding = db.execute("""SELECT n.symbol,n.as_of,n.packet_hash,length(CAST(n.packet_json AS BLOB))
                FROM snapshots n JOIN studies s ON s.snapshot_id=n.id
                WHERE n.id=? AND n.created_at<? AND s.created_at<? AND s.model_status IN ('SUCCEEDED','DEFERRED')
                """, (identity, cutoff, cutoff)).fetchone()
            if not finding or not 0 < finding[3] <= MAX_PACKET_BYTES:
                report['unsupported_or_unpublished'] += 1
                continue
            if report['original_logical_bytes'] + finding[3] > MAX_BATCH_BYTES:
                report['byte_limit_reached'] = True
                break
            raw = db.execute('SELECT packet_json FROM snapshots WHERE id=?', (identity,)).fetchone()[0]
            try:
                marker = receipt((identity, *finding[:3], raw), at)
            except (ValueError, TypeError, KeyError):
                marker = None
            if marker is None or len(marker.encode()) >= finding[3]:
                report['unsupported_or_unpublished'] += 1
                continue
            report['eligible'] += 1
            report['original_logical_bytes'] += finding[3]
            report['receipt_logical_bytes'] += len(marker.encode())
            if apply:
                if report['expired'] == 0:
                    install_guard(db)
                db.execute('INSERT INTO snapshot_expiry_request VALUES(?,?,?)', (identity, finding[2], marker))
                db.execute('UPDATE snapshots SET packet_json=? WHERE id=?', (marker, identity))
                db.execute('DELETE FROM snapshot_expiry_request WHERE snapshot_id=?', (identity,))
                report['expired'] += 1
        if apply and not report.get('cancelled') and not (cancel and cancel.is_set()):
            db.commit()
        else:
            db.rollback()
            if apply:
                report['expired'] = 0
                report['cancelled'] = True
        return report
    finally:
        if db.in_transaction:
            db.rollback()
        db.execute(f'PRAGMA busy_timeout={wait_ms}')
