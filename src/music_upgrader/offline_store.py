"""Private, offline v2 evidence. No v1 database, worker, scheduler or provider clients."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

from . import offline_discovery as engine
from .offline_quality import observation

# Include decision and serialization dependencies. No mtime or working-tree path.
_DEPENDENCIES = ('offline_discovery.py', 'track_matching.py', 'policy.py', 'offline_store.py',
                 'offline_quality.py', 'metadata.py', 'offline_archive.py')
VERSION = 'discovery-1-' + hashlib.sha256(b'\0'.join(
    Path(__file__).with_name(name).read_bytes() for name in _DEPENDENCIES)).hexdigest()[:16]
_APP = int.from_bytes(b'MUV2', 'big')
_SCHEMA = f"""
BEGIN;
PRAGMA application_id={_APP};
PRAGMA user_version=1;
CREATE TABLE albums (digest TEXT PRIMARY KEY, metadata TEXT NOT NULL);
CREATE TABLE snapshots (
    cursor INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, album_id INTEGER NOT NULL, territory TEXT NOT NULL,
    library TEXT NOT NULL REFERENCES albums(digest), search TEXT NOT NULL);
CREATE INDEX by_album ON snapshots(album_id,territory);
CREATE TABLE candidates (
    snapshot_id TEXT NOT NULL REFERENCES snapshots(id), position INTEGER NOT NULL,
    evidence TEXT NOT NULL REFERENCES albums(digest), PRIMARY KEY(snapshot_id,position));
CREATE TABLE decisions (
    snapshot_id TEXT NOT NULL REFERENCES snapshots(id), version TEXT NOT NULL,
    outcome TEXT NOT NULL, results TEXT NOT NULL, PRIMARY KEY(snapshot_id,version));
COMMIT;
"""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _fields(record, names):
    if not isinstance(record, dict):
        raise ValueError('Expected music metadata object')
    values = {key: record[key] for key in names.split() if key in record}
    if any(isinstance(v, (dict, list)) for v in values.values()):
        raise ValueError('Expected scalar music metadata')
    for value in values.values():
        if isinstance(value, str) and re.search(
                r'(?:^\s*(?:/|~[/\\]|\.\.?[/\\]|[A-Za-z]:[/\\])|\\\\|://|\x00|'
                r'\b(?:api[_-]?key|token|password|secret)\s*=|\bBearer\s+)', value, re.I):
            raise ValueError('Unexpected non-music value in evidence')
    return values


def _quality_fields(record):
    _fields(record, 'catalog_quality stream_ready available')
    return observation(record)


def _album(record):
    """Keep structured musical evidence, never file paths or legacy decisions."""
    album = _fields(record, 'id artist_id artist title version explicit available release_date '
                    'disc_count track_count file_count country catalog_quality complete observed_at '
                    'musicbrainz_release_group_id musicbrainz_release_id sync_error '
                    'evidence_source search_rank')
    album.update(_quality_fields(record))
    if 'search_quality' in record:
        album['search_quality'] = _quality_fields(record['search_quality'])
    if album.get('evidence_source') not in (None, 'summary', 'calibration', 'direct'):
        raise ValueError('Invalid evidence source')
    rank = album.get('search_rank')
    if rank is not None and (type(rank) is not int or rank < 1):
        raise ValueError('Invalid search rank')
    if record.get('tracked_release'):
        album['tracked_release'] = _fields(record['tracked_release'], 'title foreignReleaseId trackCount')
    for key, names in [('files', 'id codec bits channels sample_rate_hz'),
                       ('tracks', 'id title artist disc number duration_ms version isrc '
                                  'explicit has_file file_id available')]:
        if record.get(key) is not None:
            album[key] = [_fields(item, names) for item in record[key]]
            if key == 'tracks':
                for saved, original in zip(album[key], record[key]):
                    saved.update(_quality_fields(original))
    return album


def _reason(result):
    if result['identity'] != 'matched':
        return 'identity_' + result['identity']
    if result['compatibility'] != 'complete':
        return 'tracks_' + result['compatibility']
    if result['credit_review']:
        return 'artist_credit'
    if result['decision'] == 'review' and result['quality'] == 'potential':
        return 'title_review'
    return 'quality_' + result['quality']


def _explain(library, candidates, decision):
    # Preserve retrieval order independently of the decision's ranking.
    ranked = {r['tidal_id']: (rank, r) for rank, r in enumerate(decision['results'], 1)}
    output = []
    for position, album in enumerate(candidates, 1):
        tid = album.get('id')
        row = dict(position=position, tidal_id=tid, rank=None)
        if tid in ranked:
            rank, result = ranked[tid]
            row.update({k: v for k, v in result.items() if k != 'rows'})
            row.update(rank=rank, reason=_reason(result))
            # References into immutable track arrays, not duplicate album payloads.
            indices = [{id(t): i for i, t in enumerate(a.get('tracks', []))}
                       for a in (library, album)]
            row['alignment'] = [[indices[0].get(id(pair['library'])),
                                 indices[1].get(id(pair['tidal'])), pair['variant']]
                                for pair in result['rows']]
        elif all(album.get(k) for k in ('id', 'artist', 'title')):
            row.update(reason='below_screen', score=engine.candidate_score(library, album))
        else:
            row.update(reason='missing_metadata')
        output.append(row)
    return output


class EvidenceStore:
    """One local SQLite file. Unrecognized files are refused before SQLite opens them."""

    def __init__(self, path):
        path = Path(path)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if path.is_symlink() or not path.is_file():
                raise ValueError('Expected a private v2 database')
            with path.open('rb') as f:
                header = f.read(72)
            if not header.startswith(b'SQLite format 3\0') or header[68:72] != b'MUV2':
                raise ValueError('Refusing a non-v2 database')
            new = False
        else:
            os.close(fd)
            new = True
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            if new:
                db.executescript(_SCHEMA)
            if (db.execute('PRAGMA application_id').fetchone()[0] != _APP or
                    db.execute('PRAGMA user_version').fetchone()[0] != 1):
                raise ValueError('Unsupported v2 database')
        except BaseException:
            db.close()
            raise
        self._db = db

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._db.close()

    @contextmanager
    def atomic(self):
        """Nest single-album operations inside an optional all-or-nothing import."""
        self._db.execute('SAVEPOINT ingest')
        try:
            yield
        except BaseException:
            self._db.execute('ROLLBACK TO ingest')
            raise
        finally:
            self._db.execute('RELEASE ingest')

    def counts(self):
        return {name: self._db.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0]
                for name in ('snapshots', 'candidates', 'decisions')}

    def snapshot_ids(self):
        for row in self._db.execute('SELECT id FROM snapshots ORDER BY rowid'):
            yield row[0]

    def index(self, *, after=0, limit=50, album_id=None):
        if type(after) is not int or after < 0 or type(limit) is not int or limit < 1:
            raise ValueError('Invalid cursor or page size')
        if album_id is not None and (type(album_id) is not int or album_id < 1):
            raise ValueError('Invalid album ID')
        params = [after]
        query = 'SELECT cursor,id,album_id,territory FROM snapshots WHERE cursor>?'
        if album_id is not None:
            query += ' AND album_id=?'
            params.append(album_id)
        params.append(min(limit, 100))
        return [dict(cursor=cursor, snapshot_id=sid, album_id=aid, territory=country)
                for cursor, sid, aid, country in self._db.execute(query + ' ORDER BY cursor LIMIT ?', params)]

    def _save_album(self, album):
        body = _json(album)
        digest = _digest(body)
        self._db.execute('INSERT OR IGNORE INTO albums VALUES (?,?)', (digest, body))
        return digest

    def ingest(self, library, candidates, *, territory, observed_at=None, search_complete=None,
               search_total=None, search_pages=None, source_complete=None, version=VERSION, manual=None):
        library = _album(library)
        aid = library.get('id')
        if type(aid) is not int or aid <= 0 or not re.fullmatch('[A-Za-z]{2}', territory):
            raise ValueError('Expected library album ID and two-letter territory')
        territory = territory.upper()
        for value in (observed_at, search_total, search_pages):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError('Invalid search metadata')
        if any(v is not None and type(v) is not bool for v in (search_complete, source_complete)):
            raise ValueError('Invalid search completion flag')
        search = dict(territory=territory, observed_at=observed_at, search_total=search_total,
                      search_pages=search_pages, search_complete=search_complete,
                      source_complete=source_complete)
        if manual:
            if manual not in ('confirmed', 'absent') or len(candidates) != int(manual == 'confirmed'):
                raise ValueError('Invalid manual decision')
            search['manual'] = manual
        with self.atomic():
            lib = self._save_album(library)
            hashes = []
            search['retrieval_skipped'] = engine.eligibility(library) != 'eligible'
            if not search['retrieval_skipped'] or manual:
                for candidate in candidates:
                    album = _album(candidate)
                    if album.get('country') and album['country'] != territory:
                        raise ValueError('Catalog evidence belongs to a different territory')
                    hashes.append(self._save_album(album))
            sid = _digest(_json([lib, search, hashes]))
            inserted = self._db.execute('INSERT OR IGNORE INTO snapshots VALUES (NULL,?,?,?,?,?)',
                                        (sid, aid, territory, lib, _json(search)))
            if inserted.rowcount:
                self._db.executemany('INSERT INTO candidates VALUES (?,?,?)',
                                     ((sid, i, h) for i, h in enumerate(hashes, 1)))
            return self.replay(sid, version=version)

    def _read(self, sid):
        row = self._db.execute('SELECT a.metadata,s.search FROM snapshots s JOIN albums a '
                               'ON a.digest=s.library WHERE s.id=?', (sid,)).fetchone()
        if row is None:
            raise KeyError('Unknown snapshot')
        candidates = self._db.execute('SELECT a.metadata FROM candidates c JOIN albums a '
                                      'ON a.digest=c.evidence WHERE c.snapshot_id=? ORDER BY position', (sid,))
        return json.loads(row[0]), [json.loads(r[0]) for r in candidates], json.loads(row[1])

    def replay(self, snapshot_id, *, version=VERSION):
        if not isinstance(version, str) or not version.strip():
            raise ValueError('Expected a decision version')
        cached = self._db.execute('SELECT outcome FROM decisions WHERE snapshot_id=? AND version=?',
                                  (snapshot_id, version)).fetchone()
        if cached:
            return dict(json.loads(cached[0]), cached=True)
        library, candidates, search = self._read(snapshot_id)
        complete = search['search_complete']
        ids = [c.get('id') for c in candidates]
        if len(set(ids)) != len(ids):
            raise ValueError('Merge duplicate candidate IDs before ingestion')
        if search['retrieval_skipped']:
            # A gate change cannot turn an unattempted search into a negative.
            complete = None
        elif search['search_total'] not in (None, len(ids)) or search['source_complete'] is False:
            complete = False
        decision = engine.discover(library, candidates, search_complete=complete)
        if search.get('manual') == 'confirmed':
            result = engine.compare(library, candidates[0])
            available = all(x.get('stream_ready') is not False for x in
                            [candidates[0], *candidates[0]['tracks']])
            status = 'recommend' if available and result['quality'] == 'potential' else 'no_upgrade'
            result.update(identity='matched', decision=status, manual=True)
            decision = dict(status=status, selected_id=result['tidal_id'], results=[result], evidence_complete=True)
        elif search.get('manual') == 'absent':
            decision = dict(status='not_found', selected_id=None, results=[], evidence_complete=True)
        results = _explain(library, candidates, decision)
        status = decision['status']
        reason = status
        if status == 'incomplete':
            reason = 'search_incomplete' if complete is not True else 'candidate_incomplete'
        elif status in ('review', 'recommend', 'no_upgrade'):
            reason = _reason(decision['results'][0])
            if status == 'no_upgrade' and any(r['hires_unverified'] and r['identity'] == 'matched'
                                              for r in decision['results']):
                reason = 'hires_unverified'
        if search.get('manual'):
            reason = 'manual_' + search['manual']
        outcome = dict(snapshot_id=snapshot_id, album_id=library['id'], territory=search['territory'],
                       version=version, status=status, reason=reason, selected_id=decision['selected_id'],
                       search_complete=complete, evidence_complete=decision['evidence_complete'],
                       candidate_count=len(ids))
        self._db.execute('INSERT INTO decisions VALUES (?,?,?,?)',
                         (snapshot_id, version, _json(outcome), _json(results)))
        return dict(outcome, cached=False)

    def inspect(self, snapshot_id, *, version=VERSION):
        library, candidates, search = self._read(snapshot_id)
        row = self._db.execute('SELECT outcome,results FROM decisions WHERE snapshot_id=? AND version=?',
                               (snapshot_id, version)).fetchone()
        if not row:
            raise KeyError('Unknown decision version')
        return dict(search, library=library, candidates=candidates,
                    decision=json.loads(row[0]), results=json.loads(row[1]))
