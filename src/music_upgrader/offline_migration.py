"""Reconcile closed SQLite copies. Never open a source for writing or start a worker."""
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time

from .backlog import BacklogService
from .offline_store import EvidenceStore, VERSION
from .offline_watch import LATEST_SQL, Watchlist, set_discovery_settings, set_watch_settings
from .settings import discovery_settings

_HOUR = 3600000
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS v1_requests (
        source_id TEXT PRIMARY KEY, album_id INTEGER, territory TEXT, evidence TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS v1_events (
        source_id TEXT, event TEXT, at INTEGER, event_id INTEGER UNIQUE REFERENCES watch_events(id),
        PRIMARY KEY(source_id,event,at))""",
    """CREATE TABLE IF NOT EXISTS v1_backlog (
        source_id INTEGER PRIMARY KEY, album_id INTEGER, territory TEXT, decision TEXT,
        created_at INTEGER, expires_at INTEGER, undone_at INTEGER, fingerprint TEXT,
        disposition TEXT, snapshot_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS catalog_suppressions (
        album_id INTEGER NOT NULL, territory TEXT NOT NULL, snapshot_id TEXT NOT NULL,
        until_ms INTEGER NOT NULL, PRIMARY KEY(album_id,territory))""",
    """CREATE TABLE IF NOT EXISTS v1_snoozes (
        album_id INTEGER, territory TEXT, snapshot_id TEXT, until_ms INTEGER,
        PRIMARY KEY(album_id,territory))""",
    """CREATE TABLE IF NOT EXISTS v1_deadlines (
        scan_id TEXT, album_id INTEGER, last_attempt_at INTEGER, last_success_at INTEGER,
        next_retry_at INTEGER, held INTEGER, PRIMARY KEY(scan_id,album_id))""",
)

_REQUESTS = """
SELECT t.id,t.run_id,t.album_id,t.requested_at,t.resolved_at,
       json_extract(t.fields_json,'$.country') AS country,
       json_extract(t.source_json,'$.album_id') AS original_album,
       json_extract(t.source_json,'$.musicbrainz_release_id') AS release_id,
       w.queued_at,w.checked_at,w.outcome,w.acknowledged_at,w.confirmation_id,
       r.lifecycle,a.excluded,a.state,a.confirmation_id AS current_confirmation,
       s.country AS confirmation_country,s.source_entity_id AS edition_id,
       c.created_at AS confirmed_at,
       EXISTS(SELECT 1 FROM download_jobs j WHERE j.run_id=t.run_id
              AND j.album_id=t.album_id AND j.attempt_id IS NOT NULL) AS attempted
FROM tidal_add_requests t JOIN runs r ON r.id=t.run_id
JOIN run_albums a ON a.run_id=t.run_id AND a.album_id=t.album_id
LEFT JOIN tidal_watch w ON w.request_id=t.id
LEFT JOIN edition_confirmations c ON c.id=coalesce(w.confirmation_id,a.confirmation_id)
       AND c.run_id=t.run_id AND c.album_id=t.album_id AND c.decision='confirmed'
       AND c.created_at BETWEEN t.requested_at AND t.resolved_at
LEFT JOIN review_snapshots s ON s.id=c.tidal_snapshot_id
ORDER BY t.requested_at,t.id
"""


def _check(db):
    if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('Database integrity or foreign key check failed')


def _digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def _closed(path):
    if (not path.is_file() or path.is_symlink()
            or any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-shm', '-journal'))):
        raise ValueError('Expected a closed, detached single-file SQLite copy')
    return _digest(path)


def _territory(row, fallback):
    country = (row['country'] or '').strip().upper()
    if country in ('UNITED STATES', 'UNITED STATES OF AMERICA', 'USA'):
        country = 'US'
    country = country or row['confirmation_country'] or fallback
    if not re.fullmatch('[A-Z]{2}', country) or row['confirmation_country'] not in (None, '', country):
        return None
    return country


def _active(row):
    return (row['lifecycle'] == 'active' and not row['excluded'] and not row['attempted']
            and (row['resolved_at'] is None or
                 (row['outcome'] == 'available' and row['acknowledged_at'] is None
                  and row['state'] == 'confirmed' and row['confirmation_id']
                  and row['confirmation_id'] == row['current_confirmation'])))


def _recover_release(src, watches, key, request, lib):
    """Fill absent track links only from this request's own plan and the same files."""
    row = src.execute("""SELECT e.result_json,l.summary_json,l.files_json FROM edition_matches e
                         JOIN lidarr_albums l ON l.album_id=e.album_id
                         WHERE e.run_id=? AND e.album_id=? AND l.available AND l.error IS NULL""",
                      (request['run_id'], key[0])).fetchone()
    if not row or not row[2] or lib.get('tracks') or lib.get('tracked_release'):
        return False
    saved = json.loads(row[0]).get('library') or {}
    summary = json.loads(row[1])
    release = saved.get('tracked_release') or {}
    if (not saved.get('complete') or saved.get('release_ambiguous')
            or release.get('foreignReleaseId') != request['release_id']
            or any(not lib.get(k) or lib[k] != saved.get(k) or lib[k] != summary.get(k)
                   for k in ('id', 'artist', 'title', 'file_count', 'track_count'))):
        return False
    tracks = saved.get('tracks') or []
    ids = {t.get('file_id') for t in tracks if t.get('has_file')}
    if (not all(ids) or len(ids) != len(tracks) or len(ids) != lib['track_count']
            or any(len(files) != len(ids) or {f.get('id') for f in files} != ids
                   for files in (lib.get('files') or [], saved.get('files') or [], json.loads(row[2])))):
        return False
    # No catalog observation was made. Leave the search time and completeness unknown.
    watches.store.ingest(dict(lib, tracks=tracks, tracked_release=release,
                              observed_at=saved.get('observed_at')), [], territory=key[1])
    return True


def _watch_group(src, watches, key, records, settings, issues):
    db = watches.db
    try:
        sid, decision, _ = watches._latest(key)
    except ValueError:
        issues.append(['unmapped_request', [row['id'] for row in records]])
        return
    winner = max(records, key=lambda r: (bool(_active(r)), r['requested_at'], r['id']))
    lib = watches.store.inspect(sid)['library']
    if winner['release_id'] and winner['release_id'] != (lib.get('tracked_release') or {}).get('foreignReleaseId'):
        if not _recover_release(src, watches, key, winner, lib):
            issues.append(['release_changed', winner['id']])
            return
        sid, decision, _ = watches._latest(key)
    prior = dict(db.execute('SELECT source_id,evidence FROM v1_requests WHERE album_id=? AND territory=?', key))
    current = {r['id']: json.dumps(r, sort_keys=True) for r in records}
    if prior == current:
        return
    if not prior.keys() <= current.keys() or db.execute("""
            SELECT 1 FROM watch_events e LEFT JOIN v1_events v ON e.id=v.event_id
            WHERE e.album_id=? AND e.territory=? AND v.event_id IS NULL LIMIT 1""", key).fetchone():
        issues.append(['watch_conflict', winner['id']])
        return
    events = []
    for r in records:
        old = json.loads(prior[r['id']]) if r['id'] in prior else None
        if old and (r['requested_at'] != old['requested_at'] or any(
                (r[k] or 0) < (old[k] or 0) for k in ('resolved_at', 'checked_at', 'acknowledged_at'))):
            issues.append(['stale_source', r['id']])
            return
        for event, field in [('requested', 'requested_at'), ('queued', 'queued_at'),
                             (r['outcome'] or 'checked', 'checked_at'), ('confirmed', 'confirmed_at'),
                             ('resolved', 'resolved_at'), ('acknowledged', 'acknowledged_at')]:
            if r[field] is not None:
                events.append((r[field], r['id'], event, r['outcome'] or 'waiting'))
    active = bool(_active(winner))
    status = 'paused' if decision == 'paused' else winner['outcome'] or 'waiting'
    checked = winner['checked_at']
    due = None
    if active and status not in ('available', 'paused'):
        delay = 1 if status == 'error' else settings['hours']
        due = winner['queued_at'] or ((checked or winner['requested_at']) + delay * _HOUR if settings['enabled'] else None)
    notified = checked if winner['outcome'] == 'available' else None
    db.execute("""INSERT INTO watches(album_id,territory,active,snapshot_id,version,status,watched_at,
                  requested_at,checked_at,next_check_at,notified_at,acknowledged_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(album_id,territory) DO UPDATE SET active=excluded.active,
                  snapshot_id=excluded.snapshot_id,version=excluded.version,status=excluded.status,
                  watched_at=excluded.watched_at,requested_at=excluded.requested_at,checked_at=excluded.checked_at,
                  next_check_at=excluded.next_check_at,notified_at=excluded.notified_at,
                  acknowledged_at=excluded.acknowledged_at""",
               (*key, active, sid, VERSION, status, records[0]['requested_at'], winner['requested_at'],
                checked, due, notified, winner['acknowledged_at']))
    for source_id, data in current.items():
        db.execute('INSERT OR REPLACE INTO v1_requests VALUES (?,?,?,?)', (source_id, *key, data))
    for stamp, source_id, event, state in sorted(events, key=lambda e: e[0]):
        if db.execute('SELECT 1 FROM v1_events WHERE source_id=? AND event=? AND at=?',
                      (source_id, event, stamp)).fetchone():
            continue
        eid = db.execute("""INSERT INTO watch_events(album_id,territory,event,at,status,snapshot_id)
                            VALUES(?,?,?,?,?,?)""", (*key, event, stamp, state, sid)).lastrowid
        db.execute('INSERT INTO v1_events VALUES(?,?,?,?)', (source_id, event, stamp, eid))


def _backlog(src, watches, now, issues):
    db = watches.db
    # Refresh only migration-owned snoozes. A later undo must remove the old
    # suppression without deleting a native v2 change to the same album.
    db.execute("""DELETE FROM catalog_suppressions WHERE (album_id,territory,snapshot_id,until_ms)
                  IN (SELECT album_id,territory,snapshot_id,until_ms FROM v1_snoozes)""")
    db.execute('DELETE FROM v1_snoozes')
    latest = {}
    for row in src.execute("""SELECT r.id,r.album_id,r.country,r.decision,r.created_at,r.expires_at,
              coalesce(r.undone_at,b.undone_at) AS undone,r.fingerprint,b.scan_id
              FROM backlog_resolutions r JOIN backlog_batches b ON r.batch_id=b.id ORDER BY r.id"""):
        initial = 'undone' if row['undone'] is not None else 'superseded'
        db.execute('INSERT OR REPLACE INTO v1_backlog VALUES(?,?,?,?,?,?,?,?,?,NULL)',
                   (*tuple(row)[:8], initial))
        if row['undone'] is None:
            latest[row['album_id'],row['country']] = row
    dispositions = Counter()

    def record(row, disposition, sid=None):
        dispositions[disposition] += 1
        db.execute('UPDATE v1_backlog SET disposition=?,snapshot_id=? WHERE source_id=?',
                   (disposition, sid, row['id']))

    for key, row in latest.items():
        expiry = row['expires_at']
        if expiry is not None and expiry <= now:
            record(row, 'expired')
            continue
        if row['decision'] in ('no_match', 'no_lossless'):
            record(row, 'recheck_catalog')
            continue
        item = src.execute('SELECT result_json FROM discovery_items WHERE scan_id=? AND album_id=?',
                           (row['scan_id'], key[0])).fetchone()
        try:
            sid, _, _ = watches._latest(key)
        except ValueError:
            issues.append(['unmapped_backlog', row['id']])
            continue
        evidence = json.loads(item[0]) if item else {}
        lib = watches.store.inspect(sid)['library']
        fingerprint = BacklogService(None, key[1]).fingerprint
        changed = (not item or not lib.get('files') or fingerprint(evidence) != row['fingerprint']
                or fingerprint(dict(evidence, library=lib, library_evidence=lib)) != row['fingerprint'])
        if row['decision'] == 'keep_current':
            # This acknowledges one fingerprint. Never suppress future discovery.
            record(row, 'recheck_changed' if changed else 'retained', sid)
            continue
        if changed:
            issues.append(['backlog_evidence_changed', row['id']])
            continue
        if not expiry:
            # A permanent legacy decision cannot mask newly collected tags.
            issues.append(['confirm_permanent_suppression', row['id']])
            continue
        if db.execute('SELECT 1 FROM catalog_suppressions WHERE album_id=? AND territory=?', key).fetchone():
            issues.append(['snooze_conflict', row['id']])
            continue
        db.execute('INSERT INTO catalog_suppressions VALUES(?,?,?,?)', (*key, sid, expiry))
        db.execute('INSERT INTO v1_snoozes VALUES(?,?,?,?)', (*key, sid, expiry))
        record(row, 'suppressed', sid)
    return dict(dispositions)


def _transfer(src, store, territory, now):
    db = store._db
    issues = []
    watches = Watchlist(store)
    for sql in _SCHEMA:
        db.execute(sql)
    columns = {row[1] for row in db.execute('PRAGMA table_info(v1_backlog)')}
    for name in ('disposition', 'snapshot_id'):
        if name not in columns:
            db.execute('ALTER TABLE v1_backlog ADD COLUMN ' + name + ' TEXT')
    for sid in store.snapshot_ids():
        store.replay(sid)
    visible = db.execute(f"""SELECT count(*) FROM ({LATEST_SQL}) s
                            JOIN decisions d ON d.snapshot_id=s.id AND d.version=?""", (VERSION,)).fetchone()[0]
    if not visible:
        issues.append(['empty_inventory'])
    counts = {}
    for table in ('runs', 'edition_confirmations', 'workflow_events', 'download_jobs', 'import_decisions',
                  'tidal_add_requests', 'tidal_watch', 'backlog_resolutions'):
        counts[table] = src.execute('SELECT count(*) FROM ' + table).fetchone()[0]
    jobs = Counter()
    for state, lifecycle, decision, cleanup in src.execute("""
            SELECT j.state,r.lifecycle,i.state,i.cleanup_state FROM download_jobs j
            JOIN runs r ON r.id=j.run_id LEFT JOIN import_decisions i ON i.job_id=j.id"""):
        closed = lifecycle in ('archived', 'abandoned')
        terminal = decision in ('imported', 'rejected') and cleanup == 'complete'
        if state == 'complete' and closed and decision is None:
            jobs['closed_without_decision'] += 1
        elif state == 'held' and closed and terminal:
            jobs['closed_held_cleaned'] += 1
        elif state == 'complete' and terminal:
            jobs['complete_cleaned'] += 1
        else:
            jobs['unfinished'] += 1
    if jobs['unfinished']:
        issues.append(['unfinished_download_jobs', jobs['unfinished']])
    for table, condition in [
        ('download_authorizations', "state<>'complete'"),
        ('storage_reservations', "state='reserved'"),
        ('download_operation_intents', "state IN ('prepared','unknown')"),
        ('acquisition_attempts', "state IN ('prepared','verifying','needs_reconciliation')"),
        ('import_decisions', "state NOT IN ('imported','rejected') OR cleanup_state IN ('pending','needs_attention')"),
        ('discovery_batches', "state='running'"),
    ]:
        count = src.execute('SELECT count(*) FROM ' + table + ' WHERE ' + condition).fetchone()[0]
        if count:
            issues.append(['unfinished_' + table, count])
    control = dict(src.execute('SELECT * FROM catalog_control WHERE id=1').fetchone())
    schedule = src.execute('SELECT next_check_at FROM discovery_schedule WHERE id=1').fetchone()
    watches.defer(max(control['blocked_until'], control['next_request_at']))
    db.execute("DELETE FROM v1_deadlines")
    for row in src.execute("""SELECT scan_id,album_id,last_attempt_at,last_success_at,next_retry_at,held
                              FROM discovery_failures"""):
        db.execute('INSERT OR REPLACE INTO v1_deadlines VALUES(?,?,?,?,?,?)', tuple(row))
        if row['held']:
            issues.append(['held_retry', row['album_id']])
    pref = src.execute("SELECT value_json FROM preferences WHERE name='tidal_watch'").fetchone()
    settings = json.loads(pref[0]) if pref else {'enabled': True, 'hours': 24}
    if type(settings['enabled']) is not bool or type(settings['hours']) is not int or not 1 <= settings['hours'] <= 720:
        raise ValueError('Invalid v1 watch preference')
    set_watch_settings(store, enabled=settings['enabled'], hours=settings['hours'],
                       discovery_due=schedule[0] if schedule else 0)
    set_discovery_settings(store, discovery_settings(src), backoff_level=control['backoff_level'])
    groups = defaultdict(list)
    for item in src.execute(_REQUESTS):
        row = dict(item)
        country = _territory(row, territory)
        if not country or row['original_album'] != row['album_id']:
            issues.append(['unverified_request_identity', row['id']])
            continue
        row['country'] = country
        if row['outcome'] == 'available' and (not row['confirmation_id'] or not row['checked_at']
                                              or not row['confirmed_at'] or not row['edition_id']):
            issues.append(['unverified_confirmation', row['id']])
            continue
        groups[row['album_id'],country].append(row)
    for key, items in groups.items():
        _watch_group(src, watches, key, items, settings, issues)
    backlog = _backlog(src, watches, now, issues)
    mapped = db.execute('SELECT count(*) FROM v1_requests').fetchone()[0]
    if mapped != counts['tidal_add_requests']:
        issues.append(['request_count_mismatch', counts['tidal_add_requests'], mapped])
    return dict(source_counts=counts, jobs=dict(jobs), visible_albums=visible, mapped=mapped, watch_keys=len(groups),
                watch_events=db.execute('SELECT count(*) FROM v1_events').fetchone()[0],
                cooldown_until=db.execute('SELECT until_ms FROM catalog_cooldown').fetchone()[0],
                prior_backoff=control['backoff_level'], watch_settings=settings,
                backlog=backlog, issues=issues, ready=not issues)


def _state_digest(db):
    """Compare logical contents, including event timestamps and their ordering."""
    digest = hashlib.sha256()
    for name in ('watches', 'watch_events', 'catalog_cooldown', 'catalog_suppressions',
                 'watch_settings', 'discovery_settings', 'v1_requests', 'v1_events', 'v1_deadlines', 'v1_backlog', 'v1_snoozes'):
        digest.update(name.encode())
        for row in db.execute(f'SELECT * FROM {name} ORDER BY 1,2'):
            digest.update(json.dumps(row).encode())
    return digest.hexdigest()


def rehearse(source, baseline, *, territory, output=None, now_ms=None):
    """Default dry run. Publish only a verified new file, never mutate either input."""
    source, baseline = Path(source), Path(baseline)
    if not re.fullmatch('[A-Z]{2}', territory):
        raise ValueError('Expected a two-letter catalog territory')
    if output is not None and Path(output).exists():
        raise FileExistsError('Output must be a new file')
    before = [_closed(p) for p in (source, baseline)]
    now = time.time_ns() // 1000000 if now_ms is None else now_ms
    with tempfile.TemporaryDirectory(dir=Path(output).parent if output else None) as tmp:
        work = Path(tmp) / 'rehearsal.sqlite'
        shutil.copyfile(baseline, work)
        work.chmod(0o600)
        with closing(sqlite3.connect(source.resolve().as_uri()+'?mode=ro&immutable=1', uri=True)) as src:
            src.row_factory = sqlite3.Row
            src.execute('PRAGMA query_only=ON')
            if src.execute('PRAGMA user_version').fetchone()[0] != 17:
                raise ValueError('Expected detached v1 schema 17')
            _check(src)
            with EvidenceStore(work) as store:
                with store.atomic():
                    report = _transfer(src, store, territory, now)
                    if report['ready']:
                        first = _state_digest(store._db)
                        second = _transfer(src, store, territory, now)
                        if report != second or _state_digest(store._db) != first:
                            raise ValueError('Repeated import did not reconcile')
                _check(store._db)
                report['repeat_verified'] = report['ready']
        if before != [_closed(p) for p in (source, baseline)]:
            raise ValueError('Detached input changed')
        report.update(source_sha256=before[0], baseline_sha256=before[1], version=VERSION, published=False)
        if output is not None and report['ready']:
            _closed(work)
            os.link(work, output)
            report.update(published=True, output_sha256=_digest(work))
        return report
