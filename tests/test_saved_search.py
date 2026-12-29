"""The search surface should work with no metadata provider available."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from music_upgrader.web import create_app
from music_upgrader.workflow import Service


class SavedSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = Service(Path(tmp.name) / 'db.sqlite')
        self.client = create_app(self.service, 'session', 'unused', 'fixture').test_client()
        self.headers = {'Authorization': 'Bearer fixture'}

    def test_local_results_and_detail_link(self):
        self.assertEqual(self.client.get('/find').location, '/login')
        self.assertIn('No saved library', self.client.get('/find', headers=self.headers).text)
        with self.service.connect() as db:
            db.execute("INSERT INTO discovery_scans(id,state,created_at) VALUES('scan','complete',1)")
            db.execute("INSERT INTO discovery_items(scan_id,album_id) VALUES('scan',2)")
            for n in range(28):
                summary = json.dumps(dict(title=f'Night <Sky> {n}', artist='Écho & Co'))
                db.execute('INSERT INTO lidarr_albums(album_id,artist_id,summary_json,available) VALUES(?,?,?,?)',
                           (n+1, 7, summary, n != 0))
        response = self.client.get('/find', query_string={'q':'éCHO Sky'}, headers=self.headers)
        self.assertIn('27 albums', response.text)
        self.assertIn('Night &lt;Sky&gt;', response.text)
        self.assertNotIn('Night <Sky>', response.text)
        self.assertIn('/candidates/scan/albums/2?from=find', response.text)
        self.assertEqual(response.text.count('Select in library'), 25)
        last = self.client.get('/find?q=Sky&page=2', headers=self.headers)
        self.assertEqual(last.text.count('Select in library'), 2)
        self.assertIn('No saved matches', self.client.get('/find?q=Missing', headers=self.headers).text)
