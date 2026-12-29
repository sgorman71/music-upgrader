"""One read-only discovery worker. SQLite checkpoints and budgets survive process restarts."""
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import logging
import os
import random
import time

from .adapters import AdapterError, LidarrClient, MetadataRateLimited, TidarrCatalogClient, positive_id
from .metadata import contiguous, reported, rows, summary, text, track, unique_tracks
from .offline_discovery import eligibility
from .offline_store import EvidenceStore, _album
from .offline_watch import Watchlist, LATEST_SQL
from .v2_catalog import collect

HOUR = 3600000
DAY = 24 * HOUR
WAIT_FOR_CHANGE = 2**63 - 1


@dataclass(frozen=True)
class SyncConfig:
    lidarr_url: str
    tidarr_url: str
    lidarr_key: str = field(repr=False)
    tidarr_key: str = field(default='', repr=False)
    territory: str = 'US'
    lidarr_limit: int = 0
    tidarr_limit: int = 0
    enabled: bool = False

    def __post_init__(self):
        if any(type(limit) is not int or limit < 0 for limit in (self.lidarr_limit, self.tidarr_limit)):
            raise ValueError('Invalid cumulative provider budget')


def initialize_sync(store):
    with store.atomic():
        db = store._db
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


def _policy(db):
    row = db.execute('SELECT config FROM discovery_settings').fetchone()
    return json.loads(row[0]) if row else dict(
        request_spacing_seconds=1, recheck_days=7, albums_per_batch=None,
        requests_per_batch=None, wait_min_minutes=None, wait_max_minutes=None)


def status(store):
    """Read status without competing for a SQLite write lock during page loads."""
    row = store._db.execute('SELECT paused,lidarr_used,tidarr_used,last_sync,state FROM sync_state').fetchone()
    delay = store._db.execute('SELECT coalesce(max(until_ms),0) FROM catalog_cooldown').fetchone()[0]
    albums, requests, until = store._db.execute('SELECT albums,requests,until_ms FROM sync_batch').fetchone()
    return dict(_policy(store._db), batch_albums=albums, batch_requests=requests, batch_until=until,
                paused=bool(row[0]), lidarr_used=row[1], tidarr_used=row[2], last_sync=row[3],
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


class Scheduler:
    """Drive one inventory refresh or one album per tick, without holding a lock during I/O."""

    def __init__(self, store, config, stop, *, clock=None, clients=None):
        self.store = store
        self.db = store._db
        self.config = config
        self.stop = stop
        self.country = config.territory.upper()
        self.now = clock or (lambda: time.time_ns() // 1000000)
        self.watch = Watchlist(store, clock=self.now)
        initialize_sync(store)
        self.policy = _policy(self.db)
        self.recheck = self.policy['recheck_days'] * DAY
        self.spacing = self.policy['request_spacing_seconds'] * 1000
        if config.enabled:
            headers = {'X-Api-Key': config.tidarr_key} if config.tidarr_key else {}
            self.lidarr, self.tidarr = clients or (
                LidarrClient(config.lidarr_url, config.lidarr_key),
                TidarrCatalogClient(config.tidarr_url, self.country, headers))

    def _state(self, state):
        if self.db.execute('SELECT state FROM sync_state').fetchone()[0] != state:
            self.db.execute('UPDATE sync_state SET state=?', (state,))

    def _gate(self):
        if (not self.config.enabled or self.stop.is_set()
                or self.db.execute('SELECT paused FROM sync_state').fetchone()[0]):
            raise _Stop('paused')
        if self.db.execute('SELECT 1 FROM catalog_cooldown WHERE until_ms>?', (self.now(),)).fetchone():
            raise _Stop('cooldown')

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

    def _request(self, provider, fetch):
        self._gate()
        self._check_batch()
        deadline = self.db.execute('SELECT next_read FROM sync_state').fetchone()[0]
        if provider == 'tidarr':
            deadline = max(deadline, self.db.execute('SELECT next_catalog FROM sync_batch').fetchone()[0])
        delay = deadline - self.now()
        if delay > max(1000, self.spacing):
            raise _Stop('cooldown')
        if delay > 0:
            self.stop.wait(delay / 1000)
        self._gate()
        # Charge before dispatch, including on timeout, HTTP errors or process termination.
        limit = getattr(self.config, provider + '_limit')
        field = 'lidarr_used' if provider == 'lidarr' else 'tidarr_used'
        with self.store.atomic():
            charged = self.db.execute(f"""UPDATE sync_state SET {field}={field}+1, next_read=?,state='running'
                                          WHERE paused=0 AND {field}<?""", (self.now() + 1000, limit))
            if not charged.rowcount:
                raise _Stop('budget_' + provider)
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
                self.watch.defer(self.now() + delay)
            raise _Stop('cooldown') from None
        except AdapterError as exc:
            if exc.status in (401, 403):
                set_paused(self.store, True)
            self.watch.defer(self.now() + 60000)
            raise _Failure from None

    def _cached(self, provider, key, fetch, project):
        self._gate()
        origin = getattr(self.config, provider + '_url')
        digest = hashlib.sha256(json.dumps([provider, origin, self.country, key]).encode()).hexdigest()
        row = self.db.execute('SELECT payload FROM sync_cache WHERE id=? AND expires>?',
                              (digest, self.now())).fetchone()
        if row:
            return json.loads(row[0])
        value = project(self._request(provider, fetch))
        ttl = 15 * 60000 if provider == 'lidarr' else HOUR
        self.db.execute('INSERT OR REPLACE INTO sync_cache VALUES (?,?,?)',
                        (digest, self.now() + ttl, json.dumps(value, allow_nan=False)))
        return value

    def _catalog(self, key, fetch, project):
        return self._cached('tidarr', key, fetch, project)

    def _library(self, aid, fingerprint):
        def read(kind, fetch, parse):
            return self._cached('lidarr', (kind, aid, fingerprint), lambda: fetch(aid),
                                lambda raw: parse(raw, aid))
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
                data = [item, stats.get('sizeOnDisk'), record.get('foreignAlbumId')]
                fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
                current[aid] = (fingerprint, item)
        now = self.now()
        with self.store.atomic():
            self.db.execute('UPDATE sync_state SET inventory_due=?,last_sync=?', (now + 6 * HOUR, now))
            existing = dict(self.db.execute('SELECT album_id,fingerprint FROM sync_queue WHERE territory=?',
                                            (self.country,)))
            watched = dict(self.db.execute("SELECT album_id,next_check_at FROM watches "
                                           "WHERE territory=? AND active=1", (self.country,)))
            due = {}
            removed = []
            # A migration supplies evidence and watches but no live queue. Compare the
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
                if aid in existing:
                    continue
                fingerprint, item = current[aid]
                saved = json.loads(body)
                if saved.get('available') is False or any(
                        saved.get(k) is not None and item.get(k) is not None and saved[k] != item[k]
                        for k in ('title', 'artist_id', 'file_count', 'track_count')):
                    continue
                if eligibility(saved) == 'ceiling':
                    due[aid] = WAIT_FOR_CHANGE
                elif aid in watched:
                    due[aid] = max(now + self.recheck, watched[aid] or 0)
                else:
                    due[aid] = now + HOUR + int(fingerprint[:12], 16) % (self.recheck - HOUR)
            self.db.executemany("""INSERT INTO sync_queue VALUES (?,?,?,?)
                ON CONFLICT(album_id,territory) DO UPDATE SET fingerprint=excluded.fingerprint,due=excluded.due""",
                                ((aid, self.country, fp, due.get(aid, now)) for aid, (fp, _) in current.items()
                                 if existing.get(aid) != fp))
            for digest in removed:
                body = self.db.execute('SELECT metadata FROM albums WHERE digest=?', (digest,)).fetchone()[0]
                self.store.ingest(dict(json.loads(body), available=False), [], territory=self.country,
                                  observed_at=now)
            self.db.executemany('DELETE FROM sync_queue WHERE album_id=? AND territory=?',
                                ((aid, self.country) for aid in existing.keys() - current.keys() - unknown))
            self.db.execute('DELETE FROM sync_cache WHERE expires<=?', (now,))
            self.watch.refresh()

    def _next(self):
        now = self.now()
        # A later retry for a single failed album must not pause the whole library.
        retry_gate = ''
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v1_deadlines'").fetchone():
            retry_gate = """AND NOT EXISTS (SELECT 1 FROM v1_deadlines r WHERE r.album_id=q.album_id
                              AND (r.held=1 OR r.next_retry_at>:now))"""
        return self.db.execute(f"""
            SELECT q.album_id,q.fingerprint FROM sync_queue q
            LEFT JOIN watches w ON w.album_id=q.album_id AND w.territory=q.territory AND w.active=1
            WHERE q.territory=:country AND ((q.due<=:now AND :discovery_due<=:now)
                OR (:enabled AND w.next_check_at<=:now AND q.due<>:ceiling))
            {retry_gate}
            AND NOT EXISTS (SELECT 1 FROM catalog_suppressions c JOIN ({LATEST_SQL}) s ON s.id=c.snapshot_id
                WHERE c.album_id=q.album_id AND c.territory=q.territory AND c.until_ms>:now)
            ORDER BY coalesce(:enabled AND w.next_check_at<=:now,0) DESC,q.due,q.album_id LIMIT 1
        """, dict(country=self.country, now=now, enabled=self.watch.enabled,
                  discovery_due=self.watch.discovery_due, ceiling=WAIT_FOR_CHANGE)).fetchone()

    def tick(self):
        aid = None
        try:
            self._gate()
            # Once a cap interrupts a job, don't spend reads from the other provider
            # on repeated refreshes of the same job as cached pages expire.
            state, lidarr_used, tidarr_used, due = self.db.execute(
                'SELECT state,lidarr_used,tidarr_used,inventory_due FROM sync_state').fetchone()
            if ((state == 'budget_lidarr' and lidarr_used >= self.config.lidarr_limit)
                    or (state == 'budget_tidarr' and tidarr_used >= self.config.tidarr_limit)):
                return 'budget'
            self._check_batch()
            if due <= self.now():
                self._inventory()
            else:
                pending = self._next()
                if pending is None:
                    self._state('idle')
                    return 'idle'
                aid, fingerprint = pending
                library = self._library(aid, fingerprint)
                candidates, meta = [], {}
                gate = eligibility(library)
                if gate == 'eligible':
                    candidates, meta = collect(library, self.tidarr, self._catalog)
                now = self.now()
                with self.store.atomic():
                    self.store.ingest(library, candidates, territory=self.country, observed_at=now, **meta)
                    self.watch.refresh()
                    if gate == 'eligible':
                        self._batch_used(request=False)
                    due = WAIT_FOR_CHANGE if gate == 'ceiling' else now + self.recheck
                    watch = self.watch.get(aid, self.country)
                    if watch and watch['active'] and self.watch.enabled:
                        due = max(due, watch['next_check_at'] or 0)
                    self.db.execute('UPDATE sync_queue SET due=? WHERE album_id=? AND territory=?',
                                    (due, aid, self.country))
                    self.db.execute('UPDATE sync_state SET last_sync=?', (now,))
        except _Stop as exc:
            state = str(exc)
        except (_Failure, KeyError, AttributeError, TypeError, ValueError, OverflowError):
            state = 'error'
            if aid is None:
                self.watch.defer(self.now() + 60000)
            else:
                with self.store.atomic():
                    self.watch.failed(aid, self.country)
                    self.db.execute('UPDATE sync_queue SET due=? WHERE album_id=? AND territory=?',
                                    (self.now() + HOUR, aid, self.country))
        else:
            state = 'running'
        self._state(state)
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
