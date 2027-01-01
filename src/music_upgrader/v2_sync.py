"""One read-only discovery worker. SQLite checkpoints and budgets survive process restarts."""
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import logging
import os
import random
import re
import sqlite3
import time

from .adapters import AdapterError, LidarrClient, MetadataRateLimited, TidarrCatalogClient, positive_id
from .track_matching import track_key, words, mbid
from .metadata import contiguous, reported, rows, summary, text, track, unique_tracks
from .offline_discovery import compare, eligibility, _usable
from .offline_store import EvidenceStore, VERSION, _album
from .policy import LOSSY
from .offline_watch import LATEST_SQL, initialize_history, defer_catalog
from .v2_catalog import collect, _edition
from .offline_choices import (_scopes, choices, latest_id, comparison, initialize_manual, manual_choice, manual_exception,
                              manual_preview, recheck_interval, schedule)

HOUR = 3600000
DAY = 24 * HOUR
WAIT_FOR_CHANGE = 2**63 - 1
PRIORITY_RECHECK = -1


@dataclass(frozen=True)
class SyncConfig:
    lidarr_url: str
    tidarr_url: str
    lidarr_key: str = field(repr=False)
    tidarr_key: str = field(default='', repr=False)
    territory: str = 'US'
    lidarr_limit: int = 0  # Accepted for compatibility only. Local reads are unmetered.
    tidarr_limit: int = 0
    enabled: bool = False
    rolling_24h: bool = False
    manual_reserve: int = 0

    def __post_init__(self):
        if type(self.rolling_24h) is not bool:
            raise ValueError('Expected a boolean rolling budget switch')
        if any(type(limit) is not int or limit < 0 for limit in (self.lidarr_limit, self.tidarr_limit)):
            raise ValueError('Invalid cumulative provider budget')
        if (type(self.manual_reserve) is not int or self.manual_reserve < 0 or
                self.manual_reserve and (not self.rolling_24h or self.manual_reserve >= self.tidarr_limit)):
            raise ValueError('Manual reserve requires a larger rolling Tidarr budget')


def initialize_sync(store):
    initialize_history(store)
    with store.atomic():
        db = store._db
        initialize_manual(db)
        # Retire the overlay without changing routine deadlines or request history.
        db.execute('UPDATE watches SET active=0, next_check_at=NULL WHERE active=1')
        db.execute("""CREATE TABLE IF NOT EXISTS upgrade_verifications(
            snapshot_id TEXT PRIMARY KEY REFERENCES snapshots(id),
            previous_id TEXT NOT NULL REFERENCES snapshots(id), verified_at INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS verification_omissions(
            snapshot_id TEXT PRIMARY KEY REFERENCES upgrade_verifications(snapshot_id),
            titles TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_state(
            id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 1,
            lidarr_used INTEGER NOT NULL DEFAULT 0, tidarr_used INTEGER NOT NULL DEFAULT 0,
            last_sync INTEGER, state TEXT NOT NULL DEFAULT 'paused', inventory_due INTEGER DEFAULT 0,
            next_read INTEGER NOT NULL DEFAULT 0)""")
        db.execute('INSERT OR IGNORE INTO sync_state(id) VALUES (1)')
        db.execute("""CREATE TABLE IF NOT EXISTS sync_batch(
            id INTEGER PRIMARY KEY CHECK(id=1), albums INTEGER NOT NULL DEFAULT 0,
            requests INTEGER NOT NULL DEFAULT 0, until_ms INTEGER NOT NULL DEFAULT 0,
            next_catalog INTEGER NOT NULL DEFAULT 0, throttled INTEGER NOT NULL DEFAULT 0)""")
        db.execute('INSERT OR IGNORE INTO sync_batch(id) VALUES (1)')
        db.execute("""CREATE TABLE IF NOT EXISTS sync_queue(
            album_id INTEGER NOT NULL, territory TEXT NOT NULL, fingerprint TEXT NOT NULL,
            due INTEGER NOT NULL, PRIMARY KEY(album_id,territory))""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_cache(
            id TEXT PRIMARY KEY, expires INTEGER NOT NULL, payload TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS catalog_suppressions(
            album_id INTEGER NOT NULL, territory TEXT NOT NULL, snapshot_id TEXT NOT NULL,
            until_ms INTEGER NOT NULL, PRIMARY KEY(album_id,territory))""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_cycle(
            territory TEXT PRIMARY KEY, inventory INTEGER, failed INTEGER DEFAULT 0,
            last_check INTEGER, turn INTEGER DEFAULT 0, initial INTEGER DEFAULT 0,
            watch INTEGER DEFAULT 0, ordinary INTEGER DEFAULT 0)""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_gaps(
            territory TEXT, album_id INTEGER, PRIMARY KEY(territory,album_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_jobs(
            territory TEXT, album_id INTEGER, queued INTEGER, snapshot TEXT, lossy INTEGER,
            step TEXT, failures INTEGER DEFAULT 0, retry INTEGER DEFAULT 0, reason TEXT,
            PRIMARY KEY(territory,album_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_steps(
            territory TEXT, album_id INTEGER, step TEXT, payload TEXT NOT NULL,
            PRIMARY KEY(territory,album_id,step))""")
        db.execute("""CREATE TABLE IF NOT EXISTS library_backoff(
            id INTEGER PRIMARY KEY CHECK(id=1), until_ms INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_charges(
            provider TEXT, at INTEGER, attempts INTEGER NOT NULL, PRIMARY KEY(provider,at))""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_budget(
            id INTEGER PRIMARY KEY CHECK(id=1), rolling INTEGER NOT NULL)""")
        # The previous scheduler wrote inventory_due only after a successful refresh.
        # Its queue has no fingerprint-to-result binding, so only ceilings are trusted.
        db.execute("""INSERT OR IGNORE INTO sync_cycle(territory,inventory)
                      SELECT DISTINCT q.territory, s.inventory_due-? FROM sync_queue q,sync_state s
                      WHERE s.inventory_due>=?""", (6 * HOUR, 6 * HOUR))
        # Bring incomplete imports forward once,
        # letting the normal dispatch gate apply holds and provider cooldowns.
        if db.execute("""SELECT 1 FROM sync_queue q LEFT JOIN sync_jobs j USING(territory,album_id)
                         WHERE j.album_id IS NULL LIMIT 1""").fetchone():
            legacy = db.execute(f"""SELECT q.territory,q.album_id,coalesce(c.inventory,0),
                                    a.metadata,json_extract(d.outcome,'$.status')
                FROM sync_queue q JOIN sync_cycle c ON c.territory=q.territory
                LEFT JOIN sync_jobs j USING(territory,album_id)
                LEFT JOIN ({LATEST_SQL}) s USING(territory,album_id)
                LEFT JOIN albums a ON a.digest=s.library
                LEFT JOIN decisions d ON d.snapshot_id=s.id AND d.version=?
                WHERE j.album_id IS NULL""", (VERSION,)).fetchall()
            for territory, aid, queued, body, label in legacy:
                lossy = any((f.get('codec') or '').lower() in LOSSY
                            for f in json.loads(body or '{}').get('files') or [])
                db.execute('INSERT INTO sync_jobs(territory,album_id,queued,lossy) VALUES (?,?,?,?)',
                           (territory, aid, queued, lossy))
                if label == 'incomplete':
                    db.execute('UPDATE sync_queue SET due=min(due,?) WHERE territory=? AND album_id=? AND due<>?',
                               (queued, territory, aid, WAIT_FOR_CHANGE))


def _queue_imports(db, country, now):
    # Migrated libraries also contain imports without a V1 owner decision.
    # A current job without a snapshot has never completed its V2 pass.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='v1_backlog'").fetchone():
        db.execute(f"""UPDATE sync_queue SET due=? WHERE territory=? AND due>? AND due<>?
            AND album_id IN (SELECT s.album_id FROM ({LATEST_SQL}) s
                JOIN sync_jobs j ON j.album_id=s.album_id AND j.territory=s.territory
                WHERE s.territory=? AND j.snapshot IS NULL AND coalesce(j.retry,0)=0
                AND NOT EXISTS (SELECT 1 FROM review_deferrals h WHERE h.snapshot_id=s.id))""", (now, country, now, WAIT_FOR_CHANGE, country))


def _meaningful(store, result):
    if result['status'] != 'incomplete':
        return result['status'] in ('review', 'recommend', 'no_upgrade', 'not_found')
    row = comparison(store.inspect(result['snapshot_id']))
    return bool(row and row.get('quality') in ('potential', 'none'))


def _stagger_existing(store, country, now):
    db = store._db
    with store.atomic():
        db.execute('CREATE TABLE IF NOT EXISTS sync_stagger(territory TEXT PRIMARY KEY)')
        if not db.execute('INSERT OR IGNORE INTO sync_stagger VALUES(?)', (country,)).rowcount:
            return
        _queue_imports(db, country, now)
        for row in list(_work(db, country)):
            if (not row['id'] or row['snapshot'] != row['id']
                    or row['due'] in (WAIT_FOR_CHANGE, PRIORITY_RECHECK) or row['held']
                    or row['reason'] == 'Lookup failed'):
                continue
            result = json.loads(row['outcome'] or '{}')
            if result and _meaningful(store, result):
                checked = store.inspect(row['id']).get('observed_at')
                if checked:
                    schedule(db, (row['album_id'], country), checked + recheck_interval())


def queue_edition_rechecks(store, country):
    """One operator-initiated pass. Keep snapshots, provider limits and cooldowns."""
    db = store._db
    queued = 0
    with store.atomic():
        for row in list(_work(db, country)):
            if json.loads(row['outcome'] or '{}').get('reason') != 'candidate_incomplete':
                continue
            album = store.inspect(row['id'])['library']
            if not _usable(album, album.get('tracks') or []):
                continue
            key = row['album_id'], country
            if not db.execute('INSERT OR IGNORE INTO manual_followups VALUES (?,?,?,NULL)',
                              (*key, row['id'])).rowcount:
                continue
            db.execute('DELETE FROM sync_steps WHERE album_id=? AND territory=?', key)
            db.execute('UPDATE sync_queue SET due=? WHERE album_id=? AND territory=?', (PRIORITY_RECHECK, *key))
            queued += 1
    return queued


def _budget_mode(db, config, now):
    previous = db.execute('SELECT rolling FROM sync_budget').fetchone()
    if previous == (config.rolling_24h,):
        return
    if config.rolling_24h:
        db.execute('DELETE FROM sync_charges')
        # Historical counters have no trustworthy age. Carry the whole balance
        # for a day when switching from cumulative to rolling, including re-entry.
        for provider in ('lidarr', 'tidarr'):
            used = db.execute(f'SELECT {provider}_used FROM sync_state').fetchone()[0]
            if used:
                db.execute('INSERT INTO sync_charges VALUES (?,?,?)', (provider, now, used))
    db.execute('INSERT OR REPLACE INTO sync_budget VALUES (1,?)', (config.rolling_24h,))


def _tidarr_budget(db, config, now):
    # Keep all attempts in the original ledger. Manual entries are a subset.
    rows = db.execute("""SELECT t.at,t.attempts,coalesce(m.attempts,0)
        FROM sync_charges t LEFT JOIN sync_charges m ON m.provider='manual' AND m.at=t.at
        WHERE t.provider='tidarr' AND t.at>? ORDER BY t.at""", (now - DAY,)).fetchall()
    total, total_due = _window([(at, n) for at, n, _ in rows], config.tidarr_limit)
    background, background_due = _window([(at, n-m) for at, n, m in rows],
                                         config.tidarr_limit - config.manual_reserve)
    return total, background, total_due, max(total_due or 0, background_due or 0) or None


def _window(charges, limit):
    used = remaining = sum(n for _, n in charges)
    for at, n in charges:
        if remaining < limit:
            break
        remaining -= n
        if remaining < limit:
            return used, at + DAY
    return used, None


def _table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _work(db, country):
    """Read one consistent view of the queue, including both temporary and indefinite holds."""
    deadlines = _table(db, 'v1_deadlines')
    join = '''LEFT JOIN (SELECT album_id,max(held) AS held,max(next_retry_at) AS next_retry_at
                         FROM v1_deadlines GROUP BY album_id) r ON r.album_id=q.album_id''' if deadlines else ''
    hold = 'r.held, r.next_retry_at' if deadlines else '0 AS held, 0 AS next_retry_at'
    cursor = db.execute(f"""
        WITH latest AS ({LATEST_SQL})
        SELECT q.album_id, q.fingerprint, q.due, j.queued, j.snapshot, j.lossy, j.retry, j.reason,
               s.id, d.outcome, c.until_ms, {hold}
        FROM sync_queue q
        LEFT JOIN sync_jobs j ON j.album_id=q.album_id AND j.territory=q.territory
        LEFT JOIN latest s ON s.album_id=q.album_id AND s.territory=q.territory
        LEFT JOIN decisions d ON d.snapshot_id=s.id AND d.version=?
        LEFT JOIN catalog_suppressions c ON c.album_id=q.album_id AND c.territory=q.territory
                                         AND c.snapshot_id=s.id
        {join}
        WHERE q.territory=? AND NOT EXISTS (
            SELECT 1 FROM sync_gaps g WHERE g.album_id=q.album_id AND g.territory=q.territory)
        """, (VERSION, country))
    cursor.row_factory = sqlite3.Row
    return cursor


def discovery_start(db):
    row = db.execute('SELECT discovery_due FROM watch_settings').fetchone()
    return row[0] if row else 0


def _timing(row, discovery_due):
    routine = max(row['due'], discovery_due)
    gate = max(row['retry'] or 0, row['until_ms'] or 0, row['next_retry_at'] or 0)
    return max(routine, gate)


def _bucket(row, decision, now):
    state = decision.get('status')
    if state in ('unknown', 'unavailable') and row['snapshot'] == row['id']:
        return 'unknown'
    if state == 'ceiling' and row['due'] == WAIT_FOR_CHANGE:
        return 'ceiling'
    if not state or row['snapshot'] != row['id'] or row['due'] <= now:
        return 'pending'
    if row['reason'] or state == 'incomplete' or not decision.get('evidence_complete'):
        return 'incomplete'
    # A manual decision concerns one edition or a human search, not an automatic search.
    if decision.get('reason') in ('manual_confirmed', 'manual_absent'):
        return 'manual'
    if not decision.get('search_complete') or decision.get('reason') == 'hires_unverified':
        return 'incomplete'
    return 'checked'


def progress(store, config=None, *, now=None):
    """Count inventory members exactly once. Never promote an old snapshot into a fresh check."""
    db = store._db
    now = time.time_ns() // 1000000 if now is None else now
    country = config.territory.upper() if config else 'US'
    counts = dict(unknown=0, ceiling=0, pending=0, incomplete=0, checked=0)
    manual_checked = 0
    cycle = db.execute('SELECT inventory,failed,last_check FROM sync_cycle WHERE territory=?',
                       (country,)).fetchone() if _table(db, 'sync_cycle') else None
    inventory, failed, last_check = cycle or (None, False, None)
    held = 0
    oldest = next_run = None
    current = False
    state, blocker = 'Offline', 'Saved evidence only. Live checks are off.'
    if inventory is None:
        for (outcome,) in db.execute(f"""SELECT d.outcome FROM ({LATEST_SQL}) s
                LEFT JOIN decisions d ON d.snapshot_id=s.id AND d.version=? WHERE s.territory=?""",
                                     (VERSION, country)):
            label = json.loads(outcome)['status'] if outcome else None
            counts[{'unknown': 'unknown', 'unavailable': 'unknown', 'ceiling': 'ceiling',
                    'incomplete': 'incomplete'}.get(label, 'pending')] += 1
    else:
        counts['unknown'] = db.execute('SELECT count(*) FROM sync_gaps WHERE territory=?',
                                       (country,)).fetchone()[0]
        discovery_due = discovery_start(db)
        for row in _work(db, country):
            due = _timing(row, discovery_due)
            bucket = _bucket(row, json.loads(row['outcome'] or '{}'), now)
            if bucket == 'manual':
                manual_checked += 1
                bucket = 'checked'
            counts[bucket] += 1
            if bucket not in ('ceiling', 'checked'):
                queued = row['queued'] or inventory
                # The priority marker is not a timestamp.
                deadline = queued if row['due'] == PRIORITY_RECHECK else row['due']
                since = min(queued, deadline)
                oldest = min(oldest, since) if oldest is not None else since
            if row['held'] or max(row['next_retry_at'] or 0, row['until_ms'] or 0, row['retry'] or 0) > now:
                held += 1
            if not row['held'] and due != WAIT_FOR_CHANGE:
                next_run = min(next_run, due) if next_run is not None else due
    if config and config.enabled and _table(db, 'sync_state'):
        info = status(store, config, now=now)
        due, raw, read = db.execute('SELECT inventory_due,state,next_read FROM sync_state').fetchone()
        current = inventory is not None and not failed and due > now
        resume = max(info['until_ms'], info['batch_until'], read, now)
        next_run = max(resume, min(due, next_run) if next_run is not None else due)
        state, blocker = raw.replace('_', ' ').capitalize(), None
        exhausted = info['tidarr_used'] >= config.tidarr_limit or bool(info['budget_due'])
        if raw == 'authentication':
            state, blocker, next_run = 'Authentication failed', 'Check provider access before resuming.', None
        elif info['paused']:
            state, blocker, next_run = 'Paused', 'Resume discovery in Settings.', None
        elif exhausted:
            state = 'Budget exhausted'
            blocker = ('Background limit reached. Manual comparisons still have capacity. '
                       if info['tidarr_used'] < config.tidarr_limit else
                       'Tidarr limit reached. Lidarr can still prepare albums. ')
            if config.rolling_24h:
                blocker += 'Catalog checks resume as attempts leave the 24-hour window.'
                next_run = max(resume, info['budget_due'] or now)
            else:
                blocker += 'Cumulative limits do not reset automatically.'
                next_run = None
        elif info['until_ms'] > now:
            state, blocker = 'Cooldown', 'Tidarr is cooling down. Lidarr can still prepare albums.'
        elif info['batch_until'] > now:
            state, blocker = 'Batch wait', 'Tidarr is between batches. Lidarr can still prepare albums.'
        elif failed or raw == 'error':
            state, blocker = 'Retrying', 'The latest inventory failed.' if failed else 'A lookup failed. Retry queued.'
        elif held:
            blocker = f'{held} delayed or held by retry rules or saved preferences.'
        elif inventory is None:
            blocker = 'Waiting for the first successful Lidarr inventory.'
    return dict(counts, manual_checked=manual_checked, total=sum(counts.values()), unfinished=sum(counts[k] for k in ('unknown','pending','incomplete')),
                oldest_pending=oldest, last_check=last_check, last_inventory=inventory,
                inventory_current=current, next_run=next_run, state=state, blocker=blocker, held=held,
                healthy=current and not blocker)


def _policy(db):
    row = db.execute('SELECT config FROM discovery_settings').fetchone()
    return json.loads(row[0]) if row else dict(
        request_spacing_seconds=1, recheck_days=7, albums_per_batch=None,
        requests_per_batch=None, wait_min_minutes=None, wait_max_minutes=None)


def status(store, config=None, *, now=None):
    """Read status without competing for a SQLite write lock during page loads."""
    row = store._db.execute('SELECT paused,lidarr_used,tidarr_used,last_sync,state FROM sync_state').fetchone()
    delay = store._db.execute('SELECT coalesce(max(until_ms),0) FROM catalog_cooldown').fetchone()[0]
    albums, requests, until = store._db.execute('SELECT albums,requests,until_ms FROM sync_batch').fetchone()
    rolling = bool(config and config.rolling_24h)
    lidarr, tidarr, budget_due = row[1], row[2], None
    background = tidarr
    if rolling and store._db.execute('SELECT rolling FROM sync_budget').fetchone() == (1,):
        now = time.time_ns() // 1000000 if now is None else now
        lidarr = store._db.execute('SELECT coalesce(sum(attempts),0) FROM sync_charges WHERE provider=? AND at>?',
                                  ('lidarr', now - DAY)).fetchone()[0]
        tidarr, background, _, budget_due = _tidarr_budget(store._db, config, now)
    prepared = store._db.execute("SELECT count(*) FROM sync_steps WHERE step='library_ready' AND territory=?",
                                 (config.territory.upper() if config else 'US',)).fetchone()[0]
    return dict(_policy(store._db), manual_reserve=config.manual_reserve if config else 0,
                background_used=background, prepared=prepared, rolling_24h=rolling, budget_due=budget_due, batch_albums=albums, batch_requests=requests, batch_until=until,
                paused=bool(row[0]), lidarr_used=lidarr, tidarr_used=tidarr, last_sync=row[3],
                state='paused' if row[0] else row[4].replace('budget_', 'budget '), until_ms=delay)


def set_paused(store, paused):
    if type(paused) is not bool:
        raise ValueError('Expected pause flag')
    store._db.execute('UPDATE sync_state SET paused=?,state=?', (paused, 'paused' if paused else 'idle'))


class _Stop(Exception):
    """Leave the current queue entry and its successful projected reads intact."""


class _Failure(Exception):
    pass


def _track_list(raw, aid):
    items = rows(raw)
    if len(items) > 2000 or any(t.get('albumId') != aid for t in items):
        raise ValueError('Invalid library tracks')
    return _album(dict(tracks=unique_tracks([track(t, 'lidarr') for t in items])))['tracks']


def _files(raw, aid):
    files = []
    for item in rows(raw):
        if item.get('albumId') != aid:
            raise ValueError('Invalid library file parent')
        m = item.get('mediaInfo') or {}
        files.append(dict(id=positive_id(item.get('id')), codec=text(m.get('audioCodec')),
                          bits=reported(m.get('audioBits'), r'(\d+)bit'),
                          sample_rate_hz=reported(m.get('audioSampleRate'), r'([\d.]+)kHz', 1000),
                          channels=m.get('audioChannels') if type(m.get('audioChannels')) is int else None))
    return _album(dict(files=files))['files']


def _detail(raw, aid):
    album = summary(raw)
    if album['id'] != aid:
        raise ValueError('Invalid album ID')
    album['musicbrainz_release_group_id'] = text(raw.get('foreignAlbumId'))
    releases = [r for r in rows(raw.get('releases') or []) if r.get('monitored') is True]
    if len(releases) == 1:
        album['tracked_release'] = releases[0]
    return _album(album)


def _fingerprint(record):
    data = [summary(record), record['statistics'].get('sizeOnDisk'), record.get('foreignAlbumId')]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _higher_sample_rate(previous, current):
    """Compare whole editions without assuming their track orders are identical."""
    old, new = previous['files'], current['files']
    if not old or not new:
        return False
    depths = {f.get('bits') for f in old + new}
    if (len(depths) != 1 or any((f.get('codec') or '').lower() != 'flac' for f in old + new)
            or any(not f.get('sample_rate_hz') for f in old + new)):
        return False
    if min(f.get('channels') or 2 for f in new) < max(f.get('channels') or 2 for f in old):
        return False
    return min(f['sample_rate_hz'] for f in new) > max(f['sample_rate_hz'] for f in old)


def _accepted_files(lib, edition):
    """Use the imported subset only when it accounts for the entire accepted edition."""
    tracks = lib['tracks']
    expected = edition.get('tracks') or []
    present = [t for t in tracks if t.get('has_file') and t.get('file_id')]
    missing = [t for t in tracks if not t.get('has_file') and not t.get('file_id')]
    if (not lib['complete'] or lib.get('track_count') != len(tracks)
            or len(present) + len(missing) != len(tracks)
            or not _usable(edition, expected) or len(expected) != len(present)):
        return None, []

    def titles(items):
        return sorted(track_key(re.sub(r'^mt[.]?\s+', 'mount ', t.get('title') or '', flags=re.I))
                      for t in items)

    keys = titles(expected)
    if not all(keys) or keys != titles(present):
        return None, []
    if not missing:
        return lib, []
    # Close numbering gaps in the saved edition only. Preserve Lidarr file IDs.
    imported = []
    discs = {}
    for t in sorted(present, key=lambda t: (t['disc'], t['number'])):
        disc, number = discs.get(t['disc'], (len(discs) + 1, 0))
        discs[t['disc']] = disc, number + 1
        imported.append(dict(t, disc=disc, number=number + 1))
    return dict(lib, tracks=imported, track_count=len(imported), disc_count=len(discs)), [
        t.get('title') or 'Untitled track' for t in missing]


def _edition_title(item):
    # Keep version qualifiers, including remaster years, in the identity.
    return words((item.get('title') or '') + ' ' + (item.get('version') or ''))


def _same_tracks(edition, tracks):
    expected = edition.get('tracks') or []
    if not _usable(edition, expected) or len(expected) != len(tracks):
        return False
    titles = [_edition_title(t) for t in expected]
    repeated = len(set(titles)) != len(titles)
    if repeated and len({t.get('isrc') for t in expected}) != len(expected):
        return False
    for left, right in zip(sorted(expected, key=lambda t: (t['disc'], t['number'])), tracks):
        if (left['disc'], left['number'], _edition_title(left)) != (
                right['disc'], right['number'], _edition_title(right)):
            return False
        a, b = left.get('isrc'), right.get('isrc')
        if (repeated and not (a and b)) or (a and b and a != b):
            return False
        if left.get('duration_ms') and right.get('duration_ms'):
            if abs(left['duration_ms'] - right['duration_ms']) > 5000:
                return False
    return True


def _separate_gain(baseline, alternate, tier):
    files = alternate['files']
    old = baseline['files']
    if (not old or any(not f.get('sample_rate_hz') for f in files)
            or min(f.get('channels') or 2 for f in files) < max(f.get('channels') or 2 for f in old)):
        return False
    if all(f['codec'].lower() == 'flac' and f['bits'] == 24 for f in files):
        return all(f['codec'].lower() in LOSSY or 0 < (f.get('bits') or 0) < 24 for f in old)
    if tier == 'LOSSLESS' and all(f['codec'].lower() in LOSSY for f in old):
        return all(f['codec'].lower() == 'flac' and f['bits'] == 16 for f in files)
    return _higher_sample_rate(baseline, alternate)


def _alternate_fingerprint(record):
    # The artist-scoped and full inventories may expand artist details differently.
    return _fingerprint(dict(record, artist={}, artistId=summary(record)['artist_id']))


def _separate_edition(old, original, offer, client, read):
    edition = offer['album']
    artist = original['artist_id']
    if not artist or not words(original['artist']) or words(original['artist']) != words(edition.get('artist')):
        return None, 'unchanged'
    matches = [r for r in rows(read(client.albums, artist))
               if r.get('artistId') == artist and r.get('id') != original['id']
               and _edition_title(r) == _edition_title(edition)
               and (r.get('statistics') or {}).get('trackFileCount')]
    if len(matches) != 1:
        return None, 'ambiguous' if matches else 'unchanged'
    record = matches[0]
    aid = positive_id(record['id'])
    alternate = _detail(record, aid)
    group = mbid(alternate.get('musicbrainz_release_group_id'))
    if not group or group == mbid(original.get('musicbrainz_release_group_id')):
        return None, 'ambiguous'
    tracks = _track_list(read(client.tracks, aid), aid)
    if not contiguous(tracks, alternate.get('disc_count')) or not _same_tracks(edition, tracks):
        return None, 'incomplete'
    alternate.update(tracks=tracks, files=_files(read(client.track_files, aid), aid), complete=True)
    if eligibility(alternate) not in ('ceiling', 'eligible'):
        return None, 'incomplete'
    if not all(_separate_gain(base, alternate, offer['catalog_tier']) for base in (old, original)):
        return None, 'unchanged'
    return (alternate, _alternate_fingerprint(record)), 'separate'


def verify_upgrade(store, config, sid, client, revision):
    """Verify fresh Lidarr metadata only. Never touch the catalog or audio files."""
    db = store._db
    data = store.inspect(sid)
    old = data['library']
    aid, country = old['id'], data['territory']
    key = aid, country
    state = choices(store, data)
    offer = state['upgrade']
    if (country != config.territory.upper() or latest_id(store, sid) != sid
            or not offer or revision != state['revision']):
        raise KeyError('Stale upgrade')

    def read(fetch, target=aid):
        now = time.time_ns() // 1000000
        if db.execute('SELECT 1 FROM library_backoff WHERE until_ms>?', (now,)).fetchone():
            raise ValueError('Lidarr unavailable')
        with store.atomic():
            db.execute('UPDATE sync_state SET lidarr_used=lidarr_used+1')
            if config.rolling_24h:
                db.execute("""INSERT INTO sync_charges VALUES ('lidarr',?,1)
                    ON CONFLICT(provider,at) DO UPDATE SET attempts=attempts+1""", (now,))
        return fetch(target)

    record = read(client.album)
    lib = _detail(record, aid)
    for field in ('artist_id', 'musicbrainz_release_group_id'):
        if old.get(field) and lib.get(field) and old[field] != lib[field]:
            return sid, 'identity'
    lib['artist'] = lib.get('artist') or old['artist']
    lib['tracks'] = _track_list(read(client.tracks), aid)
    lib['files'] = _files(read(client.track_files), aid)
    lib['complete'] = contiguous(lib['tracks'], lib.get('disc_count'))
    original = lib
    omitted = []
    different_tracks = False
    if offer.get('accepted') or offer.get('manual'):
        lib, omitted = _accepted_files(original, offer['album'])
        if lib is None:
            different_tracks = True
            lib = original
    gate = eligibility(lib)
    if gate not in ('ceiling', 'eligible') or not lib.get('title') or not lib.get('track_count'):
        return sid, 'incomplete'
    formats = {((f.get('codec') or '').lower(), f.get('bits')) for f in lib['files']}
    if len(formats) != 1:
        return sid, 'mixed'
    ceiling = gate == 'ceiling'
    rate_upgrade = not ceiling and _higher_sample_rate(old, lib)
    lossless_upgrade = (formats == {('flac', 16)} and
                        any(f['codec'].lower() in LOSSY for f in old['files']) and
                        all((f.get('bits') or 0) <= 16 or f['codec'].lower() in LOSSY for f in old['files']))
    if different_tracks or not (ceiling or rate_upgrade or lossless_upgrade):
        if eligibility(original) not in ('eligible', 'ceiling'):
            return sid, 'incomplete'
        separate, outcome = _separate_edition(old, original, offer, client, read)
        if different_tracks and outcome == 'unchanged':
            return sid, 'incomplete'
        if not separate:
            return sid, outcome
    else:
        separate = None

    now = time.time_ns() // 1000000
    due = WAIT_FOR_CHANGE if ceiling else now + recheck_interval()
    with store.atomic():
        # Take the write lock after I/O and revalidate against concurrent discovery.
        if not db.execute('''UPDATE sync_queue SET fingerprint=coalesce(?,fingerprint)
                             WHERE album_id=? AND territory=?''',
                          (None if separate else _fingerprint(record), *key)).rowcount:
            raise KeyError('Inventory changed')
        current = choices(store, data)
        if (latest_id(store, sid) != sid or current['revision'] != state['revision'] or not current['upgrade']
                or manual_preview(db, key)):
            raise KeyError('Stale upgrade')
        if separate:
            alternate, fingerprint = separate
            db.execute('''INSERT INTO separate_verifications
                (album_id,territory,snapshot_id,tidal_id,scope,alternate_id,fingerprint,evidence,verified_at)
                VALUES (?,?,?,?,?,?,?,?,?)''',
                (*key, sid, offer['tidal_id'], _scopes(old, offer)['keep'], alternate['id'],
                 fingerprint, json.dumps(alternate), now))
            return sid, 'separate'
        meta = {} if ceiling else {k: data.get(k) for k in
                                   ('manual', 'search_complete', 'search_total', 'search_pages', 'source_complete')}
        result = store.ingest(lib, [] if ceiling else data['candidates'], territory=country,
                              observed_at=max(now, (data.get('observed_at') or 0) + 1), **meta)
        new = result['snapshot_id']
        schedule(db, key, due)
        if rate_upgrade:
            # The same generic Hi-Res tag cannot establish another improvement.
            db.execute('INSERT OR REPLACE INTO review_deferrals VALUES (?,?)', (new, due))
        db.execute('UPDATE sync_jobs SET snapshot=?,lossy=0 WHERE album_id=? AND territory=?', (new, *key))
        db.execute('DELETE FROM manual_followups WHERE album_id=? AND territory=?', key)
        db.execute('INSERT INTO upgrade_verifications VALUES (?,?,?)', (new, sid, now))
        if omitted:
            db.execute('INSERT INTO verification_omissions VALUES (?,?)', (new, json.dumps(omitted)))
    return new, 'verified'


class Scheduler:
    """Drive one inventory refresh or one album per tick, without holding a lock during I/O."""

    def __init__(self, store, config, stop, *, clock=None, clients=None):
        self.store = store
        self.db = store._db
        self.config = config
        self.stop = stop
        self.country = config.territory.upper()
        self.now = clock or (lambda: time.time_ns() // 1000000)
        initialize_sync(store)
        self.discovery_due = discovery_start(self.db)
        self.db.execute('INSERT OR IGNORE INTO sync_cycle(territory) VALUES(?)', (self.country,))
        if config.enabled:
            with store.atomic():
                _budget_mode(self.db, config, self.now())
            _stagger_existing(store, self.country, self.now())
        self.resume_previews = True
        self.repairs = None
        self.job = None
        self.step = None
        self.policy = _policy(self.db)
        self.recheck = self.policy['recheck_days'] * DAY
        self.spacing = self.policy['request_spacing_seconds'] * 1000
        if config.enabled:
            headers = {'X-Api-Key': config.tidarr_key} if config.tidarr_key else {}
            self.lidarr, self.tidarr = clients or (
                LidarrClient(config.lidarr_url, config.lidarr_key),
                TidarrCatalogClient(config.tidarr_url, self.country, headers))

    def _state(self, state):
        if state == 'paused' and self.db.execute("SELECT state FROM sync_state").fetchone()[0] == 'authentication':
            return
        if self.db.execute('SELECT state FROM sync_state').fetchone()[0] != state:
            self.db.execute('UPDATE sync_state SET state=?', (state,))

    def _gate(self):
        if (not self.config.enabled or self.stop.is_set()
                or self.db.execute('SELECT paused FROM sync_state').fetchone()[0]):
            raise _Stop('paused')

    def _at_limit(self, now, manual):
        if not self.config.rolling_24h:
            return self.db.execute('SELECT tidarr_used FROM sync_state').fetchone()[0] >= self.config.tidarr_limit
        total, background, _, _ = _tidarr_budget(self.db, self.config, now)
        return total >= self.config.tidarr_limit or (
            not manual and background >= self.config.tidarr_limit - self.config.manual_reserve)

    def _catalog_block(self, *, manual=False):
        now = self.now()
        if self.db.execute('SELECT 1 FROM catalog_cooldown WHERE until_ms>?', (self.now(),)).fetchone():
            return 'cooldown'
        try:
            self._check_batch()
        except _Stop as exc:
            return str(exc)
        return 'budget_tidarr' if self._at_limit(now, manual) else None

    def _check_batch(self):
        if not self.policy['requests_per_batch']:
            return
        until = self.db.execute('SELECT until_ms FROM sync_batch').fetchone()[0]
        if until > self.now():
            raise _Stop('batch_wait')
        if until:
            with self.store.atomic():
                self.db.execute("""UPDATE discovery_settings SET backoff_level=max(0,backoff_level-1)
                    WHERE EXISTS (SELECT 1 FROM sync_batch WHERE throttled=0 AND requests>0)""")
                self.db.execute('UPDATE sync_batch SET albums=0,requests=0,until_ms=0,throttled=0')

    def _batch_used(self, *, request):
        if not self.policy['requests_per_batch']:
            return
        self.db.execute('UPDATE sync_batch SET requests=requests+1' if request
                        else 'UPDATE sync_batch SET albums=albums+1')
        until, albums, requests = self.db.execute('SELECT until_ms,albums,requests FROM sync_batch').fetchone()
        if not until and (albums >= self.policy['albums_per_batch']
                          or requests >= self.policy['requests_per_batch']):
            delay = random.randint(self.policy['wait_min_minutes'] * 60000,
                                   self.policy['wait_max_minutes'] * 60000)
            self.db.execute('UPDATE sync_batch SET until_ms=?', (self.now() + delay,))

    def _request(self, provider, fetch, *, manual=False):
        self._gate()
        catalog = provider == 'tidarr'
        if catalog:
            block = self._catalog_block(manual=manual)
            if block:
                raise _Stop(block)
            deadline = self.db.execute('SELECT next_catalog FROM sync_batch').fetchone()[0]
            delay = deadline - self.now()
            if delay > max(1000, self.spacing):
                raise _Stop('cooldown')
            if delay > 0:
                if self._next(prepare=True, peek=True):
                    raise _Stop('spacing')
                self.stop.wait(delay / 1000)
            self._gate()
        elif self.db.execute('SELECT 1 FROM library_backoff WHERE until_ms>?', (self.now(),)).fetchone():
            raise _Stop('library_retry')
        # Charge before dispatch, including on timeout, HTTP errors or process termination.
        field = 'lidarr_used' if provider == 'lidarr' else 'tidarr_used'
        with self.store.atomic():
            now = self.now()
            if self.config.rolling_24h:
                if catalog and self._at_limit(now, manual):
                    raise _Stop('budget_' + provider)
                self.db.execute('DELETE FROM sync_charges WHERE at<=?', (now - DAY,))
                self.db.executemany('''INSERT INTO sync_charges VALUES (?,?,1)
                                   ON CONFLICT(provider,at) DO UPDATE SET attempts=attempts+1''',
                                    [(provider, now), ('manual', now)] if manual and catalog else [(provider, now)])
            elif catalog and self.db.execute('SELECT tidarr_used FROM sync_state').fetchone()[0] >= self.config.tidarr_limit:
                raise _Stop('budget_tidarr')
            charged = self.db.execute(f"""UPDATE sync_state SET {field}={field}+1,
                next_read=CASE WHEN ? THEN ? ELSE next_read END,state='running'
                WHERE paused=0""", (catalog, now + 1000))
            if not charged.rowcount:
                raise _Stop('paused')
            if provider == 'tidarr':
                self.db.execute('UPDATE sync_batch SET next_catalog=?', (self.now() + self.spacing,))
                self._batch_used(request=True)
        try:
            return fetch()
        except MetadataRateLimited as exc:
            with self.store.atomic():
                delay = exc.retry_after * 1000
                if provider == 'tidarr' and self.policy['requests_per_batch']:
                    self.db.execute('UPDATE discovery_settings SET backoff_level=min(5,backoff_level+1)')
                    level = self.db.execute('SELECT backoff_level FROM discovery_settings').fetchone()[0]
                    delay = max(delay, 90 * 60000 * 2 ** (level - 1))
                    self.db.execute('UPDATE sync_batch SET throttled=1')
                if catalog:
                    defer_catalog(self.db, self.now() + delay)
                else:
                    self._library_retry(delay)
            if not catalog:
                raise _Stop('library_retry') from None
            raise _Stop('cooldown') from None
        except AdapterError as exc:
            if exc.status in (401, 403):
                self.db.execute("UPDATE sync_state SET paused=1,state='authentication'")
                raise _Stop('authentication') from None
            if catalog:
                self._library_retry(60000)
            else:
                self._library_retry(60000)
            raise _Failure from None

    def _library_retry(self, delay):
        self.db.execute('''INSERT INTO library_backoff VALUES (1,?)
            ON CONFLICT(id) DO UPDATE SET until_ms=max(until_ms,excluded.until_ms)''',
                        (self.now() + delay,))

    def _cached(self, provider, key, fetch, project, *, fresh=False, manual=False):
        self._gate()
        origin = getattr(self.config, provider + '_url')
        digest = hashlib.sha256(json.dumps([provider, origin, self.country, key]).encode()).hexdigest()
        # Separate unfinished job data from the short shared cache. Each provider
        # result is scoped by the job fingerprint and all preceding projected pages.
        self.chain.update(digest.encode())
        self.step = self.chain.hexdigest()
        args = (self.country, self.job, self.step)
        row = None if fresh else self.db.execute('SELECT payload FROM sync_steps WHERE territory=? AND album_id=? AND step=?',
                              args).fetchone()
        if not row:
            row = None if fresh else self.db.execute('SELECT payload FROM sync_cache WHERE id=? AND expires>?',
                                  (digest, self.now())).fetchone()
            if row:
                body = row[0]
            else:
                value = project(self._request(provider, fetch, manual=manual))
                ttl = 15 * 60000 if provider == 'lidarr' else HOUR
                body = json.dumps(value, allow_nan=False)
                self.db.execute('INSERT OR REPLACE INTO sync_cache VALUES (?,?,?)',
                                (digest, self.now() + ttl, body))
            self.db.execute('INSERT OR REPLACE INTO sync_steps VALUES (?,?,?,?)', (*args, body))
        else:
            body = row[0]
        self.chain.update(body.encode())
        return json.loads(body)

    def _catalog(self, key, fetch, project):
        return self._cached('tidarr', key, fetch, project)

    def _library(self, aid, fingerprint, *, fresh=False):
        def read(kind, fetch, parse):
            return self._cached('lidarr', (kind, aid, fingerprint), lambda: fetch(aid),
                                lambda raw: parse(raw, aid), fresh=fresh)
        lib = read('album', self.lidarr.album, _detail)
        if not lib.get('artist'):
            artists = self._cached('lidarr', 'artists', self.lidarr.artists, lambda raw: {
                str(positive_id(a['id'])): text(a.get('artistName')) for a in rows(raw)})
            lib['artist'] = artists.get(str(lib['artist_id']))
        if not lib['artist'] or not lib['title']:
            raise ValueError('Missing library identity')
        lib['tracks'] = read('tracks', self.lidarr.tracks, _track_list)
        lib['files'] = read('files', self.lidarr.track_files, _files)
        lib['complete'] = contiguous(lib['tracks'], lib.get('disc_count'))
        return lib

    def _inventory(self):
        active = self.db.execute('''SELECT id,alternate_id,fingerprint,evidence
            FROM separate_verifications WHERE territory=? AND expired_at IS NULL''',
            (self.country,)).fetchall()
        alternates = {row[1] for row in active}
        fingerprints = {}
        current, seen, unknown = {}, set(), set()
        for record in rows(self._request('lidarr', self.lidarr.all_albums)):
            aid = positive_id(record.get('id'))
            if aid in seen:
                raise ValueError('Duplicate library album')
            seen.add(aid)
            stats = record.get('statistics')
            if not isinstance(stats, dict) or stats.get('trackFileCount') is None:
                # Lidarr can omit statistics for albums with no imported files.
                # Missing statistics alone cannot prove removal or invalidate a ceiling.
                unknown.add(aid)
                continue
            item = summary(record)
            if item['has_files']:
                current[aid] = (_fingerprint(record), item)
                if aid in alternates:
                    fingerprints[aid] = _alternate_fingerprint(record)
        now = self.now()
        with self.store.atomic():
            self.db.execute('UPDATE sync_state SET inventory_due=?,last_sync=?', (now + 6 * HOUR, now))
            self.db.execute('UPDATE sync_cycle SET inventory=?,failed=0 WHERE territory=?', (now, self.country))
            self.db.execute('DELETE FROM sync_gaps WHERE territory=?', (self.country,))
            self.db.executemany('INSERT INTO sync_gaps VALUES (?,?)', ((self.country, aid) for aid in unknown))
            existing = dict(self.db.execute('SELECT album_id,fingerprint FROM sync_queue WHERE territory=?',
                                            (self.country,)))
            due = {}
            removed = []
            lossy = set()
            # A migration supplies evidence but no live queue. Compare the
            # overlapping fields first, then establish the size-aware live fingerprint.
            for aid, digest, body in self.db.execute(f"""SELECT s.album_id,s.library,a.metadata FROM ({LATEST_SQL}) s
                    JOIN albums a ON a.digest=s.library WHERE s.territory=?""", (self.country,)):
                if aid in unknown:
                    continue
                if aid not in current:
                    saved = json.loads(body)
                    if saved.get('available') is not False:
                        removed.append(digest)
                    continue
                fingerprint, item = current[aid]
                saved = json.loads(body)
                if saved.get('available') is False or any(
                        saved.get(k) is not None and item.get(k) is not None and saved[k] != item[k]
                        for k in ('title', 'artist_id', 'file_count', 'track_count')):
                    continue
                if any((f.get('codec') or '').lower() in LOSSY for f in saved.get('files') or []):
                    lossy.add(aid)
                if aid in existing:
                    continue
                if eligibility(saved) == 'ceiling':
                    due[aid] = WAIT_FOR_CHANGE
                else:
                    due[aid] = now + HOUR + int(fingerprint[:12], 16) % (self.recheck - HOUR)
            self.db.executemany("""INSERT INTO sync_queue VALUES (?,?,?,?)
                ON CONFLICT(album_id,territory) DO UPDATE SET fingerprint=excluded.fingerprint,due=excluded.due""",
                                ((aid, self.country, fp, due.get(aid, now)) for aid, (fp, _) in current.items()
                                 if existing.get(aid) != fp))
            for aid, (fp, _) in current.items():
                if aid in existing and existing[aid] != fp:
                    self._discard(aid)
                self.db.execute("""INSERT OR IGNORE INTO sync_jobs(territory,album_id,queued,lossy)
                                   VALUES(?,?,?,?)""", (self.country, aid, now, aid in lossy))
            for aid in existing.keys() - current.keys() - unknown:
                self._discard(aid)
            for digest in removed:
                body = self.db.execute('SELECT metadata FROM albums WHERE digest=?', (digest,)).fetchone()[0]
                self.store.ingest(dict(json.loads(body), available=False), [], territory=self.country,
                                  observed_at=now)
            self.db.executemany('DELETE FROM sync_queue WHERE album_id=? AND territory=?',
                                ((aid, self.country) for aid in existing.keys() - current.keys() - unknown))
            self.db.execute('DELETE FROM sync_cache WHERE expires<=?', (now,))
            if not existing:
                _queue_imports(self.db, self.country, now)

        # A failed file read must not block ordinary inventory or replay the
        # entire library on every retry. Keep unconfirmed evidence until next sync.
        self._recheck_separate(active, fingerprints, unknown, now)

    def _recheck_separate(self, active, fingerprints, unknown, now):
        checked = {}
        for event, alternate, fingerprint, body in active:
            if alternate in unknown:
                continue
            if fingerprints.get(alternate) != fingerprint:
                self.db.execute('UPDATE separate_verifications SET expired_at=? WHERE id=?', (now, event))
                continue
            if alternate not in checked:
                raw = self._request('lidarr', lambda: self.lidarr.track_files(alternate))
                checked[alternate] = _files(raw, alternate)
            if sorted(checked[alternate], key=lambda f: f['id']) != sorted(
                    json.loads(body)['files'], key=lambda f: f['id']):
                self.db.execute('UPDATE separate_verifications SET expired_at=? WHERE id=?', (now, event))

    def _discard(self, aid):
        self.db.execute('DELETE FROM sync_steps WHERE territory=? AND album_id=?', (self.country, aid))
        self.db.execute('DELETE FROM sync_jobs WHERE territory=? AND album_id=?', (self.country, aid))

    def _next(self, *, prepare=False, peek=False):
        now = self.now()
        turn, *served = self.db.execute('SELECT turn,initial,ordinary FROM sync_cycle WHERE territory=?',
                                        (self.country,)).fetchone()
        best = {}
        prepared = {aid for aid, in self.db.execute(
            "SELECT album_id FROM sync_steps WHERE territory=? AND step='library_ready'",
            (self.country,))} if prepare else set()
        for row in _work(self.db, self.country):
            due = _timing(row, self.discovery_due)
            if row['held'] or due > now or row['album_id'] in prepared:
                continue
            outcome = json.loads(row['outcome'] or '{}')
            if not row['snapshot'] or not outcome or outcome['status'] == 'incomplete':
                group = 0
            else:
                group = 1
            # Every fourth turn serves the oldest even with a steady stream of lossy records.
            prefer = served[group] % 4 != 3 and row['lossy']
            key = (row['due'] != PRIORITY_RECHECK, not prefer, row['due'], row['album_id'])
            if group not in best or key < best[group][0]:
                best[group] = key, row
        for offset in range(3):
            slot = (turn + offset) % 3
            group = (0, 0, 1)[slot]
            if group in best:
                if peek:
                    return True
                column = ('initial', 'ordinary')[group]
                self.db.execute(f'UPDATE sync_cycle SET turn=?,{column}={column}+1 WHERE territory=?',
                                ((slot + 1) % 3, self.country))
                row = best[group][1]
                return row['album_id'], row['fingerprint']
        return None

    def _retry(self, aid, reason):
        previous, count = self.db.execute('SELECT step,failures FROM sync_jobs WHERE territory=? AND album_id=?',
                                          (self.country, aid)).fetchone()
        count = count + 1 if previous == self.step else 1
        retry = self.now() + (DAY if count >= 3 else HOUR)
        if count >= 3:
            reason = 'Repeated failures. Retrying in 24 hours.'
            self.db.execute('DELETE FROM sync_steps WHERE territory=? AND album_id=?', (self.country, aid))
        self.db.execute("""UPDATE sync_jobs SET step=?,failures=?,retry=?,reason=?
                           WHERE territory=? AND album_id=?""",
                        (self.step, count, retry, reason, self.country, aid))
        self.db.execute('UPDATE sync_queue SET due=? WHERE album_id=? AND territory=?', (retry, aid, self.country))

    def _next_repair(self):
        # Imported decisions lack a confirmed sync snapshot. Check them once
        # per fingerprint, even if normal catalog work is months away.
        if self.repairs is None:
            now = self.now()
            self.repairs = [
                (r['album_id'], r['fingerprint'], _timing(r, self.discovery_due))
                for r in _work(self.db, self.country)
                if not r['held'] and r['snapshot'] != r['id']
                and max(r['retry'] or 0, r['until_ms'] or 0, r['next_retry_at'] or 0) <= now
                and json.loads(r['outcome'] or '{}').get('status') == 'unknown']
        return self.repairs.pop() if self.repairs else None

    def _finish_preview(self, aid, token):
        current = self._current(aid)
        preview = manual_preview(self.db, (aid, self.country))
        if not current or not preview or preview['token'] != token or preview['state'] != 'ready':
            return
        library = self.store.inspect(current[0])['library']
        album = preview['album']
        if library.get('available') is False:
            return
        if manual_exception(album, compare(library, album)):
            if not self.resume_previews and eligibility(library) == 'eligible':
                schedule(self.db, (aid, self.country), self.now() + recheck_interval())
            return
        manual_choice(self.store, current[0], 'confirmed', token, '', self.now(), recheck_interval())

    def _preview(self, aid, tid, token):
        # A separate checkpoint chain lets previews resume across batch boundaries.
        self.job = -aid
        self.chain = hashlib.sha256(token.encode())
        try:
            def read(key, fetch, project):
                return self._cached('tidarr', key, fetch, project, manual=True)
            album = _edition(self.tidarr, read, {'id': tid})
            state, body = 'ready', json.dumps(album)
        except (_Failure, KeyError, ValueError, TypeError, AttributeError, OverflowError):
            state, body = 'failed', None
        with self.store.atomic():
            self._batch_used(request=False)
            self.db.execute('UPDATE manual_previews SET state=?,payload=? WHERE token=?', (state, body, token))
            self.db.execute('DELETE FROM sync_steps WHERE territory=? AND album_id=?', (self.country, -aid))
            if state == 'ready':
                self._finish_preview(aid, token)

    def _current(self, aid):
        return self.db.execute(f"""SELECT id,json_extract(search,'$.manual') FROM ({LATEST_SQL})
            WHERE album_id=? AND territory=?""", (aid, self.country)).fetchone()

    def tick(self):
        aid = None
        try:
            self._gate()
            if self.resume_previews:
                # Reuse editions fetched by earlier versions. No new catalog reads.
                pending = self.db.execute("SELECT album_id,token FROM manual_previews "
                                          "WHERE territory=? AND state='ready'", (self.country,)).fetchall()
                for album_id, token in pending:
                    with self.store.atomic():
                        self._finish_preview(album_id, token)
                self.resume_previews = False
            due = self.db.execute('SELECT inventory_due FROM sync_state').fetchone()[0]
            first = self.db.execute('SELECT inventory FROM sync_cycle WHERE territory=?', (self.country,)).fetchone()[0]
            if first is None or due <= self.now():
                self._inventory()
                self.repairs = None
            else:
                repair = self._next_repair()
                block = self._catalog_block()
                spacing = self.db.execute('SELECT next_catalog FROM sync_batch').fetchone()[0] > self.now()
                if not spacing and (not block or (block == 'budget_tidarr' and not self._catalog_block(manual=True))):
                    preview = self.db.execute("""SELECT album_id,tidal_id,token FROM manual_previews
                        WHERE territory=? AND state='queued' ORDER BY rowid LIMIT 1""", (self.country,)).fetchone()
                    if preview:
                        self._preview(*preview)
                        return 'running'
                if repair:
                    pending = repair[:2]
                    preparing = bool(block or spacing or repair[2] > self.now())
                else:
                    pending = self._next(prepare=True) if block or spacing else None
                    preparing = pending is not None
                if pending is None:
                    if block:
                        raise _Stop(block)
                    pending = self._next()
                if pending is None:
                    self._state('idle')
                    return 'idle'
                aid, fingerprint = pending
                original = self._current(aid)
                deadline_sql = 'SELECT due FROM sync_queue WHERE album_id=? AND territory=?'
                deadline = self.db.execute(deadline_sql, (aid, self.country)).fetchone()
                self.job, self.step = aid, None
                self.chain = hashlib.sha256(json.dumps([self.country, aid, fingerprint, VERSION]).encode())
                library = self._library(aid, fingerprint, fresh=bool(repair))
                candidates, meta = [], {}
                gate = eligibility(library)
                if gate == 'eligible':
                    # The projected files and tracks already live in sync_steps.
                    # This marker shares their completion and fingerprint invalidation.
                    self.db.execute("INSERT OR IGNORE INTO sync_steps VALUES (?,?,'library_ready','1')",
                                    (self.country, aid))
                    if repair and preparing:
                        # Publish the refreshed baseline without claiming a catalog search.
                        # Keep the projected reads for the normal rate-limited pass.
                        now = self.now()
                        with self.store.atomic():
                            result = self.store.ingest(library, [], territory=self.country, observed_at=now)
                            self.db.execute('UPDATE sync_jobs SET snapshot=?,lossy=? WHERE territory=? AND album_id=?',
                                            (result['snapshot_id'], any((f.get('codec') or '').lower() in LOSSY
                                             for f in library['files']), self.country, aid))
                            self.db.execute('UPDATE sync_queue SET due=? WHERE territory=? AND album_id=?',
                                            (now, self.country, aid))
                        self._state('preparing_library')
                        return 'running'
                    if preparing:
                        self._state('preparing_library')
                        return 'running'
                    if original and original[1] == 'confirmed':
                        tid = self.store.inspect(original[0])['candidates'][0]['id']
                        candidates = [_edition(self.tidarr, self._catalog, {'id': tid})]
                        meta = dict(manual='confirmed')
                    else:
                        candidates, meta = collect(library, self.tidarr, self._catalog)
                elif original and original[1] == 'confirmed' and gate != 'unavailable':
                    candidates = self.store.inspect(original[0])['candidates']
                    meta = dict(manual='confirmed')
                now = self.now()
                with self.store.atomic():
                    # A decision during network I/O may defer the same snapshot.
                    if (self._current(aid) != original or
                            self.db.execute(deadline_sql, (aid, self.country)).fetchone() != deadline):
                        return 'running'
                    result = self.store.ingest(library, candidates, territory=self.country, observed_at=now, **meta)
                    if result['status'] in ('incomplete', 'not_found'):
                        self.db.execute('UPDATE manual_followups SET review_id=? WHERE album_id=? AND territory=?',
                                        (result['snapshot_id'], aid, self.country))
                    else:
                        self.db.execute('DELETE FROM manual_followups WHERE album_id=? AND territory=?',
                                        (aid, self.country))
                    if gate == 'eligible':
                        self._batch_used(request=False)
                    meaningful = _meaningful(self.store, result)
                    due = now + (recheck_interval() if meaningful else self.recheck)
                    if gate == 'ceiling':
                        due = WAIT_FOR_CHANGE
                    self.db.execute('UPDATE sync_queue SET due=? WHERE album_id=? AND territory=?',
                                    (due, aid, self.country))
                    self.db.execute('DELETE FROM sync_steps WHERE territory=? AND album_id=?', (self.country, aid))
                    lossy = any((f.get('codec') or '').lower() in LOSSY for f in library.get('files') or [])
                    self.db.execute('UPDATE sync_jobs SET snapshot=?,lossy=? WHERE territory=? AND album_id=?',
                                    (result['snapshot_id'], lossy, self.country, aid))
                    if result['status'] == 'incomplete' and not meaningful:
                        self.step = 'incomplete'
                        self._retry(aid, 'Incomplete catalog data')
                    else:
                        self.db.execute('''UPDATE sync_jobs SET queued=?,step=NULL,failures=0,retry=0,reason=NULL
                                           WHERE territory=? AND album_id=?''', (now, self.country, aid))
                    self.db.execute('UPDATE sync_cycle SET last_check=? WHERE territory=?', (now, self.country))
                    self.db.execute('UPDATE sync_state SET last_sync=?', (now,))
        except _Stop as exc:
            state = str(exc)
        except (_Failure, KeyError, AttributeError, TypeError, ValueError, OverflowError):
            state = 'error'
            if aid is None:
                self.db.execute('UPDATE sync_cycle SET failed=1 WHERE territory=?', (self.country,))
                self._library_retry(60000)
            else:
                with self.store.atomic():
                    self._retry(aid, 'Lookup failed')
        else:
            state = 'running'
        self._state(state)
        if state == 'spacing':
            return 'running'
        return 'budget' if state.startswith('budget_') else state


def run(database, config, stop):
    """Run in a worker thread, owning one SQLite connection and an exclusive local lock."""
    if not config.enabled:
        return
    fd = os.open(str(database) + '.sync.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with EvidenceStore(database) as store:
            scheduler = Scheduler(store, config, stop)
            while not stop.is_set():
                state = scheduler.tick()
                stop.wait(0.1 if state == 'running' else 10)
    except Exception:
        logging.error('Discovery worker stopped. Check the database, lock and provider configuration.')
        raise
    finally:
        os.close(fd)
