"""Resolve current offers and owner choices without rewriting saved matcher evidence."""
import hashlib
import json
import time
import random

from .offline_discovery import _title_score
from .offline_quality import catalog_tier
from .offline_watch import LATEST_SQL
from .policy import LOSSY
from .track_matching import words

WEEK = 7 * 86400 * 1000


def recheck_interval():
    return random.randint(30, 60) * 86400000


def schedule(db, key, due):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_jobs'").fetchone():
        db.execute('UPDATE sync_queue SET due=? WHERE album_id=? AND territory=?', (due, *key))
        db.execute('UPDATE sync_jobs SET failures=0,retry=0,reason=NULL,step=NULL WHERE album_id=? AND territory=?', key)
        db.execute('DELETE FROM sync_steps WHERE album_id=? AND territory=?', key)


def defer(db, key, sid, now):
    due = now + recheck_interval()
    schedule(db, key, due)
    db.execute('INSERT OR REPLACE INTO review_deferrals VALUES (?,?)', (sid, due))
    db.execute('DELETE FROM manual_followups WHERE review_id=?', (sid,))


def comparison(data):
    """Only offer a saved edition with a usable track list and some overlap."""
    for row in data['results']:
        if (row.get('rank') == 1 and row.get('tidal_id') and row.get('matched')
                and row.get('compatibility') in ('complete', 'incomplete', 'review')):
            album = data['candidates'][row['position'] - 1]
            if not album.get('sync_error'):
                return dict(row, album=album)
    return None


def initialize_choices(store):
    with store.atomic():
        initialize_manual(store._db)
        store._db.execute("""CREATE TABLE IF NOT EXISTS owner_choices(
            id INTEGER PRIMARY KEY, album_id INTEGER NOT NULL, territory TEXT NOT NULL,
            snapshot_id TEXT NOT NULL REFERENCES snapshots(id), tidal_id INTEGER,
            action TEXT NOT NULL CHECK(action IN ('accept','reject','keep','skip','undo')),
            scope TEXT NOT NULL, created_at INTEGER NOT NULL, undo_target TEXT)""")
        store._db.execute("""CREATE INDEX IF NOT EXISTS choices_by_album
                             ON owner_choices(album_id,territory)""")


def latest_id(store, sid):
    item = store._db.execute(f"""SELECT l.id FROM snapshots s JOIN ({LATEST_SQL}) l
                               ON s.album_id=l.album_id AND s.territory=l.territory
                               WHERE s.id=?""", (sid,)).fetchone()
    if not item:
        raise KeyError('Unknown album')
    return item[0]


def _digest(item):
    return hashlib.sha256(json.dumps(item, separators=(',', ':')).encode()).hexdigest()


def _recording(album):
    def identity(item):
        return (words(item.get('artist')), words(item.get('title')), words(item.get('version')),
                item.get('explicit'), item.get('isrc'))
    return (identity(album), album.get('musicbrainz_release_group_id'), album.get('musicbrainz_release_id'),
            [identity(t) for t in album.get('tracks') or []])


def _scopes(library, row):
    # A change in quality must reopen a dismissed offer, not erase a recording decision.
    recording = _digest((_recording(library), _recording(row['album']), row['alignment']))
    baseline = [(words(f.get('codec')), f.get('bits'), f.get('sample_rate_hz'), f.get('channels'))
                for f in library['files']]
    offer = _digest((recording, baseline, row['catalog_tier']))
    return dict(accept=recording, reject=recording, keep=offer, skip=offer)


def _gain(library, candidate, row):
    if row['quality'] == 'potential':
        return True
    if row['quality'] != 'unknown' or candidate.get('available') is False:
        return False
    # A mixed lossy/CD baseline needs explicit evidence for every replacement.
    # A generic Hi-Res label cannot establish parity with existing 24-bit files.
    files = {f['id']: f for f in library['files']}
    improved = False
    for i, j, _ in row['alignment']:
        if i is None:
            continue
        source = files[library['tracks'][i]['file_id']]
        track = candidate['tracks'][j]
        tier = catalog_tier(track)
        if track.get('available') is False or tier not in ('LOSSLESS', 'HI_RES_LOSSLESS'):
            return False
        if source['codec'].lower() in LOSSY:
            improved = True
        elif (source['bits'] > 16 or source['sample_rate_hz'] > 44100
              or (source.get('channels') or 2) > 2):
            return False
        elif tier == 'HI_RES_LOSSLESS':
            improved = True
    return improved


def _candidates(data):
    if data['decision']['status'] not in ('recommend', 'review', 'no_upgrade'):
        return
    library = data['library']
    for row in data['results']:
        if row.get('manual'):
            if row['decision'] == 'recommend':
                yield dict(row, album=data['candidates'][0])
            continue
        if (not row.get('rank') or not row['tidal_id']
                or row['identity'] not in ('matched', 'uncertain')
                or row['compatibility'] not in ('complete', 'review', 'incomplete')
                or row['catalog_tier'] not in ('LOSSLESS', 'HI_RES_LOSSLESS')):
            continue
        partial = row['compatibility'] == 'incomplete'
        if partial:
            # Only human confirmation can promote a partial edition. Mixed
            # baselines need complete coverage for the per-track gain check.
            if row['quality'] != 'potential' or row['decision'] != 'review' or not row['matched']:
                continue
            strong_overlap = not row['credit_review'] and row['matched'] >= max(4, len(library['tracks']) * 2 / 3)
            if row['identity'] != 'matched' and not strong_overlap:
                continue
        pairs = [(i, j) for i, j, _ in row['alignment'] if i is not None]
        aligned = [j for i, j in pairs if j is not None]
        if (sorted(i for i, j in pairs) != list(range(len(library['tracks'])))
                or len(aligned) != row['matched'] or len(set(aligned)) != len(aligned)
                or (not partial and len(aligned) != len(pairs))):
            continue
        album = data['candidates'][row['position'] - 1]
        if (album.get('sync_error') or album.get('stream_ready') is False
                or any(t.get('available') is False or t.get('stream_ready') is False for t in album['tracks'])
                or not _gain(library, album, row)):
            continue
        offer = dict(row, album=album, quality='potential')
        if row['reason'] == 'quality_unknown':
            # This mixed baseline has now passed the per-track quality gate.
            # Reapply the same title threshold as offline_discovery.compare.
            if _title_score(library, album) >= .7:
                offer.update(decision='recommend', reason='quality_potential')
            else:
                offer.update(reason='title_review')
        yield offer


def _legacy(db, sid):
    if not any(col[1] == 'disposition' for col in db.execute('PRAGMA table_info(v1_backlog)')):
        return False
    return bool(db.execute("""SELECT 1 FROM v1_backlog WHERE snapshot_id=?
                              AND disposition='retained' AND decision='keep_current'""", (sid,)).fetchone())


def choices(store, data, *, now=None):
    """One confirmed improvement and optionally a higher-tier review for this album."""
    now = int(time.time() * 1000) if now is None else now
    sid = data['decision']['snapshot_id']
    library = data['library']
    candidates = list(_candidates(data))
    scopes = {r['tidal_id']: _scopes(library, r) for r in candidates}
    saved = comparison(data)
    if saved:
        scopes.setdefault(saved['tidal_id'], _scopes(library, saved))
    events = store._db.execute("""SELECT id,action,tidal_id,scope,created_at,undo_target,snapshot_id
                                  FROM owner_choices WHERE album_id=? AND territory=? ORDER BY id DESC""",
                               (library['id'], data['territory'])).fetchall()
    undone = {target for _, _, _, _, _, target, _ in events if target}
    history = []
    active = set()
    for key, action, tid, scope, created, _, origin in events:
        applies = (action != 'undo' and str(key) not in undone
                   and scopes.get(tid, {}).get(action) == scope
                   and (action != 'skip' or created + WEEK > now))
        if applies:
            active.add((tid, action))
        history.append(dict(id=key, action=action, tidal_id=tid, active=applies, created_at=created,
                            snapshot_id=origin))
    kept = False
    if _legacy(store._db, sid):
        kept = 'legacy:' + sid not in undone
        history.append(dict(id='legacy', action='keep', tidal_id=None, active=kept,
                            created_at=None, snapshot_id=sid))
    deferred = store._db.execute('SELECT until_ms FROM review_deferrals WHERE snapshot_id=? AND until_ms>?',
                                 (sid, now)).fetchone()
    suppressed = bool(deferred)
    if store._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_suppressions'").fetchone():
        until = store._db.execute("""SELECT until_ms FROM catalog_suppressions
                                      WHERE album_id=? AND territory=? AND snapshot_id=?""",
                                  (library['id'], data['territory'], sid)).fetchone()
        if until and until[0] > now:
            suppressed = True
            history.append(dict(id='snooze', action='skip', tidal_id=None, active=True,
                                created_at=None, snapshot_id=sid, until_ms=until[0]))
    verified = {}
    for event, tid, scope in store._db.execute("""
            SELECT id,tidal_id,scope FROM separate_verifications
            WHERE album_id=? AND territory=? AND expired_at IS NULL""",
            (library['id'], data['territory'])):
        if scopes.get(tid, {}).get('keep') == scope:
            verified[tid] = event
    upgrades, reviews = [], []
    for row in candidates:
        tid = row['tidal_id']
        if tid in verified or kept or suppressed or any((tid, a) in active for a in ('keep', 'skip', 'reject')):
            continue
        row['accepted'] = (tid, 'accept') in active
        if row['decision'] == 'recommend' or row['accepted']:
            upgrades.append(row)
        else:
            reviews.append(row)

    def priority(row):
        return (row['catalog_tier'] != 'HI_RES_LOSSLESS', not row['accepted'], row['rank'])

    upgrade = min(upgrades, key=priority, default=None)
    review = min(reviews, key=priority, default=None)
    if upgrade and review and priority(upgrade)[0] <= priority(review)[0]:
        review = None
    revision = _digest((sid, data['decision']['version'], events[0][0] if events else None,
                        sorted(active), kept, suppressed, sorted(verified.items())))
    return dict(upgrade=upgrade, review=review, verified=verified, deferred=deferred and deferred[0],
                rejected=bool(saved and (saved['tidal_id'], 'reject') in active), history=history, revision=revision, kept=kept,
                alternatives=sorted(upgrades + reviews, key=priority))


def choose(store, sid, action, target, revision, *, now=None):
    """Serialize revalidation and append. A stale page cannot override a newer choice."""
    now = int(time.time() * 1000) if now is None else now
    db = store._db
    with db:
        db.execute('BEGIN IMMEDIATE')
        if latest_id(store, sid) != sid:
            raise ValueError('Album changed')
        data = store.inspect(sid)
        state = choices(store, data, now=now)
        if state['revision'] != revision:
            raise ValueError('Decisions changed')
        undo = None
        if action == 'undo':
            item = next((h for h in state['history'] if h['active'] and str(h['id']) == str(target)), None)
            if not item:
                raise ValueError('Inactive decision')
            tid, scope = item['tidal_id'], ''
            undo = 'legacy:' + sid if target == 'legacy' else str(target)
            if target == 'snooze':
                # Keep the imported evidence intact. Only release the live scheduling hold.
                db.execute("""DELETE FROM catalog_suppressions WHERE album_id=? AND territory=?
                              AND snapshot_id=? AND until_ms=?""",
                           (data['library']['id'], data['territory'], sid, item['until_ms']))
        else:
            row = state['upgrade'] if action == 'keep' else state['review']
            if action == 'reject' and (not row or str(row['tidal_id']) != str(target)):
                row = comparison(data)
                if state['rejected']:
                    raise ValueError('Already rejected')
            if (action not in ('keep', 'accept', 'reject', 'skip') or not row
                    or str(row['tidal_id']) != str(target)):
                raise ValueError('Offer changed')
            tid = row['tidal_id']
            scope = _scopes(data['library'], row)[action]
            key = data['library']['id'], data['territory']
            if action in ('skip', 'keep') and db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_jobs'").fetchone():
                defer(db, key, sid, now)
                return
            schedule(db, key, now + recheck_interval())
            db.execute('DELETE FROM manual_followups WHERE review_id=?', (sid,))
        db.execute("""INSERT INTO owner_choices(album_id,territory,snapshot_id,tidal_id,
                                               action,scope,created_at,undo_target)
                      VALUES (?,?,?,?,?,?,?,?)""",
                   (data['library']['id'], data['territory'], sid, tid, action, scope, now, undo))


def initialize_manual(db):
    db.execute("""CREATE TABLE IF NOT EXISTS separate_verifications(
        id INTEGER PRIMARY KEY, album_id INTEGER NOT NULL, territory TEXT NOT NULL,
        snapshot_id TEXT NOT NULL REFERENCES snapshots(id), tidal_id INTEGER NOT NULL,
        scope TEXT NOT NULL, alternate_id INTEGER NOT NULL, fingerprint TEXT NOT NULL,
        evidence TEXT NOT NULL, verified_at INTEGER NOT NULL, expired_at INTEGER)""")
    db.execute("""CREATE INDEX IF NOT EXISTS separate_by_album
                  ON separate_verifications(album_id,territory)""")
    db.execute("""CREATE TABLE IF NOT EXISTS review_deferrals(
        snapshot_id TEXT PRIMARY KEY, until_ms INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS matching_pass(
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, album_id INTEGER, territory TEXT,
        dismissed TEXT, UNIQUE(album_id,territory))""")
    db.execute("""CREATE TABLE IF NOT EXISTS manual_followups(
        album_id INTEGER, territory TEXT, original TEXT NOT NULL, review_id TEXT,
        PRIMARY KEY(album_id,territory))""")
    db.execute("""CREATE TABLE IF NOT EXISTS manual_previews(
        album_id INTEGER, territory TEXT, tidal_id INTEGER NOT NULL, token TEXT NOT NULL,
        state TEXT NOT NULL, payload TEXT, PRIMARY KEY(album_id,territory))""")


def manual_exception(album, result):
    """A submitted ID resolves album naming ambiguity, not recording or quality gaps."""
    if result['missing']:
        return f"{result['missing']} library tracks unpaired. Confirming may leave gaps."
    if result['identity'] == 'conflict':
        return 'The MusicBrainz release groups disagree.'
    if result['credit_review']:
        return 'The artist credits differ. Check that this is the intended recording.'
    if result['compatibility'] != 'complete':
        return 'Check the recording versions and track alignment.'
    if any(x.get('available') is False or x.get('stream_ready') is False
           for x in [album, *album['tracks']]):
        return 'Tidarr reports that some or all of this edition is unavailable.'
    if result['quality'] == 'unknown':
        return 'The available quality information cannot establish whether this is an upgrade.'
    return None


def manual_preview(db, key):
    row = db.execute('SELECT tidal_id,token,state,payload FROM manual_previews WHERE album_id=? AND territory=?',
                     key).fetchone()
    if row:
        tid, token, state, body = row
        return dict(tid=tid, token=token, state=state, album=json.loads(body) if body else None)


def tidal_album_id(value, tidarr_url=None):
    import re
    from urllib.parse import urlsplit

    value = value.strip()
    number = r'[1-9][0-9]{0,14}'
    if re.fullmatch(number, value):
        return int(value)
    link = urlsplit(value if '://' in value else 'https://' + value)
    if link.scheme in ('http', 'https'):
        if link.netloc.lower() in ('tidal.com', 'www.tidal.com', 'listen.tidal.com'):
            match = re.fullmatch(r'/(?:browse/)?album/(?:[\w.%-]+/)?(' + number + r')/?', link.path, re.I)
            if match:
                return int(match[1])
        if tidarr_url:
            base = urlsplit(tidarr_url)
            if (link.scheme, link.netloc.lower()) == (base.scheme, base.netloc.lower()):
                prefix = re.escape(base.path.rstrip('/'))
                match = re.fullmatch(prefix + r'/album/(' + number + r')/?', link.path)
                if match:
                    return int(match[1])
    raise ValueError('Use a Tidal or Tidarr album URL or numeric album ID.')


def manual_choice(store, sid, action, token, value, now, interval, tidarr_url=None):
    import secrets
    db = store._db
    with store.atomic():
        data = store.inspect(sid)
        lib = data['library']
        key = lib['id'], data['territory']
        preview = manual_preview(db, key)
        if (latest_id(store, sid) != sid or lib.get('available') is False
                or token != (preview['token'] if preview else '')):
            raise KeyError('Stale manual selection')
        if action == 'lookup':
            db.execute("INSERT OR REPLACE INTO manual_previews VALUES (?,?,?,?,'queued',NULL)",
                       (*key, tidal_album_id(value, tidarr_url), secrets.token_hex(16)))
            return sid
        db.execute('DELETE FROM manual_previews WHERE album_id=? AND territory=?', key)
        if action == 'cancel':
            return sid
        db.execute('DELETE FROM manual_followups WHERE album_id=? AND territory=?', key)
        if action == 'wrong' and preview and preview['state'] == 'ready':
            from .offline_discovery import compare
            from .offline_store import _explain
            album = preview['album']
            row = _explain(lib, [album], {'results': [compare(lib, album)]})[0]
            scope = _scopes(lib, dict(row, album=album))['reject']
            db.execute('''INSERT INTO owner_choices(album_id,territory,snapshot_id,tidal_id,action,scope,created_at)
                          VALUES (?,?,?,?,'reject',?,?)''', (*key, sid, album['id'], scope, now))
            defer(db, key, sid, now)
            return sid
        if action in ('dismiss', 'defer'):
            defer(db, key, sid, now)
            return sid
        if action == 'confirmed' and preview and preview['state'] == 'ready':
            albums = [preview['album']]
        elif action == 'use' and not preview:
            row = comparison(data)
            if not row or str(row['tidal_id']) != value or choices(store, data, now=now)['rejected']:
                raise KeyError('Edition changed')
            albums = [row['album']]
            action = 'confirmed'
        elif action == 'absent' or (action == 'automatic' and data.get('manual')):
            albums = []
        else:
            raise KeyError('No matching preview')
        db.execute('DELETE FROM review_deferrals WHERE snapshot_id=?', (sid,))
        automatic = action == 'automatic'
        result = store.ingest(lib, albums, territory=key[1], observed_at=max(now, (data['observed_at'] or 0)+1),
                              manual=None if automatic else action)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_queue'").fetchone():
            schedule(db, key, now if automatic else now + interval)
            db.execute('UPDATE sync_jobs SET snapshot=? WHERE album_id=? AND territory=?',
                       (result['snapshot_id'], *key))
        return result['snapshot_id']


def matching_signature(store, sid):
    """Ignore timestamps and rank changes when the music and candidates are unchanged."""
    data = store.inspect(sid)
    return _digest((_recording(data['library']), sorted((c['id'], _digest(_recording(c))) for c in data['candidates'])))


def matching_queue(store, cutoff=None):
    from .offline_store import VERSION
    db = store._db
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_jobs'").fetchone():
        return [], 0
    if cutoff is None:
        cutoff = db.execute('SELECT coalesce(max(sequence),0) FROM matching_pass').fetchone()[0]
    # Replaying an imported snapshot does not give it a V2 job or a fresh search.
    query = f"""SELECT s.id,m.dismissed FROM ({LATEST_SQL}) s
        JOIN sync_jobs j ON j.album_id=s.album_id AND j.territory=s.territory AND j.snapshot=s.id
        JOIN sync_queue q ON q.album_id=s.album_id AND q.territory=s.territory
        JOIN decisions d ON d.snapshot_id=s.id AND d.version=?
        LEFT JOIN matching_pass m ON m.album_id=s.album_id AND m.territory=s.territory
        WHERE json_extract(d.outcome,'$.status')='not_found'
          AND json_extract(d.outcome,'$.search_complete')=1
          AND json_extract(d.outcome,'$.evidence_complete')=1
          AND json_extract(s.search,'$.manual') IS NULL
          AND json_extract(s.search,'$.search_pages')>0
          AND coalesce(m.sequence,0)<=?
          AND NOT EXISTS (SELECT 1 FROM review_deferrals h WHERE h.snapshot_id=s.id AND h.until_ms>?)
          AND NOT EXISTS (SELECT 1 FROM manual_previews p WHERE p.album_id=s.album_id
                          AND p.territory=s.territory)
          AND NOT EXISTS (SELECT 1 FROM sync_gaps g WHERE g.album_id=s.album_id AND g.territory=s.territory)
        ORDER BY coalesce(m.sequence,0),s.cursor"""
    return [sid for sid, prior in db.execute(query, (VERSION, cutoff, int(time.time()*1000)))
            if not prior or prior != matching_signature(store, sid)], cutoff
