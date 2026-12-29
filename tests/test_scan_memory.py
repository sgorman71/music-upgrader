"""Guard the production-size album scan against duplicate projections and copies."""
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_backlog import BacklogFixture
from music_upgrader.web import create_app


class ScanMemoryTests(BacklogFixture, unittest.TestCase):
    headers = {'Authorization': 'Bearer fixture-cli'}

    def setUp(self):
        super().setUp()
        self.app = create_app(self.service, 'fixture', 'fixture-hash', 'fixture-cli',
                              self.metadata, automation=self.auto)
        self.client = self.app.test_client()

    def test_one_snapshot_for_each_view_and_exact_json(self):
        self.seed(1, 'choice')
        self.seed(2, 'no_proven')
        self.update(2, lambda item: item.update(title='Café "Deluxe" 🎧'))
        with patch.object(self.auto, 'scan', wraps=self.auto.scan) as project:
            for path in ('/candidates', '/api/v1/candidates/scans',
                         '/api/v1/candidates/scans/' + self.scan_id):
                with self.subTest(path=path):
                    project.reset_mock()
                    response = self.client.get(path + '?sort=album&direction=desc', headers=self.headers)
                    self.assertEqual(response.status_code, 200)
                    project.assert_called_once_with(self.scan_id)
                    if path.startswith('/api/'):
                        expected = self.auto.view_scan(self.scan_id, sort='album', direction='desc')
                        self.assertEqual(response.data, self.app.json.response(expected).data)
        empty = self.client.get('/api/v1/candidates/scans?bits=24', headers=self.headers)
        self.assertEqual(empty.json['items'], [])

    def test_worker_checks_scan_existence_without_loading_evidence(self):
        self.auto.lidarr_sync = object()
        with patch.object(self.auto, 'scan', side_effect=AssertionError('unexpected hydration')), \
             patch.object(self.auto, 'cooldown_seconds', return_value=60):
            self.auto.tick()
        baseline = {'succeeded_at': 1, 'content_hash': 'same'}
        token = self.auto._baseline_token(baseline, 'a' * 50000)
        self.assertEqual(len(token[-1]), 32)
        self.assertNotEqual(token, self.auto._baseline_token(baseline, 'a' * 49999 + 'b'))

    @unittest.skipUnless(sys.platform in ('darwin', 'linux'), 'Requires peak RSS from getrusage')
    def test_large_scan_memory(self):
        # Fresh interpreter so earlier tests cannot contaminate the peak.
        peak = int(subprocess.check_output([sys.executable, __file__], timeout=90))
        self.assertLess(peak, 512 * 1024 * 1024)

    def measure(self):
        import resource
        from concurrent.futures import ThreadPoolExecutor
        item = self.seed(1, 'choice')
        tracks = [dict(number=i, duration=202, title=f'Track {i}', artist='Artist', id=100+i)
                  for i in range(1, 14)]
        item['library']['files'] = [dict(item['library']['files'][0], id=i) for i in range(13)]
        item['library_evidence'] = dict(item['library'], tracks=tracks)
        item['catalog_evidence'] = dict(tracks=tracks, id=101)
        item['matching_diagnostics']['candidates'] = [
            dict(id=i, title='Album (Remastered)', artist='Artist', matched=13, missing=0,
                 extra=2, identity='matched', reasons=['Additional tracks']) for i in range(24)]
        evidence = json.dumps(item, separators=(',', ':'))
        with self.service.connect() as db:
            db.executemany("INSERT INTO discovery_items(scan_id,album_id,state,result_json) "
                           "VALUES(?,?,'needs_review',?)",
                           ((self.scan_id, i, evidence) for i in range(2, 1787)))
        def read(path):
            with self.app.test_client().get(path, headers=self.headers) as response:
                self.assertEqual(response.status_code, 200)
                size = sum(map(len, response.response))
                if path.startswith('/api/'):
                    self.assertGreater(size, 14_000_000)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(read, ('/upgrades', '/status', '/candidates', '/api/v1/candidates/scans')))
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return rss if sys.platform == 'darwin' else rss * 1024


if __name__ == '__main__':
    fixture = ScanMemoryTests()
    try:
        fixture.setUp()
        print(fixture.measure())
    finally:
        fixture.doCleanups()
