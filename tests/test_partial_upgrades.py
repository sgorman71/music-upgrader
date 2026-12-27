"""Track-scoped decisions preserve missing/failed library and staged files."""
import copy
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_imports as fixtures
from music_upgrader.acquisition import AcquisitionService
from music_upgrader.capture import digest
from music_upgrader.imports import ImportReviewRequired
from music_upgrader.planning import PlanningError, encode
from music_upgrader.web import create_app
from music_upgrader.worker import TidarrWorker
from werkzeug.security import generate_password_hash


class PartialUpgradeTests(unittest.TestCase):
    def setUp(self):
        fixtures.WorkflowTests.setUp(self)
        library = self.planning.metadata.library_snapshot(1)
        library.update(track_count=3, file_count=3)
        library['tracks'] += [dict(library['tracks'][0], id=100+n, number=1+n, file_id=200+n,
                                  title='Missing track' if n==1 else 'Failed track') for n in (1,2)]
        library['files'] += [dict(library['files'][0],id=200+n) for n in (1,2)]
        tidal = self.planning.metadata.tidal_snapshot(11)
        tidal.update(track_count=3)
        tidal['tracks'] += [dict(tidal['tracks'][0], id=1100+n, number=1+n,
                                 title='Missing track' if n==1 else 'Failed track') for n in (1,2)]
        self.planning.metadata.library_snapshot=lambda aid,refresh=False:copy.deepcopy(library)
        self.planning.metadata.tidal_snapshot=lambda tid,refresh=False:copy.deepcopy(tidal)
        self.bad=self.album/'bad.flac'
        self.bad.write_bytes(b'failed-audio')
        self.bad_entry={'path':'bad.flac','size_bytes':self.bad.stat().st_size,'sha256':digest(self.bad)}
        manifest=self.service.artifact_root/self.artifact/'manifest.json'
        data=json.loads(manifest.read_text());data['files'].append(self.bad_entry)
        for entry in data['files']:
            entry['sha256']=digest(self.album/entry['path'])
        manifest.write_text(encode(data))
        with self.service.connect() as db:
            for source, observation in (('lidarr',library),('tidal',tidal)):
                db.execute('UPDATE review_snapshots SET canonical_json=? WHERE source=?',(encode(observation),source))
            row=db.execute('SELECT evidence_json FROM download_jobs WHERE id=?',(self.job,)).fetchone()
            report=json.loads(row[0]);report.update(outcome='review_required',reasons=['coverage_incomplete','track_review_required'])
            good=report['tracks'][0]
            good.update(disc=1,number=1,title='Track',relative_path='one.flac',outcome='eligible',reasons=[])
            good['delivered'].update(atmos=False,decode_status='complete')
            report['tracks'].append(dict(copy.deepcopy(good),number=3,title='Failed track',relative_path='bad.flac',outcome='review_required',reasons=['decode_not_complete']))
            report['tracks'][1]['delivered']['decode_status']='failed'
            db.execute('UPDATE download_jobs SET evidence_json=?,state=? WHERE id=?',(encode(report),'held',self.job))
        self.client.tracks=lambda aid:[{'id':100,'trackFileId':99},{'id':101,'trackFileId':201},{'id':102,'trackFileId':202}]
        original_files=self.client.files
        self.client.files=lambda aid:original_files(aid)+[{'id':201,'path':'/data/Music/missing.flac','mediaInfo':{}},{'id':202,'path':'/data/Music/failed.flac','mediaInfo':{}}]

    def acquisition(self, worker=None):
        return AcquisitionService(self.service,self.planning,worker)

    def test_existing_report_lists_missing_and_failed_tracks(self):
        report=self.acquisition().status(self.plan['id'])['jobs'][0]['report']
        self.assertEqual([t['state'] for t in report['track_choices']],['verified','missing','failed verification'])
        self.assertEqual(report['missing_tracks'][0]['title'],'Missing track')
        self.assertEqual(report['importable_count'],1)

    def test_partial_import_only_submits_good_file_and_preserves_other_files(self):
        with self.assertRaises(PlanningError):self.imports.accept(self.job)
        self.imports.accept(self.job,partial=True)
        self.assertEqual([f['trackIds'] for f in self.client.submitted],[[100]])
        self.assertTrue(self.client.submitted[0]['disableReleaseSwitching'])
        self.assertTrue(self.audio.exists())
        self.imports.poll()
        self.assertEqual(self.imports.status(self.job)['state'],'imported')
        self.assertFalse(self.audio.exists())
        self.assertTrue(self.bad.exists())
        self.assertTrue(self.preserved.exists())
        self.assertEqual(self.client.tracks(1)[1]['trackFileId'],201)

    def test_keep_is_durable_idempotent_and_does_not_prevent_later_import(self):
        result=self.imports.keep(self.job)
        self.assertEqual(self.imports.keep(self.job),result)
        self.assertIsNone(self.imports.status(self.job))
        self.assertTrue(self.audio.exists());self.assertTrue(self.bad.exists())
        self.assertEqual(self.client.calls,0)
        self.assertEqual(self.acquisition().status(self.plan['id'])['jobs'][0]['report']['kept_at'],result['kept_at'])
        self.imports.accept(self.job,partial=True)
        self.assertEqual(self.client.calls,1)

    def test_changed_files_and_unproven_worker_failure_cannot_import(self):
        self.audio.write_bytes(b'changed')
        with self.assertRaises(PlanningError):self.imports.accept(self.job,partial=True)
        self.assertEqual(self.client.calls,0)

    def test_partial_review_only_offers_verified_target_tracks(self):
        original=self.client.discover
        def discover(folder):
            data=original(folder);data[0]['tracks']=[];return data
        self.client.discover=discover
        with self.assertRaises(ImportReviewRequired):self.imports.accept(self.job,partial=True)
        review=self.imports.review(self.job,partial=True)
        self.assertTrue(review['can_review'])
        self.assertEqual([t['id'] for t in review['tracks']],[100])
        mapping=[{'path':review['rows'][0]['path'],'track_id':101}]
        with self.assertRaises(PlanningError):self.imports.accept(self.job,mapping,review['token'],partial=True)
        mapping[0]['track_id']=100
        self.imports.accept(self.job,mapping,review['token'],partial=True)
        self.assertEqual(self.client.calls,1)

    def test_unexpected_change_to_untouched_library_track_prevents_success_and_cleanup(self):
        self.imports.accept(self.job,partial=True)
        self.client.tracks=lambda aid:[{'id':100,'trackFileId':99},{'id':101,'trackFileId':999},{'id':102,'trackFileId':202}]
        self.imports.poll()
        self.assertEqual(self.imports.status(self.job)['state'],'failed')
        self.assertTrue(self.audio.exists());self.assertTrue(self.bad.exists())

    def retry_worker(self):
        calls=[]
        worker=SimpleNamespace(workspace=self.staging,shared_staging=True,
                               readiness=lambda:{'ready':True,'budget_roots':[str(self.staging)]},
                               submit_retry=lambda payload:calls.append(payload) or {'id':payload['attempt_id']},
                               observe_retry=lambda *args:{'state':'running','writer_complete':False})
        return worker,calls

    def test_retry_only_missing_tracks_survives_restart_and_double_click(self):
        worker,calls=self.retry_worker();a=self.acquisition(worker)
        a.imports=self.imports
        a.retry_missing(self.plan['id'],self.job,'retry-once')
        a.retry_missing(self.plan['id'],self.job,'retry-once')
        with self.assertRaises(PlanningError):a.retry_missing(self.plan['id'],self.job,'another-click')
        with self.assertRaises(PlanningError):self.imports.accept(self.job,partial=True)
        a=self.acquisition(worker);a.step()
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0]['track_ids'],[1101])
        self.assertTrue(self.audio.exists());self.assertTrue(self.bad.exists())
        a.step();self.assertEqual(len(calls),1)

    def test_retry_after_partial_import_uses_new_baseline_and_does_not_request_good_tracks(self):
        self.imports.accept(self.job,partial=True);self.imports.poll()
        updated=self.planning.metadata.library_snapshot(1)
        updated['tracks'][0]['file_id']=99
        updated['files'][0].update(id=99,bits=24)
        self.planning.metadata.library_snapshot=lambda aid,refresh=False:copy.deepcopy(updated)
        worker,calls=self.retry_worker();a=self.acquisition(worker)
        a.retry_missing(self.plan['id'],self.job,'after-import');a.step()
        self.assertEqual(calls[0]['track_ids'],[1101])
        self.assertEqual(calls[0]['confirmation']['library']['files'][0]['bits'],24)
        self.assertTrue(self.bad.exists())

    def test_uncertain_retry_submission_is_held_and_never_repeated(self):
        worker,calls=self.retry_worker()
        def uncertain(payload):
            calls.append(payload);raise TimeoutError()
        worker.submit_retry=uncertain
        a=self.acquisition(worker);a.retry_missing(self.plan['id'],self.job,'retry')
        a.step();a.step()
        self.assertEqual(len(calls),1)
        self.assertEqual(a.status(self.plan['id'])['jobs'][-1]['state'],'needs_reconciliation')
        restarted=self.acquisition(worker);restarted.step()
        self.assertEqual(len(calls),1)
        self.assertTrue(self.audio.exists())

    def test_worker_failure_cannot_be_overridden_by_partial_acceptance(self):
        with self.service.connect() as db:
            report=json.loads(db.execute('SELECT evidence_json FROM download_jobs WHERE id=?',(self.job,)).fetchone()[0])
            report['reasons'].append('worker_reported_failure')
            db.execute('UPDATE download_jobs SET evidence_json=? WHERE id=?',(encode(report),self.job))
        with self.assertRaises(PlanningError):self.imports.accept(self.job,partial=True)
        self.assertEqual(self.client.calls,0)

    def test_retry_result_only_owns_new_missing_file(self):
        worker,calls=self.retry_worker();a=self.acquisition(worker)
        a.retry_missing(self.plan['id'],self.job,'retry');a.step()
        retry_file=self.album/'two.flac';retry_file.write_bytes(b'retry-audio')
        worker.observe_retry=lambda *args:{'state':'complete','writer_complete':True,'workspace':str(self.album),
                                          'tracks':[{'relative_path':'two.flac','provider_track_id':1101}]}
        delivered={'codec':'flac','bits':24,'sample_rate_hz':44100,'channels':2,'atmos':False,'decode_status':'complete'}
        with patch('music_upgrader.policy.measure_file',return_value=delivered):a.step()
        jobs=a.status(self.plan['id'])['jobs'];retry=jobs[-1]
        self.assertEqual(retry['report']['outcome'],'eligible')
        self.assertEqual([t['number'] for t in retry['report']['tracks']],[2])
        self.assertEqual(retry['report']['observed_paths'],['two.flac'])
        self.imports.reject(retry['id'])
        self.assertFalse(retry_file.exists())
        self.assertTrue(self.audio.exists());self.assertTrue(self.bad.exists())

    def test_changed_retained_file_holds_retry_without_import_or_cleanup(self):
        worker,calls=self.retry_worker();a=self.acquisition(worker)
        a.retry_missing(self.plan['id'],self.job,'retry');a.step()
        self.audio.write_bytes(b'changed-by-another-writer')
        worker.observe_retry=lambda *args:{'state':'complete','writer_complete':True,'workspace':str(self.album),'tracks':[]}
        a.step()
        self.assertEqual(a.status(self.plan['id'])['jobs'][-1]['state'],'needs_reconciliation')
        self.assertTrue(self.audio.exists());self.assertTrue(self.bad.exists())

    def test_ui_and_api_expose_partial_keep_retry_and_missing_track(self):
        a=self.acquisition()
        app=create_app(self.service,'session',generate_password_hash('password'),'token',metadata=self.planning.metadata,acquisition=a,imports=self.imports)
        client=app.test_client();headers={'Authorization':'Bearer token'}
        path='/plans/'+self.plan['id']
        page=client.get(path,headers=headers).text
        for text in ('Missing tracks:','Missing track','Import 1 verified upgrade','Keep staged files for later','Retry missing tracks'):
            self.assertIn(text,page)
        api='/api/v1'+path+'/downloads/'+self.job
        self.assertEqual(client.post(api+'/keep',json={},headers=headers).status_code,200)
        self.assertEqual(client.get(api+'/review-partial',headers=headers).status_code,200)
        self.assertEqual(client.post(api+'/accept-partial',json={},headers=headers).status_code,200)
        self.assertEqual(client.post(api+'/accept-partial',json={},headers=headers).status_code,200)
        self.assertEqual(self.client.calls,1)
        self.assertEqual(client.post('/api/v1/plans/wrong/downloads/'+self.job+'/keep',json={},headers=headers).status_code,404)
        self.assertEqual(client.post(path+'/downloads/'+self.job+'/keep',data={}).status_code,302)
        client.get('/login')
        client.post('/login',data={'csrf':client.get_cookie('mu_login').value,'password':'password'})
        self.assertEqual(client.post(path+'/downloads/'+self.job+'/keep',data={}).status_code,403)

    def test_lossless_block_and_compilation_artist_difference_are_plain_language(self):
        original=self.planning.metadata.tidal_snapshot
        def lossy(tid,refresh=False):
            data=original(tid,refresh);data['catalog_quality']='HIGH';data['artist']='Various Artists - High Times';return data
        self.planning.metadata.tidal_snapshot=lossy
        client=create_app(self.service,'session',generate_password_hash('password'),'token',metadata=self.planning.metadata).test_client()
        page=client.get('/plans/'+self.plan['id']+'/albums/1/editions/11',headers={'Authorization':'Bearer token'}).text
        self.assertIn('No Tidal Lossless Version Available for This Edition',page)
        self.assertIn('so you cannot approve this edition',page)
        self.assertIn('Artist names differ. Your library:',page)
        self.assertIn('Various Artists - High Times',page)


class RetryTransportTests(unittest.TestCase):
    def test_retry_uses_track_urls_and_stable_queue_ids(self):
        from test_tidarr_worker import Response
        calls=[]
        worker=TidarrWorker('http://nas','/tmp',transport=lambda request,timeout:calls.append(request) or Response(b'Created'))
        worker.submit_retry({'attempt_id':'retry-id','track_ids':[2],
                             'confirmation':{'tidal':{'artist':'Artist','tracks':[{'id':1,'title':'Existing'},{'id':2,'title':'Missing'}]}}})
        items=[json.loads(call.data)['item'] for call in calls]
        self.assertEqual(len(items),1)
        self.assertEqual((items[0]['id'],items[0]['type'],items[0]['url']),('retry-id-2','track','track/2'))
        self.assertEqual(items[0]['quality'],'max');self.assertEqual(items[0]['atmosFilter'],'none')

    def test_partial_group_submission_error_is_never_silently_retried(self):
        from test_tidarr_worker import Response
        calls=[]
        def transport(request,timeout):
            calls.append(request)
            if len(calls)==2:raise TimeoutError()
            return Response(b'Created')
        worker=TidarrWorker('http://nas','/tmp',transport=transport)
        with self.assertRaises(ValueError):
            worker.submit_retry({'attempt_id':'retry-id','track_ids':[1,2],
                                 'confirmation':{'tidal':{'artist':'Artist','tracks':[{'id':1,'title':'One'},{'id':2,'title':'Two'}]}}})
        self.assertEqual(len(calls),2)
