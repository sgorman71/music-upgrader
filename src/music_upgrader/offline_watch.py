"""Local watches over saved discovery decisions. No provider access or background work."""
import json
import time

from .offline_store import VERSION

_SETTINGS = """CREATE TABLE IF NOT EXISTS watch_settings (
    id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL,
    hours INTEGER NOT NULL, discovery_due INTEGER NOT NULL)"""

_DISCOVERY = """CREATE TABLE IF NOT EXISTS discovery_settings (
    id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL, backoff_level INTEGER NOT NULL)"""

_SCHEMA = (
    _DISCOVERY,
    _SETTINGS,
    """CREATE TABLE IF NOT EXISTS watches (
        album_id INTEGER NOT NULL, territory TEXT NOT NULL, active INTEGER NOT NULL,
        snapshot_id TEXT NOT NULL, version TEXT NOT NULL, status TEXT NOT NULL,
        watched_at INTEGER NOT NULL, requested_at INTEGER, checked_at INTEGER, next_check_at INTEGER,
        notified_at INTEGER, acknowledged_at INTEGER, PRIMARY KEY(album_id,territory),
        FOREIGN KEY(snapshot_id,version) REFERENCES decisions(snapshot_id,version))""",
    """CREATE TABLE IF NOT EXISTS watch_events (
        id INTEGER PRIMARY KEY, album_id INTEGER NOT NULL, territory TEXT NOT NULL,
        event TEXT NOT NULL, at INTEGER NOT NULL, status TEXT NOT NULL, snapshot_id TEXT NOT NULL,
        FOREIGN KEY(album_id,territory) REFERENCES watches(album_id,territory))""",
    """CREATE TABLE IF NOT EXISTS catalog_cooldown (
        id INTEGER PRIMARY KEY CHECK(id=1), until_ms INTEGER NOT NULL)""",
)

# Shared by the portal and watches. An older archive imported later must not
# override a more recent observation. Use insertion order only to resolve ties.
LATEST_SQL = """
SELECT s.cursor,s.id,s.album_id,s.territory,s.library,s.search FROM snapshots s
WHERE s.cursor=(
    SELECT t.cursor FROM snapshots t JOIN albums a ON a.digest=t.library
    WHERE t.album_id=s.album_id AND t.territory=s.territory
    ORDER BY coalesce(json_extract(t.search,'$.observed_at'),
                      json_extract(a.metadata,'$.observed_at'),0) DESC,t.cursor DESC LIMIT 1)
"""

_ENTRY = """
SELECT w.album_id,w.territory,w.active,w.snapshot_id,w.version,w.status,w.watched_at,
       w.requested_at,w.checked_at,w.next_check_at,w.notified_at,w.acknowledged_at,
       json_extract(a.metadata,'$.artist') AS artist, json_extract(a.metadata,'$.title') AS title,
       json_extract(d.outcome,'$.status') AS decision, json_extract(d.outcome,'$.reason') AS reason
FROM watches w JOIN snapshots s ON s.id=w.snapshot_id JOIN albums a ON s.library=a.digest
JOIN decisions d ON d.snapshot_id=w.snapshot_id AND d.version=w.version
"""
_UNREAD = "(w.active=1 AND w.status='available' AND w.notified_at IS NOT NULL AND w.acknowledged_at IS NULL)"
_PAUSED = {'unknown', 'ceiling', 'unavailable'}
_LABELS = {
    'waiting': 'Waiting for a catalog match',
    'waiting_for_quality': 'Found on Tidal · Waiting for better quality',
    'available': 'Upgrade available',
    'review': 'Possible match',
    'incomplete': 'Check incomplete',
    'paused': 'Monitoring paused',
    'error': 'Check failed · Retry pending',
}

# Automatic discovery stays independent of explicit watches and external requests.
# A stopped watch must never reappear just because a new search is negative.
_MISSING = f"""
    SELECT s.album_id,s.territory,s.id AS snapshot_id,
           json_extract(a.metadata,'$.artist') AS artist, json_extract(a.metadata,'$.title') AS title,
           json_extract(s.search,'$.observed_at') AS checked_at
    FROM ({LATEST_SQL}) s JOIN albums a ON a.digest=s.library
    JOIN decisions d ON d.snapshot_id=s.id AND d.version=?
    WHERE json_extract(d.outcome,'$.status')='not_found'
      AND json_extract(d.outcome,'$.search_complete')=1
      AND json_extract(d.outcome,'$.evidence_complete')=1
      AND NOT EXISTS (SELECT 1 FROM watches w WHERE w.album_id=s.album_id AND w.territory=s.territory)
"""


def _status(decision):
    if decision in _PAUSED:
        return 'paused'
    return {'recommend': 'available', 'no_upgrade': 'waiting_for_quality', 'not_found': 'waiting',
            'incomplete': 'incomplete', 'review': 'review'}[decision]


def initialize_history(store):
    """Keep imported request history and shared discovery settings available."""
    with store.atomic():
        for statement in _SCHEMA:
            store._db.execute(statement)


def defer_catalog(db, until_ms):
    if type(until_ms) is not int or until_ms < 0:
        raise ValueError('Invalid cooldown')
    db.execute("""INSERT INTO catalog_cooldown VALUES (1,?)
                  ON CONFLICT(id) DO UPDATE SET until_ms=max(until_ms,excluded.until_ms)""", (until_ms,))


def set_discovery_settings(store, settings, *, backoff_level=0):
    """Validate the detached v1 policy during migration. No v1 runtime dependency."""
    from .settings import BOUNDS
    if (not isinstance(settings, dict) or type(backoff_level) is not int or not 0 <= backoff_level <= 5
            or any(type(settings.get(key)) is not int or not low <= settings[key] <= high
                   for key, (low, high) in BOUNDS.items())
            or settings['wait_min_minutes'] > settings['wait_max_minutes']):
        raise ValueError('Invalid migrated discovery settings')
    with store.atomic():
        store._db.execute(_DISCOVERY)
        store._db.execute('INSERT OR REPLACE INTO discovery_settings VALUES (1,?,?)',
                          (json.dumps({key: settings[key] for key in BOUNDS}, sort_keys=True), backoff_level))


def set_watch_settings(store, *, enabled, hours, discovery_due=0):
    """Persist the owner's cadence and ordinary discovery deadline during migration."""
    if (type(enabled) is not bool or type(hours) is not int or not 1 <= hours <= 720
            or type(discovery_due) is not int or discovery_due < 0):
        raise ValueError('Invalid migrated watch settings')
    with store.atomic():
        store._db.execute(_SETTINGS)
        store._db.execute('INSERT OR REPLACE INTO watch_settings VALUES (1,?,?,?)',
                          (enabled, hours, discovery_due))


class Watchlist:
    """Use a dedicated offline EvidenceStore, with all times in epoch milliseconds."""

    def __init__(self, store, *, clock=None, interval_ms=7 * 86400000):
        if type(interval_ms) is not int or interval_ms < 1:
            raise ValueError('Expected positive recheck interval')
        self.clock = clock or (lambda: time.time_ns() // 1000000)
        self.enabled = True
        self.discovery_due = 0
        self.interval = interval_ms
        self.store = store
        self.db = store._db
        initialize_history(store)
        with store.atomic():
            settings = self.db.execute('SELECT enabled,hours,discovery_due FROM watch_settings').fetchone()
            if settings:
                self.enabled = bool(settings[0])
                self.interval = settings[1] * 3600000
                self.discovery_due = settings[2]

    def _entries(self, clause, params=()):
        cursor = self.db.execute(_ENTRY + clause, params)
        keys = [col[0] for col in cursor.description]
        for row in cursor:
            entry = dict(zip(keys, row))
            entry['active'] = bool(entry['active'])
            entry['automatic'] = False
            entry['label'] = _LABELS.get(entry['status'], entry['status'].capitalize())
            entry['unread'] = (entry['active'] and entry['status'] == 'available'
                               and entry['notified_at'] is not None and entry['acknowledged_at'] is None)
            if entry['status'] == 'error':
                entry['reason'] = 'check_failed'
            if entry['status'] in ('error', 'incomplete'):
                # Keep the last confirmed finding visible while the latest attempt retries.
                last = self.db.execute("""
                    SELECT json_extract(d.outcome,'$.status') FROM watch_events e
                    JOIN decisions d ON d.snapshot_id=e.snapshot_id AND d.version=?
                    WHERE e.album_id=? AND e.territory=?
                      AND json_extract(d.outcome,'$.status') IN ('not_found','no_upgrade','recommend')
                    ORDER BY e.id DESC LIMIT 1
                """, (VERSION, entry['album_id'], entry['territory'])).fetchone()
                if last:
                    entry['label'] += ' · Previously: ' + _LABELS[_status(last[0])]
            yield entry

    def get(self, album_id, territory):
        return next(self._entries('WHERE w.album_id=? AND w.territory=?', (album_id, territory.upper())), None)

    def entries(self, *, include_inactive=False):
        clause = '' if include_inactive else 'WHERE w.active=1 '
        return list(self._entries(clause + 'ORDER BY w.watched_at DESC,w.album_id,w.territory'))

    def unread_count(self):
        return self.db.execute(f'SELECT COUNT(*) FROM watches w WHERE {_UNREAD}').fetchone()[0]

    def page(self, offset=0, limit=31):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid watchlist page')
        return list(self._entries(f'WHERE w.active=1 ORDER BY {_UNREAD} DESC,w.watched_at DESC,'
                                  'w.album_id,w.territory LIMIT ? OFFSET ?', (limit, offset)))

    def _visible_missing(self):
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='manual_previews'").fetchone():
            return _MISSING + """ AND NOT EXISTS (SELECT 1 FROM manual_previews p
                WHERE p.album_id=s.album_id AND p.territory=s.territory AND p.state IN ('queued','ready'))"""
        return _MISSING

    def list_count(self, missing=False):
        if missing:
            return self.db.execute(f'SELECT count(*) FROM ({self._visible_missing()})', (VERSION,)).fetchone()[0]
        return self.db.execute('SELECT count(*) FROM watches WHERE active=1').fetchone()[0]

    def missing_page(self, offset=0, limit=31):
        """Show complete negative searches without creating fake watch records."""
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid missing page')
        queue = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_queue'").fetchone()
        if queue:
            query = f'SELECT m.*,q.due FROM ({self._visible_missing()}) m LEFT JOIN sync_queue q USING(album_id,territory)'
        else:
            query = f'SELECT m.*,NULL AS due FROM ({self._visible_missing()}) m'
        rows = self.db.execute(query + ' ORDER BY m.artist COLLATE NOCASE,m.title,m.album_id,m.territory '
                               'LIMIT ? OFFSET ?', (VERSION, limit, offset))
        keys = [col[0] for col in rows.description]
        return [dict(zip(keys, row), active=False, automatic=True, requested_at=None, unread=False,
                     status='waiting', label='Missing from Tidal', decision='not_found',
                     next_check_at=row[-1]) for row in rows]

    def schedule_missing(self, album_id=None, territory=None):
        """Advance ordinary rechecks using complete negative evidence only."""
        if not self.enabled:
            return
        query = _MISSING
        args = (VERSION,)
        if territory is not None:
            query += ' AND s.territory=?'
            args += (territory,)
        if album_id is not None:
            query += ' AND s.album_id=?'
            args += (album_id,)
        self.db.execute(f"""
            UPDATE sync_queue AS q SET due=m.checked_at+?
            FROM ({query}) AS m
            WHERE q.album_id=m.album_id AND q.territory=m.territory
              AND m.checked_at IS NOT NULL AND q.due>m.checked_at+?
        """, (self.interval, *args, self.interval))

    def notifications(self):
        return list(self._entries(f'WHERE {_UNREAD} ORDER BY w.notified_at DESC'))

    def history(self, album_id, territory):
        return [dict(event=event, at=at, status=status, snapshot_id=sid)
                for event, at, status, sid in self.db.execute(
                    'SELECT event,at,status,snapshot_id FROM watch_events '
                    'WHERE album_id=? AND territory=? ORDER BY id DESC', (album_id, territory.upper()))]

    def _event(self, key, event, now):
        self.db.execute("""INSERT INTO watch_events(album_id,territory,event,at,status,snapshot_id)
                           SELECT album_id,territory,?,?,status,snapshot_id FROM watches
                           WHERE album_id=? AND territory=?""", (event, now, *key))

    def _latest(self, key):
        row = self.db.execute(f"""
            SELECT s.id,d.outcome,json_extract(s.search,'$.observed_at')
            FROM ({LATEST_SQL}) s LEFT JOIN decisions d ON d.snapshot_id=s.id AND d.version=?
            WHERE s.album_id=? AND s.territory=?""", (VERSION, *key)).fetchone()
        if not row or not row[1]:
            raise ValueError('No current saved decision for this album and territory')
        sid, outcome, checked = row
        return sid, _status(json.loads(outcome)['status']), checked

    def _deadline(self, status, now):
        return None if not self.enabled or status in ('paused', 'available') else now + self.interval

    def watch(self, album_id, territory):
        key = album_id, territory.upper()
        with self.store.atomic():
            current = self.get(*key)
            if not current or not current['active']:
                sid, status, checked = self._latest(key)
                now = self.clock()
                self.db.execute("""
                    INSERT INTO watches(album_id,territory,active,snapshot_id,version,status,watched_at,
                                        checked_at,next_check_at) VALUES (?,?,1,?,?,?,?,?,?)
                    ON CONFLICT(album_id,territory) DO UPDATE SET active=1,
                      snapshot_id=excluded.snapshot_id,version=excluded.version,status=excluded.status,
                      watched_at=excluded.watched_at,checked_at=excluded.checked_at,
                      next_check_at=excluded.next_check_at,notified_at=NULL,acknowledged_at=NULL""",
                    (*key, sid, VERSION, status, now, checked, self._deadline(status, now)))
                self._event(key, 'watched', now)
            return self.get(*key)

    def confirm(self, album_id, territory):
        """Record a user's explicit confirmation of an external request. Never submit it."""
        key = album_id, territory.upper()
        with self.store.atomic():
            if self._latest(key)[1] != 'waiting':
                raise ValueError('A completed unsuccessful search is required')
            current = self.watch(*key)
            if current['status'] != 'waiting':
                raise ValueError('Refresh saved evidence before recording a request')
            if current['requested_at'] is None:
                now = self.clock()
                self.db.execute('UPDATE watches SET requested_at=? WHERE album_id=? AND territory=?', (now, *key))
                self._event(key, 'requested', now)
            return self.get(*key)

    def unwatch(self, album_id, territory):
        key = album_id, territory.upper()
        with self.store.atomic():
            changed = self.db.execute('UPDATE watches SET active=0,next_check_at=NULL '
                                      'WHERE album_id=? AND territory=? AND active=1', key)
            if changed.rowcount:
                self._event(key, 'unwatched', self.clock())
            return self.get(*key)

    def acknowledge(self, album_id, territory):
        key = album_id, territory.upper()
        with self.store.atomic():
            current = self.get(*key)
            if current and current['unread']:
                now = self.clock()
                self.db.execute('UPDATE watches SET acknowledged_at=? WHERE album_id=? AND territory=?',
                                (now, *key))
                self._event(key, 'acknowledged', now)
            return self.get(*key)

    def refresh(self):
        """Apply newer evidence and repair the previous availability-only watch policy."""
        changed = 0
        with self.store.atomic():
            for entry in self.entries():
                key = entry['album_id'], entry['territory']
                sid, status, checked = self._latest(key)
                same = sid == entry['snapshot_id']
                # Existing "available" records include low-quality matches with no deadline.
                # Repair these even when the decision and evidence have not changed.
                repair = status == 'waiting_for_quality' and entry['status'] == 'available'
                if same and VERSION == entry['version'] and not repair:
                    continue
                now = self.clock()
                deadline = self._deadline(status, now)
                if same:
                    if deadline is not None:
                        deadline = entry['next_check_at'] or self._deadline(
                            status, entry['checked_at'] or checked or entry['watched_at'])
                    checked = entry['checked_at'] or checked
                # An incomplete search cannot establish either presence or absence.
                notified, ack = entry['notified_at'], entry['acknowledged_at']
                if status in ('waiting', 'waiting_for_quality'):
                    notified = ack = None
                event = 'refreshed'
                if status == 'waiting_for_quality' and entry['status'] != status:
                    event = 'waiting_for_quality'
                if status == 'available' and entry['status'] != 'available' and notified is None:
                    notified, event = now, 'available'
                self.db.execute("""
                    UPDATE watches SET snapshot_id=?,version=?,status=?,checked_at=?,next_check_at=?,
                        notified_at=?,acknowledged_at=? WHERE album_id=? AND territory=?""",
                    (sid, VERSION, status, checked, deadline, notified, ack, *key))
                # Reclassification of a saved observation is not a new catalog discovery.
                if not same:
                    self._event(key, event, now)
                changed += 1
        return changed

    def defer(self, until_ms):
        """Record the shared provider cooldown without shortening an existing pause."""
        defer_catalog(self.db, until_ms)

    def failed(self, album_id, territory):
        key = album_id, territory.upper()
        with self.store.atomic():
            now = self.clock()
            changed = self.db.execute("""
                UPDATE watches SET status='error',next_check_at=?
                WHERE album_id=? AND territory=? AND active=1 AND status NOT IN ('paused','available')""",
                (now + min(3600000, self.interval) if self.enabled else None, *key))
            if changed.rowcount:
                self._event(key, 'error', now)
            return self.get(*key)

    def due(self, discovery=()):
        """Dry-run a unified queue of (album_id, territory) keys. Never perform a lookup."""
        now = self.clock()
        if self.db.execute('SELECT 1 FROM catalog_cooldown WHERE until_ms>?', (now,)).fetchone():
            return []
        keys = {(album, country.upper()) for album, country in discovery if now >= self.discovery_due}
        for entry in self.entries():
            if self.enabled and entry['next_check_at'] is not None and entry['next_check_at'] <= now:
                keys.add((entry['album_id'], entry['territory']))
        return [key for key in sorted(keys) if self._latest(key)[1] != 'paused']
