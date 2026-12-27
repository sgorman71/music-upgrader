"""Backlog grouping and reversible bulk decisions use saved evidence only."""
import re
import unittest

from test_backlog import BacklogFixture
from music_upgrader.web import create_app
from werkzeug.security import generate_password_hash


class BacklogUiTests(BacklogFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        for aid, kind in ((1,'no_proven'),(2,'no_match'),(3,'failed'),(4,'choice')):
            self.seed(aid, kind)
        self.metadata.library_snapshot = lambda *a, **k: self.fail('Backlog actions must not fetch source metadata')
        self.metadata.tidal_snapshot = lambda *a, **k: self.fail('Backlog actions must not fetch catalog metadata')
        self.metadata.search_editions = lambda *a, **k: self.fail('Backlog actions must not search the catalog')
        self.client = create_app(self.service, 'fixture-session', generate_password_hash('fixture-password'),
                                 'fixture-token', self.metadata, automation=self.auto).test_client()
        self.auth = {'Authorization':'Bearer fixture-token'}
        self.api = '/api/v1/candidates/scans/' + self.scan_id + '/backlog'
        self.path = '/candidates/' + self.scan_id + '/backlog'

    def test_api_preview_then_selective_resolve_and_undo_without_plans_or_external_calls(self):
        preview = self.client.post(self.api+'/preview', json={'album_ids':[1,2]}, headers=self.auth)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual({i['album_id'] for i in preview.json['items']}, {1,2})
        self.assertNotEqual(self.item(1)['triage_bucket'], 'resolved')
        result = self.client.post(self.api+'/resolve', json={'token':preview.json['token'],'album_ids':[1]}, headers=self.auth)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json['resolved_count'], 1)
        self.assertEqual(self.item(1)['triage_bucket'], 'resolved')
        self.assertEqual(self.item(2)['triage_bucket'], 'no_match')
        page = self.client.get('/candidates?scan_id='+self.scan_id+'&show=resolved', headers=self.auth).text
        self.assertIn('Artist 1', page)
        self.assertIn('Scheduled lookups continue', page)
        self.assertIn('Undo', page)
        undone = self.client.post(self.api+'/undo', json={'batch_id':result.json['batch_id']}, headers=self.auth)
        self.assertEqual(undone.status_code, 200)
        self.assertEqual(undone.json['undone_count'], 1)
        self.assertEqual(self.item(1)['triage_bucket'], 'no_proven_upgrade')
        with self.service.connect() as db:
            for table in ('runs','download_jobs','import_decisions'):
                self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0], 0)

    def test_form_preview_clearly_separates_waiting_and_recommendations(self):
        page = self.client.post(self.path+'/preview', data={'scope':'all'}, headers=self.auth).text
        for phrase in ('Organize backlog','Every album stays eligible for scheduled lookups',
                       'Resolve selected with recommendations','Keep current files for selected albums',
                       'does not prove no better version exists','Waiting checks cannot be resolved as a finding'):
            self.assertIn(phrase, page)
        waiting = re.search(r'<input[^>]*value="3"[^>]*>', page)
        self.assertIsNotNone(waiting)
        self.assertIn('disabled', waiting.group())
        self.assertNotIn('checked', waiting.group())
        self.assertNotIn('permanently exclude albums</button>', page)

    def test_authentication_csrf_and_api_field_allowlists(self):
        self.assertEqual(self.client.post(self.api+'/preview', json={}).status_code, 401)
        self.assertEqual(self.client.post(self.path+'/preview', data={'scope':'all'}).status_code, 302)
        self.assertEqual(self.client.post(self.api+'/preview', json={'download':True}, headers=self.auth).status_code, 400)
        self.client.get('/login')
        token = self.client.get_cookie('mu_login').value
        self.client.post('/login', data={'csrf':token,'password':'fixture-password'})
        self.assertEqual(self.client.post(self.path+'/preview', data={'scope':'all'}).status_code, 403)
        csrf = self.client.get('/api/v1/session').json['csrf']
        result = self.client.post(self.path+'/preview', data={'scope':'all','csrf':csrf})
        self.assertEqual(result.status_code, 200)
        self.assertIn('Nothing has been resolved yet', result.text)

    def test_stale_or_cross_scan_preview_cannot_resolve_other_albums(self):
        preview = self.client.post(self.api+'/preview', json={'album_ids':[1]}, headers=self.auth).json
        self.assertEqual(self.client.post(self.api+'/resolve', json={'token':preview['token'],'album_ids':[2]}, headers=self.auth).status_code, 409)
        self.update(1, lambda d: d['library']['files'][0].update(bits=24))
        self.assertEqual(self.client.post(self.api+'/resolve', json={'token':preview['token'],'album_ids':[1]}, headers=self.auth).status_code, 409)
        self.assertEqual(self.client.post(self.api+'/resolve', json={'token':preview['token'],'album_ids':[1],'exclude_forever':True}, headers=self.auth).status_code, 400)
        self.assertNotEqual(self.item(1)['triage_bucket'], 'resolved')

    def test_views_keep_system_work_and_no_upgrade_groups_out_of_human_choices(self):
        root = '/candidates?scan_id='+self.scan_id
        review = self.client.get(root+'&show=review', headers=self.auth).text
        self.assertIn('Artist 4', review)
        self.assertNotIn('Artist 1', review)
        self.assertNotIn('Artist 2', review)
        self.assertNotIn('Artist 3', review)
        backlog = self.client.get(root+'&show=backlog', headers=self.auth).text
        self.assertIn('Artist 1', backlog);self.assertIn('Artist 2', backlog)
        self.assertNotIn('Artist 3', backlog);self.assertNotIn('Artist 4', backlog)
        waiting = self.client.get(root+'&show=waiting', headers=self.auth).text
        self.assertIn('Artist 3', waiting)
        self.assertNotIn('Artist 1', waiting)
