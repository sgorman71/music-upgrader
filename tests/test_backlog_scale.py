"""A full backlog group can be previewed/resolved through ordinary HTML forms."""
import json
import unittest

from werkzeug.security import generate_password_hash

from test_backlog import BacklogFixture
from music_upgrader.web import create_app


class BacklogScaleTests(BacklogFixture, unittest.TestCase):
    def test_full_group_form_submission_and_undo_preserve_lookup_eligibility(self):
        self.setUp_group(1535)
        client = create_app(self.service, 'fixture-session', generate_password_hash('fixture-password'),
                            'fixture-token', self.metadata, automation=self.auto).test_client()
        client.get('/login')
        client.post('/login', data={'csrf': client.get_cookie('mu_login').value, 'password': 'fixture-password'})
        csrf = client.get('/api/v1/session').json['csrf']
        prefix = '/candidates/' + self.scan_id + '/backlog'
        response = client.post(prefix + '/preview', data={'scope': 'all', 'csrf': csrf})
        self.assertEqual(response.status_code, 200)
        with self.service.connect() as db:
            token = db.execute('SELECT token FROM backlog_previews ORDER BY rowid DESC LIMIT 1').fetchone()[0]
        response = client.post(prefix + '/resolve', data={'csrf': csrf, 'token': token,
                               'decision': 'recommended', 'album_ids': list(range(1, 1536))})
        self.assertEqual(response.status_code, 302)
        with self.service.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM backlog_resolutions').fetchone()[0], 1535)
            self.assertEqual(db.execute("SELECT count(*) FROM discovery_items WHERE state='needs_review'").fetchone()[0], 1535)
            self.assertEqual(db.execute('SELECT count(*) FROM runs').fetchone()[0], 0)
            batch = db.execute('SELECT id FROM backlog_batches').fetchone()[0]
        response = client.post(prefix + '/undo', data={'csrf': csrf, 'batch_id': batch})
        self.assertEqual(response.status_code, 302)
        scan = self.auto.scan(self.scan_id)
        self.assertEqual(scan['triage_counts']['resolved'], 0)
        self.assertEqual(scan['triage_counts']['no_proven_upgrade'], 1535)

    def setUp_group(self, count):
        observation = self.seed(1)
        rows = []
        for aid in range(2, count + 1):
            data = json.loads(json.dumps(observation))
            data['library'].update(id=aid, title=f'Album {aid}', artist=f'Artist {aid}')
            data.update(title=f'Album {aid}', artist=f'Artist {aid}')
            rows.append((self.scan_id, aid, 'needs_review', json.dumps(data)))
        with self.service.connect() as db:
            db.executemany('INSERT INTO discovery_items(scan_id,album_id,state,result_json) VALUES(?,?,?,?)', rows)
