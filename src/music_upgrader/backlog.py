"""Owner-resolved review inbox; discovery records and scheduled lookups stay intact."""
import hashlib
import json
import secrets
import uuid

from .planning import PlanningError, encode
from .policy import LOSSLESS
from .workflow import now


POLICY_VERSION = 1
PREVIEW_LIFETIME = 30 * 60 * 1000
LABELS = {
    'keep_current': 'Keep current files — no proven upgrade',
    'no_match': 'No matching Tidal edition found',
    'no_lossless': 'No Tidal lossless version found',
    'snooze': 'Remind me later',
}
BUCKETS = ('no_proven_upgrade', 'no_match', 'waiting', 'needs_choice', 'ready', 'resolved', 'other')


def _label(value):
    return ' '.join(str(value or '').casefold().split())


def _unique(values):
    return [json.loads(value) for value in sorted({encode(item) for item in values})]


def _track_identity(track, library=False):
    return {key: (_label(track.get(key)) if key in ('title', 'version', 'isrc') else track.get(key))
            for key in ('id', 'disc', 'number', 'title', 'version', 'isrc') + (('file_id', 'has_file') if library else ())}


class BacklogService:
    def __init__(self, service, country='US'):
        self.service, self.country = service, country

    def fingerprint(self, item):
        """Ignore check times/ranking/noise while retaining upgrade-relevant evidence."""
        library = item.get('library_evidence') or item.get('library') or {}
        files = (item.get('library') or {}).get('files', library.get('files', []))
        identity_files = library.get('files', files)
        diagnostics = item.get('matching_diagnostics') or {}
        qualities = diagnostics.get('quality_evidence') or []
        plausible_ids = {entry.get('id') for entry in qualities}
        candidates = []
        for candidate in diagnostics.get('candidates', []):
            reasons = candidate.get('reasons') or []
            if candidate.get('id') not in plausible_ids and any(reason in ('Album title differs', 'Artist credit differs') for reason in reasons):
                continue
            candidates.append({'id': candidate.get('id'), 'artist': _label(candidate.get('artist')),
                               'title': _label(candidate.get('title')), 'reasons': sorted({_label(r) for r in reasons})})
        catalog = item.get('catalog_evidence') or item.get('tidal') or {}
        evidence = {
            'policy': POLICY_VERSION, 'country': self.country,
            'library': {'artist': _label(library.get('artist', item.get('artist'))),
                        'title': _label(library.get('title', item.get('title'))),
                        'files': _unique({key: (_label(f.get(key)) if key == 'codec' else f.get(key))
                                          for key in ('codec', 'bits', 'sample_rate_hz', 'channels')} for f in files),
                        'file_count': library.get('file_count', len(identity_files)),
                        'file_evidence': _unique({key: (_label(f.get(key)) if key == 'codec' else f.get(key))
                                                  for key in ('id', 'codec', 'bits', 'sample_rate_hz', 'channels')}
                                                 for f in identity_files),
                        'tracks': _unique(_track_identity(t, library=True) for t in library.get('tracks', []))},
            'editions': _unique({'id': q.get('id'), 'artist': _label(q.get('artist')),
                                 'title': _label(q.get('title')), 'version': _label(q.get('version')),
                                 'quality': str(q.get('catalog_quality') or '').upper()} for q in qualities),
            'candidates': _unique(candidates),
            'catalog': {'id': catalog.get('id'), 'artist': _label(catalog.get('artist')),
                        'title': _label(catalog.get('title')), 'version': _label(catalog.get('version')),
                        'quality': str(catalog.get('catalog_quality') or '').upper(),
                        'modes': sorted(catalog.get('audio_modes') or []),
                        'tracks': _unique(_track_identity(t) | {
                            'quality': str(t.get('catalog_quality') or '').upper(),
                            'modes': sorted({str(mode).upper() for mode in t.get('audio_modes') or []})
                        } for t in catalog.get('tracks', []))},
        }
        return hashlib.sha256(encode(evidence).encode()).hexdigest()

    @staticmethod
    def classify(item):
        """Return (bucket, plain explanation, safe bulk recommendation)."""
        state = item.get('state')
        reason = item.get('reason') or ''
        if state in ('planned', 'unavailable') or reason in ('Already present in an active plan.', 'Rejected edition suppressed; unchanged evidence.'):
            return 'other', reason or 'Already handled elsewhere', None
        diagnostics = item.get('matching_diagnostics') or {}
        if (state == 'pending' or item.get('error_active') or item.get('check_status') in ('checking', 'queued', 'rate_limited', 'failed')
                or diagnostics.get('search_complete') is False or reason.startswith('Metadata unavailable')):
            return 'waiting', 'Waiting for a catalog check or retry', None
        if state == 'candidate':
            return 'ready', 'Potential upgrade ready to plan', None
        identity = diagnostics.get('identity')
        if identity == 'not_found' and state == 'needs_review' and diagnostics.get('search_complete'):
            return 'no_match', LABELS['no_match'], 'no_match'
        if identity == 'matched' and any(c.get('missing') for c in diagnostics.get('candidates', []) if c.get('identity') == 'matched'):
            return 'needs_choice', 'Album identified — incomplete track coverage', None
        if identity == 'matched' and diagnostics.get('upgrade_potential') == 'none':
            return 'no_proven_upgrade', 'Album identified — no lossless upgrade available', 'no_lossless'
        if identity == 'matched' and any(c.get('missing') or c.get('reasons') for c in diagnostics.get('candidates', []) if c.get('identity') == 'matched'):
            return 'needs_choice', 'Album identified — review track coverage and edition', None
        if state != 'needs_review':
            return 'other', reason or 'No review needed', None
        qualities = diagnostics.get('quality_evidence') or []
        complete = diagnostics.get('search_complete') is True
        if complete and qualities and all(q.get('catalog_quality') in ('HIGH', 'LOW') for q in qualities):
            return 'no_proven_upgrade', LABELS['no_lossless'], 'no_lossless'
        library = item.get('library') or item.get('library_evidence') or {}
        files = library.get('files', [])
        known_lossless = bool(files) and all(str(f.get('codec') or '').casefold() in LOSSLESS
            and type(f.get('bits')) is int and f['bits'] > 0
            and type(f.get('sample_rate_hz')) is int and f['sample_rate_hz'] > 0 for f in files)
        catalog = item.get('catalog_evidence') or item.get('tidal') or {}
        standard_track = any(type(f.get('bits')) is int and 0 < f['bits'] <= 16 and
                             type(f.get('sample_rate_hz')) is int and 0 < f['sample_rate_hz'] <= 48000
                             for f in files)
        if known_lossless and standard_track and any(str(t.get('catalog_quality') or '').upper() == 'HI_RES_LOSSLESS'
                                                     for t in catalog.get('tracks', [])):
            return 'needs_choice', 'A track may have a higher-quality version; review the saved evidence', None
        if complete and qualities and any(q.get('catalog_quality') not in ('HIGH','LOW','LOSSLESS','HI_RES_LOSSLESS') for q in qualities):
            return 'waiting', 'Catalog quality needs another check', None
        if (complete and qualities and known_lossless and
                diagnostics.get('upgrade_potential') == 'unknown' and
                all(q.get('catalog_quality') == 'LOSSLESS' for q in qualities)):
            return 'no_proven_upgrade', LABELS['keep_current'], 'keep_current'
        if complete and not qualities and 'No matching artist and album labels found' in reason:
            return 'no_match', LABELS['no_match'], 'no_match'
        return 'needs_choice', 'Choose an edition or keep current files', None

    @staticmethod
    def _waiting(item):
        diagnostics = item.get('matching_diagnostics') or {}
        return (item.get('state') == 'pending' or item.get('error_active') or
                item.get('check_status') in ('checking', 'queued', 'rate_limited', 'failed') or
                diagnostics.get('search_complete') is False or str(item.get('reason', '')).startswith('Metadata unavailable'))

    def _rows(self, db, scan_id):
        if not db.execute('SELECT 1 FROM discovery_scans WHERE id=?', (scan_id,)).fetchone():
            raise PlanningError('Candidate scan not found', 404)
        failures = {row['album_id']: dict(row) for row in db.execute('SELECT * FROM discovery_failures WHERE scan_id=?', (scan_id,))}
        result = []
        from .discovery_failures import DiscoveryFailures
        for row in db.execute('SELECT * FROM discovery_items WHERE scan_id=? ORDER BY album_id', (scan_id,)):
            details = DiscoveryFailures.project(json.loads(row['result_json']), failures.get(row['album_id']))
            details['matching_state'] = details.pop('state', None)
            result.append(dict(details, scan_id=scan_id, album_id=row['album_id'], state=row['state']))
        return result

    def _project(self, db, items):
        latest = {}
        for row in db.execute('SELECT r.* FROM backlog_resolutions r JOIN backlog_batches b ON b.id=r.batch_id WHERE r.country=? AND r.undone_at IS NULL AND b.undone_at IS NULL ORDER BY r.id DESC', (self.country,)):
            latest.setdefault(row['album_id'], dict(row))
        for item in items:
            bucket, label, recommendation = self.classify(item)
            fingerprint = self.fingerprint(item)
            resolution = latest.get(item['album_id'])
            item['resolution_id'] = resolution['id'] if resolution else None
            item['resolution'] = None
            if resolution and (resolution['expires_at'] is None or resolution['expires_at'] > now()):
                saved = json.loads(resolution['details_json'])
                pending_same_policy = self._waiting(item) and saved.get('policy') == POLICY_VERSION
                if bucket != 'other' and (resolution['fingerprint'] == fingerprint or pending_same_policy):
                    item['resolution'] = {key: resolution[key] for key in ('id', 'batch_id', 'decision', 'created_at', 'expires_at')}
                    item['resolution']['label'] = LABELS[resolution['decision']]
                    bucket, label, recommendation = 'resolved', LABELS[resolution['decision']], None
            item.update(triage_bucket=bucket, triage_label=label,
                        triage_recommendation=recommendation, fingerprint=fingerprint)
        return items

    def project(self, scan):
        if not scan:
            return scan
        with self.service.connect() as db:
            self._project(db, scan['items'])
            batches = [dict(row) for row in db.execute(
                "SELECT b.id AS batch_id,b.created_at,count(r.id) AS resolved_count FROM backlog_batches b JOIN backlog_resolutions r ON r.batch_id=b.id WHERE b.scan_id=? AND b.country=? AND b.undone_at IS NULL AND r.undone_at IS NULL GROUP BY b.id ORDER BY b.created_at DESC,b.rowid DESC LIMIT 20", (scan['id'], self.country))]
        scan['triage_counts'] = {bucket: sum(item['triage_bucket'] == bucket for item in scan['items']) for bucket in BUCKETS}
        scan['backlog_batches'] = batches
        return scan

    def preview(self, scan_id, album_ids=None, bucket=None):
        if album_ids is not None and (not isinstance(album_ids, list) or not album_ids or
                any(type(aid) is not int or aid <= 0 for aid in album_ids) or len(set(album_ids)) != len(album_ids)):
            raise PlanningError('Select unique album IDs for this review')
        if bucket is not None and bucket not in BUCKETS:
            raise PlanningError('Unknown review group')
        with self.service.connect() as db:
            items = self._project(db, self._rows(db, scan_id))
            available = {item['album_id']: item for item in items if item['triage_bucket'] not in ('other', 'resolved')}
            if album_ids is not None and not set(album_ids).issubset(available):
                raise PlanningError('Select available unresolved albums from this scan', 409)
            selected = [item for item in available.values() if (album_ids is None or item['album_id'] in album_ids)
                        and (bucket is None or item['triage_bucket'] == bucket)]
            preview_items = [{key: item.get(key) for key in ('album_id', 'artist', 'title', 'triage_bucket', 'triage_label', 'fingerprint', 'resolution_id')}
                             | {'bucket': item['triage_bucket'], 'recommendation': item['triage_recommendation'], 'reason': item.get('reason', '')}
                             for item in selected]
            token, stamp = secrets.token_urlsafe(32), now()
            db.execute('INSERT INTO backlog_previews(token,scan_id,country,items_json,created_at,expires_at) VALUES(?,?,?,?,?,?)',
                       (token, scan_id, self.country, encode(preview_items), stamp, stamp + PREVIEW_LIFETIME))
        counts = {name: sum(item['triage_bucket'] == name for item in preview_items) for name in BUCKETS}
        return {'token': token, 'scan_id': scan_id, 'items': preview_items, 'groups': counts, 'counts': counts,
                'expires_at': stamp + PREVIEW_LIFETIME}

    def resolve(self, scan_id, token, album_ids, decision='recommended'):
        if not isinstance(token, str) or not token or not isinstance(album_ids, list) or not album_ids or any(type(aid) is not int or aid <= 0 for aid in album_ids) or len(set(album_ids)) != len(album_ids):
            raise PlanningError('Select unique albums from a current preview')
        if decision not in ('recommended', *LABELS):
            raise PlanningError('Unknown review decision')
        with self.service.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            preview = db.execute('SELECT * FROM backlog_previews WHERE token=? AND scan_id=? AND country=?', (token, scan_id, self.country)).fetchone()
            if not preview or preview['expires_at'] <= now():
                raise PlanningError('This preview expired. Organize the backlog again.', 409)
            selected = {item['album_id']: item for item in json.loads(preview['items_json'])}
            if not set(album_ids).issubset(selected):
                raise PlanningError('Album selection does not belong to this preview', 409)
            if preview['batch_id']:
                batch = db.execute('SELECT undone_at FROM backlog_batches WHERE id=?', (preview['batch_id'],)).fetchone()
                if not batch or batch['undone_at'] is not None:
                    raise PlanningError('This review batch was undone. Create a new preview before resolving again.', 409)
                rows = db.execute('SELECT album_id,decision FROM backlog_resolutions WHERE batch_id=?', (preview['batch_id'],)).fetchall()
                expected = {aid: selected[aid]['recommendation'] if decision == 'recommended' else decision for aid in album_ids}
                if {row['album_id']: row['decision'] for row in rows} != expected:
                    raise PlanningError('This preview was already used for another decision', 409)
                return {'batch_id': preview['batch_id'], 'resolved_count': len(rows), 'scan_id': scan_id}
            current = {item['album_id']: item for item in self._project(db, self._rows(db, scan_id))}
            choices = []
            for aid in album_ids:
                item = current.get(aid)
                previous = selected[aid]
                if not item or item['fingerprint'] != previous['fingerprint'] or item['resolution_id'] != previous['resolution_id'] or item['triage_bucket'] in ('waiting', 'resolved', 'other'):
                    raise PlanningError('Album evidence changed. Refresh the preview before resolving.', 409)
                chosen = item['triage_recommendation'] if decision == 'recommended' else decision
                if chosen is None or chosen in ('no_match', 'no_lossless') and chosen != item['triage_recommendation']:
                    raise PlanningError('This album needs your choice; do not label uncertain evidence as unavailable.', 409)
                choices.append((item, chosen))
            batch, stamp = str(uuid.uuid4()), now()
            db.execute('INSERT INTO backlog_batches(id,scan_id,country,created_at) VALUES(?,?,?,?)', (batch, scan_id, self.country, stamp))
            for item, chosen in choices:
                db.execute('INSERT INTO backlog_resolutions(album_id,country,decision,fingerprint,details_json,batch_id,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)',
                           (item['album_id'], self.country, chosen, item['fingerprint'], encode({'policy': POLICY_VERSION, 'reason': item.get('reason', ''), 'label': LABELS[chosen]}), batch, stamp,
                            stamp + 30*86400000 if chosen == 'snooze' else None))
            db.execute('UPDATE backlog_previews SET batch_id=? WHERE token=?', (batch, token))
            self.service.event(db, scan_id, 'backlog_resolved', {'batch_id': batch, 'album_ids': album_ids, 'decision': decision})
        return {'batch_id': batch, 'resolved_count': len(choices), 'scan_id': scan_id}

    def undo(self, scan_id, batch_id):
        with self.service.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            batch = db.execute('SELECT * FROM backlog_batches WHERE id=? AND scan_id=? AND country=?', (batch_id, scan_id, self.country)).fetchone()
            if not batch:
                raise PlanningError('Review batch does not belong to this scan', 404)
            if batch['undone_at']:
                return {'batch_id': batch_id, 'undone_count': 0, 'skipped_count': 0, 'scan_id': scan_id}
            current = {item['album_id']: item for item in self._project(db, self._rows(db, scan_id))}
            rows = db.execute('SELECT * FROM backlog_resolutions WHERE batch_id=? AND undone_at IS NULL', (batch_id,)).fetchall()
            stamp, undone, skipped = now(), 0, 0
            for row in rows:
                item = current.get(row['album_id'])
                if not item or item['resolution_id'] != row['id'] or item['fingerprint'] != row['fingerprint']:
                    skipped += 1
                    continue
                db.execute('UPDATE backlog_resolutions SET undone_at=? WHERE id=?', (stamp, row['id']))
                undone += 1
            db.execute('UPDATE backlog_batches SET undone_at=? WHERE id=?', (stamp, batch_id))
            self.service.event(db, scan_id, 'backlog_resolution_undone', {'batch_id': batch_id, 'undone_count': undone, 'skipped_count': skipped})
        return {'batch_id': batch_id, 'undone_count': undone, 'skipped_count': skipped, 'scan_id': scan_id}
