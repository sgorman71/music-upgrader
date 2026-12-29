"""One read-only discovery worker. SQLite checkpoints and budgets survive process restarts."""
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import logging
import os
import time

from .adapters import AdapterError, LidarrClient, MetadataRateLimited, TidarrCatalogClient, positive_id
from .metadata import contiguous, reported, rows, summary, text, track, unique_tracks
from .offline_discovery import eligibility
from .offline_store import EvidenceStore, _album
from .offline_watch import Watchlist, LATEST_SQL
from .v2_catalog import collect

HOUR = 3600000
DAY = 24 * HOUR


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


def _initialize(store):
    with store.atomic():
        db = store._db
        db.execute("""CREATE TABLE IF NOT EXISTS sync_state(
            id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 1,
            lidarr_used INTEGER NOT NULL DEFAULT 0, tidarr_used INTEGER NOT NULL DEFAULT 0,
            last_sync INTEGER, state TEXT NOT NULL DEFAULT 'paused', inventory_due INTEGER DEFAULT 0,
            next_read INTEGER NOT NULL DEFAULT 0)""")
        db.execute('INSERT OR IGNORE INTO sync_state(id) VALUES (1)')
        db.execute("""CREATE TABLE IF NOT EXISTS sync_queue(
            album_id INTEGER NOT NULL, territory TEXT NOT NULL, fingerprint TEXT NOT NULL,
            due INTEGER NOT NULL, PRIMARY KEY(album_id,territory))""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_cache(
            id TEXT PRIMARY KEY, expires INTEGER NOT NULL, payload TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS catalog_suppressions(
            album_id INTEGER NOT NULL, territory TEXT NOT NULL, snapshot_id TEXT NOT NULL,
            until_ms INTEGER NOT NULL, PRIMARY KEY(album_id,territory))""")


def status(store):
    _initialize(store)
    row = store._db.execute('SELECT paused,lidarr_used,tidarr_used,last_sync,state FROM sync_state').fetchone()
    Watchlist(store)
    delay = store._db.execute('SELECT coalesce(max(until_ms),0) FROM catalog_cooldown').fetchone()[0]
    return dict(paused=bool(row[0]), lidarr_used=row[1], tidarr_used=row[2], last_sync=row[3],
                state='paused' if row[0] else row[4].replace('budget_', 'budget '), until_ms=delay)


def set_paused(store, paused):
    if type(paused) is not bool:
        raise ValueError('Expected pause flag')
    _initialize(store)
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
        _initialize(store)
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

    def _request(self, provider, fetch):
        self._gate()
        delay = self.db.execute('SELECT next_read FROM sync_state').fetchone()[0] - self.now()
        if delay > 1000:
            raise _Stop('cooldown')
        if delay > 0:
            self.stop.wait(delay / 1000)
        self._gate()
        # Charge before dispatch, including on timeout, HTTP errors or process termination.
        limit = getattr(self.config, provider + '_limit')
        field = 'lidarr_used' if provider == 'lidarr' else 'tidarr_used'
        charged = self.db.execute(f'''UPDATE sync_state SET {field}={field}+1, next_read=?,state='running'
                                      WHERE paused=0 AND {field}<?''', (self.now() + 1000, limit))
        if not charged.rowcount:
            raise _Stop('budget_' + provider)
        try:
            return fetch()
        except MetadataRateLimited as exc:
            self.watch.defer(self.now() + exc.retry_after * 1000)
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
        current = {}
        for record in rows(self._request('lidarr', self.lidarr.all_albums)):
            if not isinstance(record.get('statistics'), dict):
                raise ValueError('Invalid inventory')
            item = summary(record)
            if item['id'] in current:
                raise ValueError('Duplicate library album')
            if item['has_files']:
                data = [item, record['statistics'].get('sizeOnDisk'), record.get('foreignAlbumId')]
                current[item['id']] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        now = self.now()
        with self.store.atomic():
            existing = dict(self.db.execute('SELECT album_id,fingerprint FROM sync_queue WHERE territory=?',
                                            (self.country,)))
            # A detached migration may have populated watches before the first inventory.
            # Do not replace an unread event or advance its recheck deadline on startup.
            watched = dict(self.db.execute("SELECT album_id,next_check_at FROM watches "
                                           "WHERE territory=? AND active=1", (self.country,)))

            def due(aid):
                if aid in existing or aid not in watched:
                    return now
                return watched[aid] if watched[aid] is not None else now + 7 * DAY

            self.db.executemany("""INSERT INTO sync_queue VALUES (?,?,?,?)
                ON CONFLICT(album_id,territory) DO UPDATE SET fingerprint=excluded.fingerprint,due=excluded.due""",
                                ((aid, self.country, fp, due(aid)) for aid, fp in current.items() if existing.get(aid) != fp))
            for aid in existing.keys() - current.keys():
                row = self.db.execute('SELECT metadata FROM snapshots JOIN albums ON library=digest '
                                      'WHERE album_id=? AND territory=? ORDER BY cursor DESC LIMIT 1',
                                      (aid, self.country)).fetchone()
                if row:
                    self.store.ingest(dict(json.loads(row[0]), available=False), [], territory=self.country,
                                      observed_at=now)
                self.db.execute('DELETE FROM sync_queue WHERE album_id=? AND territory=?', (aid, self.country))
            self.db.execute('DELETE FROM sync_cache WHERE expires<=?', (now,))
            self.db.execute('UPDATE sync_state SET inventory_due=?,last_sync=?', (now + 6 * HOUR, now))
            self.watch.refresh()

    def _next(self):
        now = self.now()
        return self.db.execute(f"""
            SELECT q.album_id,q.fingerprint FROM sync_queue q
            LEFT JOIN watches w ON w.album_id=q.album_id AND w.territory=q.territory AND w.active=1
            WHERE q.territory=? AND (q.due<=? OR w.next_check_at<=?)
            AND NOT EXISTS (SELECT 1 FROM catalog_suppressions c JOIN ({LATEST_SQL}) s ON s.id=c.snapshot_id
                WHERE c.album_id=q.album_id AND c.territory=q.territory AND c.until_ms>?)
            ORDER BY coalesce(w.next_check_at<=?,0) DESC,q.due,q.album_id LIMIT 1
        """, (self.country, now, now, now, now)).fetchone()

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
                if eligibility(library) == 'eligible':
                    candidates, meta = collect(library, self.tidarr, self._catalog)
                now = self.now()
                with self.store.atomic():
                    self.store.ingest(library, candidates, territory=self.country, observed_at=now, **meta)
                    self.db.execute('UPDATE sync_queue SET due=? WHERE album_id=? AND territory=?',
                                    (now + 7 * DAY, aid, self.country))
                    self.watch.refresh()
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
