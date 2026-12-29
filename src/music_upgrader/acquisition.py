"""Durable sequential download queue; uncertain external effects never retry."""
import json
import uuid
import shutil
import threading
from functools import wraps
from pathlib import Path
from .capture import storage_usage, BUDGET_BYTES
from .planning import unchanged_library, PlanningError, encode, idempotency, content_hash, lossless_availability
from .workflow import now

class AcquisitionService:

    def __init__(self, service, planning, worker=None):
        self.service, self.planning, self.worker = (service, planning, worker)
        self._lock = threading.RLock()
        self.runner_error = False
        with service.connect() as db:
            if not getattr(worker, 'shared_staging', False):
                db.execute("UPDATE download_jobs SET state='needs_reconciliation',reason='Coordinator restarted during external work' WHERE state='downloading'")
            db.execute("UPDATE download_jobs SET state='needs_reconciliation',reason='Coordinator restarted during external work' WHERE state IN('submitting','verifying') OR (state='downloading' AND worker_job_id IS NULL)")
            db.execute("UPDATE download_authorizations SET state='needs_reconciliation' WHERE id IN(SELECT authorization_id FROM download_jobs WHERE state='needs_reconciliation')")

    def readiness(self):
        if self.runner_error:
            return {'ready': False, 'reasons': ['Download runner requires operator inspection']}
        if self.service.integrity_hold:
            return {'ready': False, 'reasons': ['Artifact integrity requires reconciliation']}
        if self.worker is None:
            return {'ready': False, 'reasons': ['Existing Tidarr connection is not configured']}
        try:
            result = self.worker.readiness()
            if result.get('ready') is not True:
                return {'ready': False, 'reasons': result.get('reasons') or ['Worker readiness is not proven']}
            if not result.get('budget_roots') or (not getattr(self.worker, 'shared_staging', False) and (type(result.get('max_attempt_bytes')) is not int or not 0 < result['max_attempt_bytes'] <= BUDGET_BYTES // 4)):
                return {'ready': False, 'reasons': ['Worker storage allowance is not configured']}
            if type(result.get('external_used_bytes', 0)) is not int or result.get('external_used_bytes', 0) < 0:
                return {'ready': False, 'reasons': ['External worker storage accounting is invalid']}
            self._roots(result)
            return result
        except Exception:
            return {'ready': False, 'reasons': ['Worker readiness could not be verified']}

    def _roots(self, ready):
        roots = []
        for value in [*ready['budget_roots'], self.service.artifact_root]:
            path = Path(value)
            if path.is_symlink() or not path.is_dir():
                raise ValueError('Unsafe budget root')
            path = path.resolve()
            if path in roots:
                continue
            if any((path in other.parents or other in path.parents for other in roots)):
                raise ValueError('Overlapping budget roots')
            roots.append(path)
        workspace = Path(self.worker.workspace).resolve()
        if not any((workspace == root or root in workspace.parents for root in roots)):
            raise ValueError('Workspace outside budget')
        return roots

    def _candidate_usage(self, roots):
        if not getattr(self.worker, 'shared_staging', False):
            return storage_usage(roots)
        used = storage_usage([self.service.artifact_root])
        seen = set()
        for path in Path(self.service.artifact_root).glob('*/manifest.json'):
            manifest = json.loads(path.read_text())
            if manifest.get('version') != 2:
                continue
            source = Path(manifest['source_root'])
            if not source.is_relative_to(Path(self.worker.workspace).resolve()):
                continue
            for entry in manifest['files']:
                audio = source / entry['path']
                if audio not in seen and audio.is_file():
                    used += audio.stat().st_size
                    seen.add(audio)
        tracked_usage = getattr(self.worker, 'tracked_usage_bytes', None)
        if tracked_usage:
            with self.service.connect() as db:
                identifiers = [r[0] for r in db.execute('SELECT COALESCE(worker_job_id,attempt_id) FROM download_jobs WHERE attempt_id IS NOT NULL')]
            used += tracked_usage(identifiers)
        return used

    def status(self, plan_id):
        plan = self.planning.plan(plan_id)
        with self.service.connect() as db:
            row = db.execute('SELECT * FROM download_authorizations WHERE run_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1', (plan_id,)).fetchone()
            jobs = [] if row is None else [dict(x) for x in db.execute('SELECT * FROM download_jobs WHERE run_id=? ORDER BY rowid', (plan_id,))]
        for job in jobs:
            with self.service.connect() as db:
                attempt=db.execute('SELECT created_at FROM acquisition_attempts WHERE id=?',(job['attempt_id'],)).fetchone()
                payload=json.loads(db.execute('SELECT payload_json FROM download_authorizations WHERE id=?',(job['authorization_id'],)).fetchone()[0])
            job['retry_of'] = payload.get('retry_of')
            job['retry_track_ids'] = payload.get('track_ids')
            job['attempted_at']=attempt[0] if attempt else None
            job['progress'] = json.loads(job['evidence_json'] or '{}').get('progress')
            job['report'] = json.loads(job['evidence_json']) if job['state'] in ('complete', 'held') and job['evidence_json'] else None
            if job['report'] and job['report'].get('artifact_id'):
                from .capture import staged_evidence_status
                manifest_path = Path(self.service.artifact_root) / job['report']['artifact_id'] / 'manifest.json'
                if manifest_path.is_file():
                    job['report']['staged_evidence'] = staged_evidence_status(json.loads(manifest_path.read_text()))
        for job in jobs:
            with self.service.connect() as db:
                decision=db.execute('SELECT * FROM import_decisions WHERE job_id=?',(job['id'],)).fetchone()
            job['decision']=dict(decision) if decision else None
            if job['decision']:job['decision']['import_state']=job['decision']['state']
            if job.get('report'):
                plan=self.planning.plan(plan_id)
                album=next(a for a in plan['albums'] if a['album_id']==job['album_id'])
                with self.service.connect() as db:
                    saved=self.planning.job_confirmation(db,job)
                library=saved['library'];files={f['id']:f for f in library['files']}
                baselines={(t['disc'],t['number']):files.get(t.get('file_id'),{}) for t in library['tracks']}
                by_id = {t['id']: files.get(t.get('file_id'), {}) for t in library['tracks']}
                for track in job['report'].get('tracks', []):
                    track['baseline'] = (by_id.get(track['library_track_id'], {}) if 'library_track_id' in track
                                         else baselines.get((track.get('disc'), track.get('number')), {}))
                from .track_review import importable_tracks, track_choices
                with self.service.connect() as db:
                    imported_ids = {tid for row in db.execute("SELECT d.details_json FROM import_decisions d JOIN download_jobs j ON j.id=d.job_id WHERE j.run_id=? AND j.album_id=? AND d.state='imported'",(plan_id,job['album_id'])) for f in json.loads(row[0]).get('files',[]) for tid in f['trackIds']}
                if job['decision']:
                    details=json.loads(job['decision']['details_json'])
                    if job['decision']['state']=='imported':
                        imported_ids.update(tid for f in details.get('files',[]) for tid in f['trackIds'])
                choices = track_choices(saved, job['report'], imported_ids)
                if job['decision'] and job['decision']['state'] == 'imported' and details.get('target_release'):
                    for choice in choices:
                        choice['state'] = 'imported'
                if job['retry_track_ids']:
                    choices = [t for t in choices if t['tidal_track_id'] in job['retry_track_ids']]
                job['report']['track_choices'] = choices
                job['report']['missing_tracks'] = [t for t in choices if t['state']=='missing']
                job['report']['importable_count'] = len(importable_tracks(job['report']))
        latest = {job['album_id']: job for job in jobs}
        summary = {'total': len(plan['albums']), 'verified': sum(job['state'] == 'complete' for job in latest.values()),
                   'ready': 0, 'matching': 0, 'needs_choice': 0, 'no_upgrade': 0}
        for album in plan['albums']:
            if album['album_id'] in latest:
                continue
            if not album.get('confirmation') and (album.get('match') or {}).get('state') == 'no_upgrade':
                summary['no_upgrade'] += 1
            elif not album.get('confirmation') and (album.get('match') or {}).get('state') == 'pending':
                summary['matching'] += 1
            elif album['state'] == 'confirmed' and not album['confirmation_stale'] and lossless_availability(album['confirmation']['tidal']) != 'unavailable':
                summary['ready'] += 1
            else:
                summary['needs_choice'] += 1
        return {'plan_id': plan_id, 'state': row['state'] if row else 'not_started', 'jobs': jobs,
                'summary': summary, 'readiness': self.readiness()}

    def retry_missing(self, plan_id, job_id, idempotency_key=None):
        key = idempotency(idempotency_key)
        plan = self.planning.plan(plan_id)
        if plan['lifecycle'] != 'active':
            raise PlanningError('This plan is no longer active', 409)
        with self.service.connect() as db:
            replay=db.execute('SELECT payload_json FROM download_authorizations WHERE request_key=?',(key,)).fetchone() if key else None
            if replay:
                if json.loads(replay[0]).get('retry_of') != job_id:
                    raise PlanningError('Retry request changed',409)
                return self.status(plan_id)
        status = self.status(plan_id)
        parent=next((j for j in status['jobs'] if j['id']==job_id),None)
        if not parent or parent['state'] not in ('complete','held') or (not (parent.get('report') or {}).get('artifact_id') and not parent['retry_of']):
            raise PlanningError('A finished verified attempt is required before retrying missing tracks',409)
        if ((parent.get('report') or {}).get('alignment') or {}).get('alternate'):
            raise PlanningError('A different track layout requires a complete release. Keep all verified files together.', 409)
        if (parent.get('decision') or {}).get('decision')=='rejected':
            raise PlanningError('This attempt was rejected; choose an edition again',409)
        with self.service.connect() as db:
            saved=self.planning.job_confirmation(db,parent)
        selected_album=next(a for a in plan['albums'] if a['album_id']==parent['album_id'])
        if not selected_album['confirmation'] or selected_album['confirmation']['tidal']['id']!=saved['tidal']['id']:
            raise PlanningError('The selected edition changed; review it before retrying',409)
        present={(t['disc'],t['number']) for j in status['jobs'] if j['album_id']==parent['album_id']
                 for t in (j.get('report') or {}).get('tracks',[])}
        missing=[t for t in saved['tidal']['tracks'] if (t['disc'],t['number']) not in present]
        if parent['retry_track_ids']:
            missing=[t for t in missing if t['id'] in parent['retry_track_ids']]
        if not missing:
            raise PlanningError('No missing tracks remain to retry',409)
        if not self.readiness()['ready'] or not hasattr(self.worker,'submit_retry'):
            raise PlanningError('Track retries are not available from the configured worker',503)
        library,tidal=self.planning._read_pair(parent['album_id'],saved['tidal']['id'],True)
        identity=lambda data:[(t['id'],t['disc'],t['number'],t['title'],t.get('version','')) for t in data['tracks']]
        if identity(tidal)!=identity(saved['tidal']) or self.planning.compare(library,tidal)['requires_review']:
            raise PlanningError('Edition changed; review it before retrying missing tracks',409)
        if hasattr(self.worker, '_album_output'):
            staged=self.worker._album_output(tidal['artist'],tidal['title'],allow_empty=True)
            staged_positions={(t['disc_number'],t['track_number']) for t in staged['tracks']}
            if any((t['disc'],t['number']) in staged_positions for t in missing):
                raise PlanningError('A missing track is already in staging. Keep it and review before downloading again.',409)
        confirmation=dict(saved,library=library,tidal=tidal)
        protected=[]
        from .capture import digest
        for j in status['jobs']:
            report=j.get('report') or {}
            if j['album_id']!=parent['album_id'] or not report.get('artifact_id'):
                continue
            manifest=json.loads((self.service.artifact_root/report['artifact_id']/'manifest.json').read_text())
            root=Path(manifest.get('source_root',''))
            if not root.is_absolute() or root.is_symlink() or not root.resolve().is_relative_to(Path(self.worker.workspace).resolve()):
                raise PlanningError('Retry staging location is not proven',409)
            for entry in manifest['files']:
                path=root/entry['path']
                if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                    raise PlanningError('Unsafe staged file',409)
                if path.is_file():
                    if digest(path)!=entry['sha256']:
                        raise PlanningError('Staged files changed; review before retrying',409)
                    protected.append({'path':str(path),'sha256':entry['sha256']})
        payload={'run_id':plan_id,'retry_of':job_id,'track_ids':[t['id'] for t in missing],
                 'retry_confirmation':confirmation,'protected_files':protected}
        with self.service.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            replay=db.execute('SELECT payload_json FROM download_authorizations WHERE request_key=?',(key,)).fetchone() if key else None
            if replay:
                if json.loads(replay[0]).get('retry_of')!=job_id:
                    raise PlanningError('Retry request changed',409)
                return self.status(plan_id)
            if db.execute("SELECT 1 FROM download_jobs WHERE album_id=? AND state IN('queued','submitting','downloading','verifying','needs_reconciliation')",(parent['album_id'],)).fetchone() or db.execute("SELECT 1 FROM import_decisions d JOIN download_jobs j ON j.id=d.job_id WHERE j.album_id=? AND d.state IN('pending','importing','unknown')",(parent['album_id'],)).fetchone():
                raise PlanningError('Wait for existing downloads or imports for this album',409)
            auth=str(uuid.uuid4())
            db.execute('INSERT INTO download_authorizations VALUES(?,?,?,?,?,?)',(auth,plan_id,key,encode(payload),'queued',now()))
            db.execute('INSERT INTO download_jobs(id,authorization_id,run_id,album_id,confirmation_id,state) VALUES(?,?,?,?,?,?)',
                       (str(uuid.uuid4()),auth,plan_id,parent['album_id'],parent['confirmation_id'],'queued'))
            self.service.event(db,plan_id,'missing_tracks_retry_authorized',{'job_id':job_id,'track_ids':payload['track_ids']})
        return self.status(plan_id)

    def _observe_job(self, job):
        with self.service.connect() as db:
            payload=json.loads(db.execute('SELECT payload_json FROM download_authorizations WHERE id=?',(job['authorization_id'],)).fetchone()[0])
        if payload.get('retry_of'):
            return self.worker.observe_retry(job['worker_job_id'] or job['attempt_id'],payload['retry_confirmation'],payload['track_ids'])
        return self.worker.observe(job['worker_job_id'] or job['attempt_id'])

    def start(self, plan_id, idempotency_key=None, retry_rejected=False):
        if type(retry_rejected) is not bool:
            raise PlanningError('Retry switch must be a boolean')
        key = idempotency(idempotency_key)
        plan = self.planning.plan(plan_id)
        if plan.get('lifecycle','active') != 'active':
            raise PlanningError('This plan is no longer active',409)
        selected = [a for a in plan['albums'] if a['state'] == 'confirmed' and (not a['confirmation_stale'])]
        with self.service.connect() as db:
            attempted={r[0] for r in db.execute('SELECT album_id FROM download_jobs WHERE run_id=? AND attempt_id IS NOT NULL',(plan_id,))}
        selected=[a for a in selected if a['album_id'] not in attempted and lossless_availability(a['confirmation']['tidal']) != 'unavailable']
        if not retry_rejected:
            with self.service.connect() as db:
                rejected={(r[0],r[1]) for r in db.execute("SELECT j.album_id,json_extract(s.canonical_json,'$.id') FROM import_decisions d JOIN download_jobs j ON j.id=d.job_id JOIN edition_confirmations c ON c.id=j.confirmation_id JOIN review_snapshots s ON s.id=c.tidal_snapshot_id WHERE d.decision='rejected'")}
            selected=[a for a in selected if (a['album_id'],a['confirmation']['tidal']['id']) not in rejected]
        payload = encode({'run_id': plan_id, 'confirmations': [a['confirmation']['id'] for a in selected], 'policy': {'quality': 'MAX', 'channels': 2, 'allow_atmos': False}, 'test_run': plan['test_run'], 'retry_rejected': retry_rejected})
        with self.service.connect() as db:
            replay = db.execute('SELECT * FROM download_authorizations WHERE request_key=?', (key,)).fetchone() if key else None
            if replay:
                original = json.loads(replay['payload_json'])
                if original.get('retry_of'):
                    raise PlanningError('This request key belongs to a missing-track retry',409)
                current = [a['confirmation']['id'] for a in plan['albums'] if a['confirmation'] and (not a['confirmation_stale']) and (a['confirmation']['id'] in original['confirmations'])]
                if original['run_id'] != plan_id or original['confirmations'] != current or original['test_run'] != plan['test_run'] or original.get('retry_rejected',False) != retry_rejected:
                    raise PlanningError('Download request changed', 409)
                return self.status(plan_id)
        if plan.get('matching_pending'):
            raise PlanningError('Edition matching is still running. Wait until all selected albums have been checked.', 409)
        if not selected and any(lossless_availability((a.get('confirmation') or {}).get('tidal', {})) == 'unavailable' for a in plan['albums']):
            raise PlanningError('Lossless unavailable for this edition; choose another edition', 409)
        if not selected:
            raise PlanningError('No current confirmed albums are ready', 409)
        readiness=self.readiness()
        if not readiness['ready']:
            raise PlanningError('Download worker is not ready',503)
        if readiness.get('single_album_only') is True and (not plan['test_run'] or len(plan['albums'])!=1):
            raise PlanningError('The first download requires a single-album Test run',409)
        identifier = str(uuid.uuid4())
        with self.service.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            replay = db.execute('SELECT * FROM download_authorizations WHERE request_key=?', (key,)).fetchone() if key else None
            if replay:
                original = json.loads(replay['payload_json'])
                if original.get('retry_of'):
                    raise PlanningError('This request key belongs to a missing-track retry',409)
                current = [a['confirmation']['id'] for a in plan['albums'] if a['confirmation'] and (not a['confirmation_stale']) and (a['confirmation']['id'] in original['confirmations'])]
                if original['run_id'] != plan_id or original['confirmations'] != current or original['test_run'] != plan['test_run'] or original.get('retry_rejected',False) != retry_rejected:
                    raise PlanningError('Download request changed', 409)
                return self.status(plan_id)
            if db.execute("SELECT 1 FROM edition_matches m JOIN run_albums a ON a.run_id=m.run_id AND a.album_id=m.album_id WHERE a.run_id=? AND a.excluded=0 AND a.confirmation_id IS NULL AND m.state='pending'", (plan_id,)).fetchone():
                raise PlanningError('Edition matching is still running. Wait until all selected albums have been checked.', 409)
            if db.execute("SELECT 1 FROM download_authorizations WHERE run_id=? AND state!='complete'", (plan_id,)).fetchone():
                raise PlanningError('This plan already has a download authorization', 409)
            for a in selected:
                if db.execute("SELECT 1 FROM download_jobs WHERE album_id=? AND state IN('queued','submitting','downloading','verifying','needs_reconciliation')", (a['album_id'],)).fetchone():
                    raise PlanningError('Album already has active download work', 409)
                current = db.execute('SELECT confirmation_id,state FROM run_albums WHERE run_id=? AND album_id=?', (plan_id, a['album_id'])).fetchone()
                if current['confirmation_id'] != a['confirmation']['id'] or current['state'] != 'confirmed':
                    raise PlanningError('Edition changed', 409)
            db.execute('INSERT INTO download_authorizations VALUES(?,?,?,?,?,?)', (identifier, plan_id, key, payload, 'queued', now()))
            for a in selected:
                db.execute('INSERT INTO download_jobs(id,authorization_id,run_id,album_id,confirmation_id,state) VALUES(?,?,?,?,?,?)', (str(uuid.uuid4()), identifier, plan_id, a['album_id'], a['confirmation']['id'], 'queued'))
        return self.status(plan_id)

    def pause(self, plan_id):
        with self.service.connect() as db:
            db.execute("UPDATE download_authorizations SET state='paused' WHERE run_id=? AND state IN('queued','running')", (plan_id,))
        return self.status(plan_id)

    def resume(self, plan_id):
        with self.service.connect() as db:
            db.execute("UPDATE download_authorizations SET state='queued' WHERE run_id=? AND state='paused'", (plan_id,))
        return self.status(plan_id)

    def step(self):
        if getattr(self,'imports',None) is not None:
            self.imports.poll()
        if self.worker is not None:
            self.poll()
        ready = self.readiness()
        if not ready['ready'] or getattr(self, 'runner_error', False):
            return
        with self.service.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM workflow_claims').fetchone() or db.execute("SELECT 1 FROM download_jobs WHERE state='needs_reconciliation'").fetchone():
                return
            job = db.execute("SELECT j.* FROM download_jobs j JOIN download_authorizations a ON a.id=j.authorization_id WHERE j.state='queued' AND a.state IN('queued','running') AND EXISTS(SELECT 1 FROM runs r WHERE r.id=j.run_id AND r.lifecycle='active') AND EXISTS(SELECT 1 FROM run_albums ra WHERE ra.run_id=j.run_id AND ra.album_id=j.album_id AND ra.excluded=0) ORDER BY a.created_at,j.rowid LIMIT 1").fetchone()
            if job is None:
                return
            roots = self._roots(ready)
            allowance = ready.get('max_attempt_bytes', 0)
            if self._candidate_usage(roots) + ready.get('external_used_bytes', 0) + (0 if getattr(self.worker, 'shared_staging', False) else 3 * allowance) >= BUDGET_BYTES or any((shutil.disk_usage(root).free < 3 * allowance for root in roots)):
                db.execute("UPDATE download_jobs SET reason='Insufficient candidate storage headroom' WHERE id=?", (job['id'],))
                db.execute("UPDATE download_authorizations SET state='paused' WHERE id=?", (job['authorization_id'],))
                return
            attempt = str(uuid.uuid4())
            db.execute('INSERT INTO acquisition_attempts VALUES(?,?,?,?,?,?)', (attempt, job['run_id'], job['album_id'], 'prepared', 'MAX', now()))
            db.execute('INSERT INTO workflow_claims VALUES(?,?)', ('worker-workspace:real', attempt))
            db.execute('INSERT INTO storage_reservations VALUES(?,?,?)', (attempt, 3 * allowance, 'reserved'))
            db.execute("UPDATE download_jobs SET state='submitting',attempt_id=?,evidence_json=? WHERE id=?", (attempt, encode({'storage_config': {'max_attempt_bytes': allowance, 'budget_roots': [str(r) for r in roots]}}), job['id']))
            db.execute("UPDATE download_authorizations SET state='running' WHERE id=?", (job['authorization_id'],))
        submitted = False
        try:
            plan = self.planning.plan(job['run_id'])
            album = next((a for a in plan['albums'] if a['album_id'] == job['album_id']))
            with self.service.connect() as db:
                payload=json.loads(db.execute('SELECT payload_json FROM download_authorizations WHERE id=?',(job['authorization_id'],)).fetchone()[0])
                confirmation=self.planning.job_confirmation(db,job)
            if not payload.get('retry_of') and (album['confirmation_stale'] or album['confirmation']['id'] != job['confirmation_id']):
                raise ValueError('Stale confirmation')
            fresh_library, fresh_tidal = self.planning._read_pair(job['album_id'], confirmation['tidal']['id'], refresh=True)
            if not unchanged_library(fresh_library, confirmation['library']) or content_hash(fresh_tidal) != content_hash(confirmation['tidal']):
                raise ValueError('Source evidence changed')
            if lossless_availability(fresh_tidal) == 'unavailable':
                raise ValueError('Lossless unavailable for this edition')
            with self.service.connect() as db:
                db.execute('INSERT INTO download_operation_intents VALUES(?,?,?,?,?,?)', (str(uuid.uuid4()), job['id'], attempt, 'submit', 'prepared', now()))
            submitted = True
            submission={'confirmation':confirmation,'tidal_album_id':confirmation['tidal']['id'],'attempt_id':attempt,'run_id':job['run_id'],'album_id':job['album_id'],'confirmation_id':job['confirmation_id'],'quality':'MAX','channels':2,'allow_atmos':False}
            if payload.get('retry_of'):
                submission['track_ids']=payload['track_ids']
            result = self.worker.submit_retry(submission) if payload.get('retry_of') else self.worker.submit(submission)
            if not isinstance(result.get('id'), str) or not result['id']:
                raise ValueError('Missing worker identity')
            with self.service.connect() as db:
                db.execute("UPDATE download_jobs SET worker_job_id=?,state='downloading' WHERE id=?", (result['id'], job['id']))
                db.execute("UPDATE download_operation_intents SET state='submitted' WHERE job_id=?", (job['id'],))
        except Exception:
            if not submitted:
                self._safe_failure(job, attempt, 'Source evidence changed or could not be refreshed before submission')
                return
            with self.service.connect() as db:
                db.execute("UPDATE download_jobs SET state='needs_reconciliation',reason='Submission outcome is uncertain; do not retry' WHERE id=?", (job['id'],))
                db.execute("UPDATE download_authorizations SET state='needs_reconciliation' WHERE id=?", (job['authorization_id'],))
                db.execute("UPDATE download_operation_intents SET state='unknown' WHERE job_id=?", (job['id'],))

    def reconcile(self, plan_id):
        with self.service.connect() as db:
            jobs = db.execute("SELECT * FROM download_jobs WHERE run_id=? AND attempt_id IS NOT NULL AND state IN('downloading','needs_reconciliation')", (plan_id,)).fetchall()
        for job in jobs:
            try:
                observation = self._observe_job(job)
            except Exception:
                continue
            with self.service.connect() as db:
                if getattr(self.worker, 'shared_staging', False) and observation.get('state') in ('running', 'complete', 'failed'):
                    db.execute("UPDATE download_jobs SET state='downloading',worker_job_id=COALESCE(worker_job_id,attempt_id),reason='' WHERE id=?", (job['id'],))
                    db.execute("UPDATE download_authorizations SET state='running' WHERE id=? AND state='needs_reconciliation'", (job['authorization_id'],))
                    db.execute("UPDATE download_operation_intents SET state='submitted' WHERE job_id=?", (job['id'],))

        return self.status(plan_id)

    def _hold(self, job, reason):
        with self.service.connect() as db:
            db.execute("UPDATE download_jobs SET state='needs_reconciliation',reason=? WHERE id=?", (reason, job['id']))
            db.execute("UPDATE download_authorizations SET state='needs_reconciliation' WHERE id=?", (job['authorization_id'],))

    def poll(self):
        from pathlib import Path
        from .capture import capture_workspace, cleanup_workspace
        from .policy import measure_file, evaluate_track, evaluate_album
        with self.service.connect() as db:
            job = db.execute("SELECT * FROM download_jobs WHERE state='downloading' ORDER BY rowid LIMIT 1").fetchone()
        if job is None:
            return
        try:
            observation = self._observe_job(job)
            if observation.get('state') == 'running':
                evidence = json.loads(job['evidence_json'] or '{}')
                evidence['progress'] = observation.get('progress')
                with self.service.connect() as db:
                    db.execute('UPDATE download_jobs SET evidence_json=? WHERE id=?', (encode(evidence), job['id']))
                return
            if observation.get('state') == 'failed' and getattr(self.worker, 'shared_staging', False):
                self._safe_failure(job, job['attempt_id'], 'Tidarr reported a failed download; staged files were preserved')
                return
            if observation.get('state') not in ('complete', 'failed') or observation.get('writer_complete') is not True:
                self._hold(job, 'Writer completion is not proven')
                return
            original = Path(observation['workspace'])
            if original.is_symlink() or Path(self.worker.workspace).is_symlink():
                raise ValueError('Unsafe workspace root')
            workspace = original.resolve()
            allowed = Path(self.worker.workspace).resolve()
            if workspace != allowed and not (getattr(self.worker, 'shared_staging', False) and workspace.is_relative_to(allowed)):
                raise ValueError('Unexpected worker workspace')
            storage_config = json.loads(job['evidence_json'])['storage_config']
            if not getattr(self.worker, 'shared_staging', False) and storage_usage([workspace]) > storage_config['max_attempt_bytes']:
                raise ValueError('Worker attempt exceeded its reserved allowance')
            if not list(workspace.iterdir()):
                acknowledge_empty=getattr(self.worker,'acknowledge_empty',None)
                if acknowledge_empty is not None:
                    acknowledge_empty(job['worker_job_id'])
                elif getattr(self.worker,'local_test_worker',False) is not True:
                    raise ValueError('Empty worker output acknowledgement is not proven')
                self._safe_failure(job, job['attempt_id'], 'Worker failed with a proven stopped, empty workspace')
                return
            plan = self.planning.plan(job['run_id'])
            album = next((a for a in plan['albums'] if a['album_id'] == job['album_id']))
            with self.service.connect() as db:
                payload=json.loads(db.execute('SELECT payload_json FROM download_authorizations WHERE id=?',(job['authorization_id'],)).fetchone()[0])
                confirmation=self.planning.job_confirmation(db,job)
            if not payload.get('retry_of') and (confirmation['id'] != job['confirmation_id'] or album['confirmation_stale']):
                raise ValueError('Confirmation changed')
            from .capture import digest
            for entry in payload.get('protected_files',[]):
                path=Path(entry['path'])
                if not path.is_file() or path.is_symlink() or digest(path)!=entry['sha256']:
                    raise ValueError('Retained staged files changed during retry')
            expected = {str(t['id']): t for t in confirmation['tidal']['tracks'] if not payload.get('track_ids') or t['id'] in payload['track_ids']}
            entries = observation.get('tracks', [])
            mapping = {}
            for entry in entries:
                identity = entry.get('provider_track_id')
                if identity is None:
                    matches = [track for track in expected.values()
                               if track['disc'] == entry.get('disc_number')
                               and track['number'] == entry.get('track_number')
                               and track.get('title', '').casefold().strip() == str(entry.get('title', '')).casefold().strip()]
                    if len(matches) != 1:
                        raise ValueError('Staged track cannot be matched to confirmed edition')
                    identity = matches[0]['id']
                mapping[entry['relative_path']] = str(identity)
            if len(mapping) != len(entries) or len(set(mapping.values())) != len(entries) or (not set(mapping.values()).issubset(expected)):
                raise ValueError('Track coverage is not proven')
            with self.service.connect() as db:
                changed = db.execute("UPDATE download_jobs SET state='verifying' WHERE id=? AND state='downloading'", (job['id'],)).rowcount
                if changed != 1:
                    return
            from .capture import observe_workspace
            capture = observe_workspace if getattr(self.worker, 'shared_staging', False) else capture_workspace
            artifact = capture(workspace, self.service.artifact_root, job['attempt_id'], writer_complete=True, budget_roots=self._roots(storage_config))
            if not set(mapping).issubset({e['path'] for e in artifact['manifest']['files']}):
                raise ValueError('Unexpected output files')
            files = {f['id']: f for f in confirmation['library']['files']}
            from .track_matching import alignment
            evidence, pairs = alignment(confirmation['library'], confirmation['tidal'])
            originals = {r['id']: l for l, r in pairs if r}
            aligned = evidence['identity'] == 'matched' and not evidence['missing']
            tracks = []
            for entry in artifact['manifest']['files']:
                if entry['path'] not in mapping:
                    continue
                t = expected[mapping[entry['path']]]
                delivered = measure_file((workspace if getattr(self.worker, 'shared_staging', False) else Path(artifact['path']) / 'audio') / entry['path'])
                policy_evidence = observation.get('policy_evidence', {})
                delivered['atmos'] = False if policy_evidence.get('no_atmos') is True and policy_evidence.get('stereo') is True and (delivered.get('channels') == 2) else delivered.get('atmos')
                delivered['fallback'] = 'lower_than_catalog_hires' if confirmation['tidal'].get('catalog_quality') == 'HI_RES_LOSSLESS' and delivered.get('bits') == 16 and (delivered.get('sample_rate_hz') == 44100) else 'unknown'
                original = originals[t['id']]
                bonus = original is None and aligned
                baseline = files.get((original or {}).get('file_id'), {})
                track_report = evaluate_track(baseline, delivered, bonus=bonus,
                                              edition_confirmed=aligned and confirmation['decision'] == 'confirmed')
                track_report.update(title=t.get('title'), disc=t['disc'], number=t['number'], relative_path=entry['path'],
                                    version=t.get('version'), library_track_id=(original or {}).get('id'), bonus=bonus)
                tracks.append(track_report)
            coverage_complete = set(mapping.values()) == set(expected)
            report = evaluate_album(tracks, complete=coverage_complete)
            report['alignment'] = evidence
            if evidence['alternate'] and (payload.get('track_ids') or not coverage_complete):
                report['outcome'] = 'review_required'
                report['reasons'].append('alternate_release_incomplete')
            report.update(observed_paths=list(mapping), simulation=False, requested_quality='MAX', requested_channels=2, catalog_quality=confirmation['tidal'].get('catalog_quality'), artifact_id=artifact['manifest']['artifact_id'])
            if observation['state'] == 'failed':
                report['outcome'] = 'review_required'
                report.setdefault('reasons', []).append('worker_reported_failure')
            with self.service.connect() as db:
                aid = artifact['manifest']['artifact_id']
                db.execute('INSERT INTO artifacts VALUES(?,?,?,?,?,?)', (aid, job['attempt_id'], aid, artifact['manifest_hash'], 'sealed', now()))
                for e in artifact['manifest']['files']:
                    db.execute('INSERT INTO artifact_files VALUES(?,?,?,?)', (aid, e['path'], e['size_bytes'], e['sha256']))
                db.execute('INSERT INTO verification_runs VALUES(?,?,?,?,?,?)', (str(uuid.uuid4()), aid, encode(confirmation['library']), 'download-1', encode(report), now()))
                db.execute("UPDATE acquisition_attempts SET state='captured' WHERE id=?", (job['attempt_id'],))
                if not getattr(self.worker, 'shared_staging', False):
                    db.execute('INSERT INTO external_operations VALUES(?,?,?,?,?)', (str(uuid.uuid4()), job['attempt_id'], 'cleanup_workspace', 'prepared', now()))
            acknowledge = getattr(self.worker, 'acknowledge', None)
            if acknowledge is not None:
                acknowledge(job['worker_job_id'], artifact)
            elif not getattr(self.worker, 'shared_staging', False) and getattr(self.worker, 'local_test_worker', False) is not True:
                raise ValueError('Worker does not provide durable acknowledgement')
            if not getattr(self.worker, 'shared_staging', False):
                cleanup_workspace(workspace, artifact, writer_complete=True, durable_recorded=True)
            with self.service.connect() as db:
                db.execute("UPDATE external_operations SET state='succeeded' WHERE attempt_id=? AND kind='cleanup_workspace'", (job['attempt_id'],))
                db.execute('DELETE FROM workflow_claims WHERE attempt_id=?', (job['attempt_id'],))
                db.execute("UPDATE storage_reservations SET state='released' WHERE attempt_id=?", (job['attempt_id'],))
                db.execute('UPDATE download_jobs SET state=?,reason=?,evidence_json=? WHERE id=?', ('held' if observation['state'] == 'failed' or not coverage_complete else 'complete', 'Tidarr failed or returned incomplete album' if observation['state'] == 'failed' or not coverage_complete else '', encode(report), job['id']))
                db.execute("UPDATE run_albums SET state='review_required',report_json=? WHERE run_id=? AND album_id=?", (encode(report), job['run_id'], job['album_id']))
                if not db.execute("SELECT 1 FROM download_jobs WHERE authorization_id=? AND state NOT IN('complete','held')", (job['authorization_id'],)).fetchone():
                    db.execute("UPDATE download_authorizations SET state='complete' WHERE id=?", (job['authorization_id'],))
        except Exception:
            self._hold(job, 'Download verification or storage requires reconciliation')

    def _safe_failure(self, job, attempt_id, reason):
        with self.service.connect() as db:
            db.execute("UPDATE download_jobs SET state='held',reason=? WHERE id=?", (reason, job['id']))
            db.execute("UPDATE acquisition_attempts SET state='failed' WHERE id=?", (attempt_id,))
            db.execute('DELETE FROM workflow_claims WHERE attempt_id=?', (attempt_id,))
            db.execute("UPDATE storage_reservations SET state='released' WHERE attempt_id=?", (attempt_id,))
            if not db.execute("SELECT 1 FROM download_jobs WHERE authorization_id=? AND state='queued'", (job['authorization_id'],)).fetchone():
                db.execute("UPDATE download_authorizations SET state='complete' WHERE id=?", (job['authorization_id'],))

def _serialized(method):

    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            from contextlib import nullcontext
            gate = getattr(getattr(self, 'imports', None), '_lock', None) if method.__name__ == 'retry_missing' else None
            with gate if gate is not None else nullcontext():
                return method(self, *args, **kwargs)
    return wrapped
for _name in ('step', 'poll', 'reconcile', 'retry_missing'):
    setattr(AcquisitionService, _name, _serialized(getattr(AcquisitionService, _name)))
