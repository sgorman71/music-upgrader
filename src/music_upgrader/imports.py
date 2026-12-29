"""Explicit retained decisions and manifest-scoped staging cleanup."""
import json
import threading
from pathlib import Path
from .capture import digest, audio_fingerprint
from .planning import unchanged_library, PlanningError
from .workflow import now

class ImportReviewRequired(PlanningError):
    def __init__(self, message):
        super().__init__(message, 409)


class ImportService:

    def __init__(self, service, planning, client=None, staging='/staging', lidarr_staging='/data/staging'):
        self._lock = threading.RLock()
        self.service, self.planning, self.client = (service, planning, client)
        self.staging = Path(staging).resolve()
        self.lidarr_staging = Path(lidarr_staging)
        if self.service is not None:
            with self.service.connect() as db:
                db.execute("UPDATE import_decisions SET state='unknown' WHERE state='pending'")

    def status(self, job_id):
        with self.service.connect() as db:
            row = db.execute('SELECT * FROM import_decisions WHERE job_id=?', (job_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        details = json.loads(result['details_json'])
        result['cleanup'] = details.get('cleanup', {})
        result['partial'] = details.get('partial', False)
        result['imported_track_ids'] = [tid for f in details.get('files', []) for tid in f['trackIds']] if row['state'] == 'imported' else []
        return result

    def evidence(self, job_id):
        with self.service.connect() as db:
            row = db.execute('SELECT * FROM download_jobs WHERE id=?', (job_id,)).fetchone()
            if not row:
                raise PlanningError('Download not found', 404)
            job = dict(row)
        report = json.loads(job['evidence_json'] or '{}')
        if job['state'] not in ('complete', 'held') or not report.get('artifact_id'):
            raise PlanningError('Verified download required', 409)
        manifest = json.loads((self.service.artifact_root / report['artifact_id'] / 'manifest.json').read_text())
        root = Path(manifest['source_root'])
        if root.is_symlink() or not root.resolve().is_relative_to(self.staging):
            raise PlanningError('Staging path unavailable', 409)
        entries = [e for e in manifest['files'] if Path(e['path']).suffix.lower() in ('.flac', '.wav', '.m4a', '.mp3', '.ogg', '.opus', '.aiff')]
        if 'observed_paths' in report:
            entries = [e for e in entries if e['path'] in report['observed_paths']]
        return (job, report, root, entries)

    def selected_evidence(self, job_id, partial=False):
        job, report, root, entries = self.evidence(job_id)
        if partial:
            from .track_review import importable_tracks
            tracks = importable_tracks(report)
            paths = [t['relative_path'] for t in tracks]
            positions = [(t.get('disc'), t.get('number')) for t in tracks]
            if not tracks or len(set(paths)) != len(paths) or len(set(positions)) != len(positions):
                raise PlanningError('No uniquely mapped verified upgrades are available', 409)
            entries = [e for e in entries if e['path'] in paths]
            if len(entries) != len(tracks):
                raise PlanningError('Verified files are missing from the saved manifest', 409)
            report = dict(report, tracks=tracks, outcome='eligible')
        return job, report, root, entries

    def _busy(self, db, album_id):
        return (db.execute("SELECT 1 FROM import_decisions d JOIN download_jobs j ON j.id=d.job_id WHERE j.album_id=? AND d.state IN('pending','importing','unknown')", (album_id,)).fetchone()
                or db.execute("SELECT 1 FROM download_jobs WHERE album_id=? AND state IN('queued','submitting','downloading','verifying','needs_reconciliation')", (album_id,)).fetchone())

    def keep(self, job_id):
        job, report, root, entries = self.evidence(job_id)
        if self.status(job_id):
            raise PlanningError('This attempt already has an import decision', 409)
        if not report.get('kept_at'):
            report['kept_at'] = now()
            from .planning import encode
            with self.service.connect() as db:
                db.execute('UPDATE download_jobs SET evidence_json=? WHERE id=?', (encode(report), job_id))
                self.service.event(db, job['run_id'], 'staged_files_kept', {'job_id': job_id})
        return {'job_id': job_id, 'kept_at': report['kept_at']}

    def matches(self, root, entry):
        path = root / entry['path']
        return not path.is_symlink() and path.resolve().is_relative_to(self.staging) and path.is_file() and (path.stat().st_size == entry['size_bytes']) and (digest(path) == entry['sha256'])

    def reject(self, job_id, reason=''):
        if not isinstance(reason, str) or len(reason) > 1000:
            raise PlanningError('Invalid rejection reason')
        old = self.status(job_id)
        if old:
            if old['decision'] != 'rejected':
                raise PlanningError('Attempt already accepted', 409)
            return old
        job, report, root, entries = self.evidence(job_id)
        from .rejections import fingerprint
        with self.service.connect() as db:
            confirmation = self.planning.job_confirmation(db, job)
            rejection_details = json.dumps({'rejection_fingerprint': fingerprint(confirmation['tidal'])})
            db.execute('INSERT INTO import_decisions(job_id,decision,reason,decided_at,state,cleanup_state,details_json) VALUES(?,?,?,?,?,?,?)', (job_id, 'rejected', reason, now(), 'rejected', 'pending', rejection_details))
        return self.cleanup(job_id)

    def cleanup(self, job_id):
        decision = self.status(job_id)
        if not decision or decision['state'] not in ('rejected', 'imported'):
            raise PlanningError('Cleanup not authorized', 409)
        job, report, root, entries = self.evidence(job_id)
        details = json.loads(decision['details_json'])
        if decision['state'] == 'imported' and details.get('partial'):
            entries = [e for e in entries if e['path'] in details['imported_paths']]
        previous = details.get('cleanup', {})
        remaining = []
        fingerprints = details.get('audio_fingerprints', {})
        with self.service.connect() as db:
            busy = self._busy(db, job['album_id'])
        if busy:
            remaining.append({'path': '', 'reason': 'Another import for this album is still active.', 'retryable': True})
        else:
            for entry in entries:
                path = root / entry['path']
                try:
                    if path.is_symlink() or not path.resolve().is_relative_to(self.staging):
                        remaining.append({'path': entry['path'], 'reason': 'Staged path was replaced by a link.', 'retryable': False})
                        continue
                    if not path.exists():
                        continue
                    expected_audio = entry.get('audio_sha256') or fingerprints.get(entry['path'])
                    same_audio = bool(expected_audio and path.suffix.lower() == '.flac' and audio_fingerprint(path) == expected_audio)
                    if self.matches(root, entry) or same_audio:
                        path.unlink()
                    else:
                        remaining.append({'path': entry['path'], 'reason': 'File changed; no matching original audio fingerprint.', 'retryable': False})
                except PermissionError:
                    remaining.append({'path': entry['path'], 'reason': 'Permission denied deleting staged file.', 'retryable': True})
                except OSError:
                    remaining.append({'path': entry['path'], 'reason': 'Staged file is temporarily unavailable.', 'retryable': True})
        attempts = previous.get('attempts', 0) + 1
        retry = bool(remaining and any(item['retryable'] for item in remaining) and attempts < 3)
        details['cleanup'] = {'attempts': attempts, 'remaining': remaining,
                              'next_retry_at': now() + 30000 * attempts if retry else None}
        with self.service.connect() as db:
            db.execute('UPDATE import_decisions SET cleanup_state=?,details_json=? WHERE job_id=?',
                       ('needs_attention' if remaining else 'complete', json.dumps(details), job_id))
        return self.status(job_id)

    def review(self, job_id, partial=False):
        if self.client is None:
            raise PlanningError('Lidarr import connection is unavailable', 503)
        job, report, root, entries = self.selected_evidence(job_id, partial)
        from .planning import content_hash
        with self.service.connect() as db:
            confirmation = self.planning.job_confirmation(db, job)
            busy = self._busy(db, job['album_id'])
        fresh = self.planning._source().library_snapshot(job['album_id'], refresh=True)
        result = self._mapping_review(job, report, root, entries, fresh, partial)
        blockers = []
        if busy:
            blockers.append('Wait for active downloads or imports for this album to finish.')
        if any(not row['import_file']['quality'] for row in result['rows']):
            blockers.append('Lidarr has not identified every staged file. Open Lidarr to correct its identification, then refresh this page.')
        if self.status(job_id):
            blockers.append('This attempt already has a decision. Return to the plan to see its status.')
        if not unchanged_library(fresh, confirmation['library']):
            blockers.append('Library changed since verification. Review the edition and verify again before importing.')
        if report.get('outcome') != 'eligible' or not entries or not all(self.matches(root, entry) for entry in entries):
            blockers.append('The verified eligible staged files are no longer all available and unchanged.')
        if (not partial and len(entries) != len(result['tracks'])) or len(entries) != len(report['tracks']):
            blockers.append('File and library track counts differ. Correct the edition in Lidarr before continuing.')
        result.update(job_id=job_id, plan_id=job['run_id'], artist=fresh['artist'], title=fresh['title'],
                      blockers=blockers, partial=partial, lidarr_url=getattr(self.client, 'origin', None))
        result['can_review'] = result['can_review'] and not blockers
        # Internal submission data is regenerated on acceptance, never trusted from the browser.
        result.pop('automatic_files')
        for row in result['rows']:
            row.pop('import_file')
        return result

    def _alternate_target(self, fresh, report, discovered, paths):
        """Bind a full alternate import to one independently verified Lidarr release."""
        from .adapters import AdapterError
        from .metadata import track, unique_tracks, contiguous
        from .track_matching import aligned_rows, mbid, variants
        album = self.client.album(fresh['id'])
        group = mbid(album.get('foreignAlbumId'))
        if (album.get('id') != fresh['id'] or album.get('artistId') != fresh['artist_id']
                or (fresh.get('musicbrainz_release_group_id') and group != fresh['musicbrainz_release_group_id'])):
            raise PlanningError('Lidarr album or release group changed. Refresh identification.', 409)
        staged = [item for item in discovered if item.get('path') in paths]
        if any((item.get('album') or {}).get('id') not in (None, fresh['id']) or
               (item.get('artist') or {}).get('id') not in (None, fresh['artist_id']) for item in staged):
            raise PlanningError('Staged files identify a different artist or album.', 409)
        ids = {item.get('albumReleaseId') for item in staged if item.get('albumReleaseId')}
        releases = [r for r in album.get('releases', []) if r.get('trackCount') == len(paths)
                    and type(r.get('id')) is int and r['id'] > 0]
        if len(ids) > 1:
            raise PlanningError('Conflicting Lidarr release identifiers. Refresh identification.', 409)
        selected = [r for r in releases if r['id'] in ids]
        if ids and not selected and ids != {(fresh.get('tracked_release') or {}).get('id')}:
            raise PlanningError('Lidarr selected a release outside this album or track count.', 409)
        choices = selected or releases
        if len(choices) != 1:
            raise PlanningError('Identify one complete alternate release in Lidarr before importing. Staged files are retained.', 409)
        release = choices[0]
        rid = release['id']
        raw = self.client.release_tracks(rid)
        if (len(raw) != len(paths) or any(t.get('albumId', fresh['id']) != fresh['id']
                or t.get('albumReleaseId', rid) != rid for t in raw)):
            raise PlanningError('Lidarr release tracks do not cover the verified album.', 409)
        try:
            tracks = unique_tracks([track(t, 'lidarr') for t in raw])
        except AdapterError:
            raise PlanningError('Lidarr release track identity is incomplete.', 409) from None
        if not contiguous(tracks, None):
            raise PlanningError('Lidarr release track positions are incomplete.', 409)
        pairs = list(aligned_rows({'tracks': tracks}, report))
        if any(not l or not r or variants(l) != variants(r) for l, r in pairs):
            raise PlanningError('Cannot uniquely align every track on the Lidarr release. Staged files are retained.', 409)
        assigned = {r['relative_path']: l['id'] for l, r in pairs}
        target = dict(id=rid, title=release.get('title'), musicbrainz_release_id=mbid(release.get('foreignReleaseId')),
                      musicbrainz_release_group_id=group)
        return target, tracks, assigned

    def _mapping_review(self, job, report, root, entries, fresh, partial=False):
        from .planning import content_hash
        folder = str(self.lidarr_staging / root.resolve().relative_to(self.staging))
        discovered = self.client.discover(folder)
        paths = sorted(str(self.lidarr_staging / (root / e['path']).resolve().relative_to(self.staging)) for e in entries)
        tracks = fresh['tracks']
        target = None
        assigned = {}
        alignment = report.get('alignment') or {}
        if not partial and (alignment.get('alternate') or (alignment.get('remaster') and any(
                item.get('path') in paths and item.get('albumReleaseId') not in (None, (fresh.get('tracked_release') or {}).get('id'))
                for item in discovered))):
            target, tracks, assigned = self._alternate_target(fresh, report, discovered, paths)
            assigned = {str(self.lidarr_staging / (root / path).resolve().relative_to(self.staging)): tid
                        for path, tid in assigned.items()}
            if set(assigned) != set(paths):
                raise PlanningError('Verified paths differ from the target release.', 409)
        if partial:
            positions = {(t['disc'], t['number']) for t in report['tracks']}
            tracks = [t for t in tracks if (t['disc'], t['number']) in positions]
            if len(tracks) != len(report['tracks']):
                raise PlanningError('Verified tracks do not match the current library release', 409)
        expected = {track['id'] for track in tracks}
        rows, automatic, issues = [], [], []
        for path in paths:
            matches = [item for item in discovered if item.get('path') == path]
            item = matches[0] if len(matches) == 1 else {}
            ids = [track.get('id') for track in item.get('tracks', [])]
            imported = dict(path=path, artistId=(item.get('artist') or {}).get('id'), albumId=job['album_id'],
                            albumReleaseId=item.get('albumReleaseId'), trackIds=ids, quality=item.get('quality'),
                            releaseGroup=item.get('releaseGroup', ''), indexerFlags=item.get('indexerFlags', 0),
                            disableReleaseSwitching=partial)
            problems = []
            if not item or not item.get('quality'):
                problems.append('Lidarr did not identify this staged file.')
            if (item.get('album') or {}).get('id') != job['album_id']:
                problems.append('Album mapping differs or is missing.')
            if len(ids) != 1 or ids[0] not in expected:
                problems.append('No match to a track in the current library release.')
            if not target and item.get('albumReleaseId') not in (None, (fresh.get('tracked_release') or {}).get('id')):
                problems.append('Lidarr release differs. Review the mapping.')
            selection = assigned.get(path) if target else (ids[0] if len(ids) == 1 and ids[0] in expected else None)
            rows.append(dict(path=path, filename=Path(path).name, selected=selection,
                             issues=problems, import_file=imported))
            automatic.append(imported)
        covered = [track for file in automatic for track in file['trackIds']]
        if any(row['issues'] for row in rows):
            issues.append('Lidarr album/track mapping requires review')
        if set(covered) != expected or len(covered) != len(expected) or len(covered) != len(report['tracks']):
            issues.append('Lidarr track coverage requires review')
        if target:
            issues.append('Confirm all tracks and the target Lidarr release before switching.')
        token = content_hash(dict(job_id=job['id'], target=target, tracks=tracks, mapping=automatic, partial=partial, library={k: v for k, v in fresh.items() if k != 'observed_at'}, entries=entries))
        return dict(rows=rows, tracks=tracks, target_release=target, issues=issues, token=token, automatic_files=automatic,
                    can_review=bool(rows and len(rows) == len(tracks) == len(report['tracks']) and (fresh.get('tracked_release') or {}).get('id') and
                                    all(row['import_file']['quality'] for row in rows)))

    def accept(self, job_id, mapping=None, review_token=None, partial=False):
        if self.client is None:
            raise PlanningError('Lidarr import connection is unavailable', 503)
        old = self.status(job_id)
        if old:
            if old['decision'] != 'accepted':
                raise PlanningError('Attempt already rejected', 409)
            return old
        job, report, root, entries = self.selected_evidence(job_id, partial)
        with self.service.connect() as db:
            busy = self._busy(db, job['album_id'])
        if busy:
            raise PlanningError('This album already has an active or uncertain import', 409)
        if report.get('outcome') != 'eligible' or not entries or (not all((self.matches(root, e) for e in entries))):
            raise PlanningError('Verified eligible files required', 409)
        from .planning import content_hash, encode
        with self.service.connect() as db:
            confirmation=self.planning.job_confirmation(db,job)
        fresh = self.planning._source().library_snapshot(job['album_id'], refresh=True)
        if not unchanged_library(fresh, confirmation['library']):
            raise PlanningError('Library changed since verification', 409)
        review = self._mapping_review(job, report, root, entries, fresh, partial)
        if mapping is None:
            if review['issues']:
                raise ImportReviewRequired('; '.join(review['issues']))
            files = review['automatic_files']
        else:
            if review_token != review['token']:
                raise PlanningError('Import review changed; refresh the review before accepting', 409)
            if not isinstance(mapping, list) or len(mapping) != len(review['rows']):
                raise PlanningError('Assign every staged file to one library track', 409)
            assignments = {}
            for item in mapping:
                if not isinstance(item, dict) or set(item) != {'path', 'track_id'} or not isinstance(item['path'], str) or type(item['track_id']) is not int:
                    raise PlanningError('Invalid import mapping')
                if item['path'] in assignments:
                    raise PlanningError('Each staged file must appear once', 409)
                assignments[item['path']] = item['track_id']
            expected = {track['id'] for track in review['tracks']}
            if set(assignments) != {row['path'] for row in review['rows']} or set(assignments.values()) != expected or len(assignments) != len(expected):
                raise PlanningError('Assign each selected library track exactly once', 409)
            if not review['can_review']:
                raise PlanningError('Refresh Lidarr identification before importing these files', 409)
            if review['target_release'] and any(assignments[row['path']] != row['selected'] for row in review['rows']):
                raise PlanningError('Reviewed mapping differs from the verified alternate release.', 409)
            release = review['target_release'] or fresh.get('tracked_release') or {}
            files = [dict(row['import_file'], artistId=fresh['artist_id'], albumId=job['album_id'],
                          albumReleaseId=release['id'], trackIds=[assignments[row['path']]],
                          disableReleaseSwitching=not bool(review['target_release'])) for row in review['rows']]
        details = {'files': files, 'target_release': review['target_release'], 'partial': partial, 'imported_paths': [e['path'] for e in entries],
                   'track_reports': report['tracks'],
                   'untouched_track_files': {str(t['id']): t.get('file_id') for t in fresh['tracks'] if t['id'] not in {tid for f in files for tid in f['trackIds']}},
                   'audio_fingerprints': {entry['path']: audio_fingerprint(root / entry['path']) for entry in entries if Path(entry['path']).suffix.lower() == '.flac'}}
        by_path = {str(self.lidarr_staging / (root / t['relative_path']).resolve().relative_to(self.staging)): t['delivered']
                   for t in report['tracks'] if t.get('relative_path')}
        details['expected_by_track'] = {str(tid): by_path[f['path']] for f in files for tid in f['trackIds'] if f['path'] in by_path}
        with self.service.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._busy(db, job['album_id']):
                raise PlanningError('Wait for active downloads or imports for this album', 409)
            db.execute('INSERT INTO import_decisions(job_id,decision,reason,decided_at,state,cleanup_state,details_json) VALUES(?,?,?,?,?,?,?)', (job_id, 'accepted', '', now(), 'pending', 'retained', encode(details)))
        try:
            command = self.client.submit(files)
            with self.service.connect() as db:
                db.execute("UPDATE import_decisions SET state='importing',command_id=? WHERE job_id=?", (command['id'], job_id))
        except Exception:
            with self.service.connect() as db:
                db.execute("UPDATE import_decisions SET state='unknown' WHERE job_id=?", (job_id,))
        return self.status(job_id)

    def poll(self):
        with self.service.connect() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM import_decisions WHERE state='importing'")]
        for row in rows:
            try:
                command = self.client.command(row['command_id'])
                if command['status'] not in ('completed', 'failed', 'aborted', 'cancelled'):
                    continue
                job, report, root, entries = self.evidence(row['job_id'])
                state = 'failed'
                if command['status'] == 'completed':
                    details = json.loads(row['details_json'])
                    expected_tracks = {tid for f in details['files'] for tid in f['trackIds']}
                    track_files = {t['id']: t.get('trackFileId') for t in self.client.tracks(job['album_id'])}
                    inventory = self.client.files(job['album_id'])
                    files = [f for f in inventory if f['id'] in {track_files.get(tid) for tid in expected_tracks}] if details.get('partial') else inventory
                    selected_reports = details.get('track_reports', report['tracks'])
                    expected = sorted(((str(t['delivered']['bits']) + 'bit', str(t['delivered']['sample_rate_hz'] / 1000).rstrip('0').rstrip('.') + 'kHz', t['delivered']['channels'], str(t['delivered'].get('codec', '')).casefold()) for t in selected_reports))
                    actual = sorted(((str((f.get('mediaInfo') or {}).get('audioBits') or ''), str((f.get('mediaInfo') or {}).get('audioSampleRate') or '').replace(' ', ''), (f.get('mediaInfo') or {}).get('audioChannels', 0), str((f.get('mediaInfo') or {}).get('audioCodec') or '').casefold()) for f in files))
                    imported_ids={f['id'] for f in files}
                    expected_tracks={t for f in json.loads(row['details_json'])['files'] for t in f['trackIds']}
                    matched_tracks={t['id'] for t in self.client.tracks(job['album_id']) if t.get('trackFileId') in imported_ids}
                    untouched = all(track_files.get(int(tid)) == file_id for tid, file_id in details.get('untouched_track_files', {}).items()) if details.get('partial') else True
                    per_track = True
                    for tid, delivered in details.get('expected_by_track', {}).items():
                        matches = [f for f in files if f['id'] == track_files.get(int(tid))]
                        info = (matches[0].get('mediaInfo') or {}) if len(matches) == 1 else {}
                        per_track = per_track and (str(info.get('audioBits')),str(info.get('audioSampleRate')).replace(' ',''),info.get('audioChannels'),str(info.get('audioCodec')).casefold()) == (str(delivered['bits'])+'bit',str(delivered['sample_rate_hz']/1000).rstrip('0').rstrip('.')+'kHz',delivered['channels'],str(delivered['codec']).casefold())
                    target = details.get('target_release')
                    if target:
                        from .track_matching import mbid
                        album = self.client.album(job['album_id'])
                        monitored = [r for r in album.get('releases', []) if r.get('monitored')]
                        per_track = (per_track and len(monitored) == 1 and monitored[0].get('id') == target['id']
                                     and mbid(monitored[0].get('foreignReleaseId')) == target['musicbrainz_release_id']
                                     and mbid(album.get('foreignAlbumId')) == target['musicbrainz_release_group_id']
                                     and set(track_files) == expected_tracks and len(set(track_files.values())) == len(expected_tracks))
                    if per_track and untouched and matched_tracks == expected_tracks and actual == expected and all((not f['path'].startswith(str(self.lidarr_staging)) for f in files)):
                        state = 'imported'
                with self.service.connect() as db:
                    db.execute('UPDATE import_decisions SET state=?,cleanup_state=? WHERE job_id=?', (state, 'pending' if state == 'imported' else 'retained', row['job_id']))
                if state == 'imported':
                    self.cleanup(row['job_id'])
            except Exception:
                continue
        # Retry only terminal decisions, never submit an import from cleanup.
        with self.service.connect() as db:
            cleanup_rows = [dict(row) for row in db.execute("SELECT * FROM import_decisions WHERE state IN('imported','rejected') AND cleanup_state IN('pending','needs_attention')")]
        for row in cleanup_rows:
            info = json.loads(row['details_json']).get('cleanup')
            if info is not None and (not info.get('next_retry_at') or info['next_retry_at'] > now()):
                continue
            try:
                self.cleanup(row['job_id'])
            except (PlanningError, OSError):
                continue


class LidarrImportClient:

    def __init__(self, origin, key, transport=None):
        from urllib.request import build_opener, ProxyHandler
        from .adapters import NoRedirect
        self.origin = origin.rstrip('/')
        self.key = key
        self.transport = transport or build_opener(ProxyHandler({}), NoRedirect).open

    def request(self, path, body=None):
        from urllib.request import Request
        try:
            with self.transport(Request(self.origin + path, headers={'X-Api-Key': self.key, 'Content-Type': 'application/json'}, data=None if body is None else json.dumps(body).encode()), timeout=30) as r:
                return json.load(r)
        except Exception:
            raise PlanningError('Lidarr request failed; inspect import before retrying', 503) from None

    def discover(self, folder):
        from urllib.parse import urlencode
        return self.request('/api/v1/manualimport?' + urlencode({'folder': folder, 'filterExistingFiles': 'false', 'replaceExistingFiles': 'false'}))

    def submit(self, files):
        return self.request('/api/v1/command', {'name': 'ManualImport', 'files': files, 'importMode': 'copy', 'replaceExistingFiles': False})

    def command(self, identifier):
        return self.request('/api/v1/command/' + str(identifier))

    def album(self, identifier):
        return self.request('/api/v1/album/' + str(identifier))

    def release_tracks(self, identifier):
        return self.request('/api/v1/track?albumReleaseId=' + str(identifier))

    def tracks(self, identifier):
        return self.request('/api/v1/track?albumId=' + str(identifier))

    def files(self, identifier):
        return self.request('/api/v1/trackfile?albumId=' + str(identifier))

def serialized(method):
    from functools import wraps

    @wraps(method)
    def invoke(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return invoke
for method_name in ('accept', 'reject', 'cleanup', 'poll', 'review', 'keep'):
    setattr(ImportService, method_name, serialized(getattr(ImportService, method_name)))
