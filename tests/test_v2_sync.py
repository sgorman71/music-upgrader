"""Read-only scheduler tests. Every HTTP response is generated in memory."""
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from urllib.parse import urlsplit

from music_upgrader.adapters import LidarrClient, TidarrCatalogClient
from music_upgrader.offline_store import EvidenceStore
from music_upgrader.v2_sync import DAY, HOUR, Scheduler, SyncConfig, set_paused, status


def fixtures(bits=16):
    record = dict(id=1, artistId=2, artist={'artistName': 'Band'}, title='Record',
                  statistics={'trackCount': 1, 'trackFileCount': 1, 'sizeOnDisk': bits})
    quality = dict(audioQuality='LOSSLESS', mediaMetadata={'tags': ['LOSSLESS', 'HIRES_LOSSLESS']},
                   audioModes=['STEREO'], streamReady=True, allowStreaming=True)
    edition = dict(quality, id=9, title='Record', artist={'name': 'Band'}, numberOfTracks=1,
                   numberOfVolumes=1)
    item = dict(quality, id=10, album={'id': 9}, title='Song', trackNumber=1, volumeNumber=1)
    return {
        '/api/v1/album': [record],
        '/api/v1/album/1': record,
        '/api/v1/track': [dict(id=3, albumId=1, title='Song', mediumNumber=1, trackNumber=1,
                              trackFileId=4, hasFile=True)],
        '/api/v1/trackfile': [dict(id=4, albumId=1, mediaInfo=dict(audioBits=f'{bits}bit',
                                audioCodec='FLAC', audioSampleRate='44.1kHz'))],
        '/proxy/tidal/v2/search': {'albums': dict(totalNumberOfItems=1, items=[edition])},
        '/proxy/tidal/v1/albums/9': edition,
        '/proxy/tidal/v1/albums/9/tracks': dict(totalNumberOfItems=1, offset=0, items=[item]),
    }


class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.path = Path(tmp) / 'evidence.sqlite'
        self.config = SyncConfig('https://library.invalid', 'https://catalog.invalid', 'fixture',
                                 enabled=True, lidarr_limit=50, tidarr_limit=20)
        self.now = 1000
        self.calls = []
        self.provider = fixtures()
        self.restart()

    def wait(self, seconds):
        self.now += round(seconds * 1000)

    def is_set(self):
        return False

    def get(self, request, **kwargs):
        self.assertEqual(request.get_method(), 'GET')
        self.assertIsNone(request.data)
        url = urlsplit(request.full_url)
        self.assertEqual(url.hostname, 'library.invalid' if url.path.startswith('/api/') else 'catalog.invalid')
        if url.hostname == 'catalog.invalid':
            self.assertNotIn('X-api-key', request.headers)
            self.assertIn('countryCode=US', url.query)
        self.calls.append(url.path)
        response = self.provider[url.path]
        if isinstance(response, HTTPError):
            raise response
        return BytesIO(json.dumps(response).encode())

    def restart(self):
        self.store = self.enterContext(EvidenceStore(self.path))
        lidarr = LidarrClient(self.config.lidarr_url, self.config.lidarr_key, transport=self.get)
        tidarr = TidarrCatalogClient(self.config.tidarr_url, 'US', transport=self.get)
        tidarr.pacer.interval = 0
        self.scheduler = Scheduler(self.store, self.config, self, clock=lambda: self.now, clients=(lidarr, tidarr))

    def start(self):
        set_paused(self.store, False)
        self.assertEqual(self.scheduler.tick(), 'running')  # inventory
        return self.scheduler.tick()

    def latest(self):
        return self.store.inspect(list(self.store.snapshot_ids())[-1])

    def test_disabled_pause_incremental_and_restart(self):
        self.assertTrue(status(self.store)['paused'])
        self.assertEqual(self.scheduler.tick(), 'paused')
        disabled = Scheduler(self.store, replace(self.config, enabled=False), self)
        set_paused(self.store, False)
        self.assertEqual(disabled.tick(), 'paused')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.start(), 'running')
        self.assertEqual(self.latest()['decision']['status'], 'recommend')
        self.assertEqual(self.latest()['candidates'][0]['search_quality']['quality_tags'],
                         ['HIRES_LOSSLESS', 'LOSSLESS'])
        self.assertEqual(len(self.calls), 7)
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'idle')
        self.now += 6 * HOUR
        self.scheduler.tick()
        self.assertEqual(self.scheduler.tick(), 'idle')
        self.assertEqual(len(self.calls), 8)
        self.provider = fixtures(24)
        self.now += 6 * HOUR
        self.scheduler.tick()
        self.scheduler.tick()
        self.assertEqual(self.latest()['decision']['status'], 'ceiling')
        self.assertEqual(status(self.store)['tidarr_used'], 3)
        self.provider['/api/v1/album'] = []
        self.now += 6 * HOUR
        self.scheduler.tick()
        self.assertEqual(self.latest()['decision']['status'], 'unavailable')

    def test_stop_and_resume_budget_mid_edition(self):
        self.config = replace(self.config, tidarr_limit=2, lidarr_limit=4)
        self.restart()
        self.assertEqual(self.start(), 'budget')
        self.assertEqual(status(self.store)['tidarr_used'], 2)
        self.assertEqual(self.store.counts()['snapshots'], 0)
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'budget')
        self.config = replace(self.config, tidarr_limit=3)
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(len(self.calls), 7)
        self.assertEqual(len(set(self.calls)), 7)
        self.assertEqual(self.latest()['decision']['selected_id'], 9)

    def test_unknown_baseline_and_ceiling_skip_catalog(self):
        self.provider['/api/v1/track'][0]['hasFile'] = False
        self.start()
        self.assertEqual(self.latest()['decision']['status'], 'unknown')
        self.assertEqual(status(self.store)['tidarr_used'], 0)

    def test_incomplete_catalog_cannot_be_not_found(self):
        self.provider['/proxy/tidal/v1/albums/9/tracks']['items'][0]['album']['id'] = 100
        self.start()
        self.assertEqual(self.latest()['decision']['status'], 'incomplete')

    def test_shared_watch_and_inventory_refresh(self):
        self.provider['/proxy/tidal/v2/search'] = {'albums': dict(totalNumberOfItems=0, items=[])}
        self.start()
        self.assertEqual(self.latest()['decision']['status'], 'not_found')
        self.scheduler.watch.watch(1, 'US')
        self.scheduler.watch.confirm(1, 'US')
        self.provider = fixtures()
        self.now += 7 * DAY
        self.scheduler.tick()
        self.scheduler.tick()
        self.assertEqual(self.scheduler.tick(), 'idle')
        self.assertEqual(len(self.scheduler.watch.notifications()), 1)
        self.assertEqual(status(self.store)['tidarr_used'], 4)
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'idle')
        self.assertEqual(len(self.scheduler.watch.notifications()), 1)

    def test_cooldown_survives_restart_and_failure_counts(self):
        path = '/proxy/tidal/v2/search'
        self.provider[path] = HTTPError('https://catalog.invalid', 429, 'Slow down',
                                        {'Retry-After': '60'}, BytesIO())
        self.assertEqual(self.start(), 'cooldown')
        self.assertEqual(status(self.store)['tidarr_used'], 1)
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'cooldown')
        self.assertEqual(len(self.calls), 5)
        self.now += 60000
        self.provider = fixtures()
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(status(self.store)['tidarr_used'], 4)
        self.assertEqual(len(self.calls), 8)

    def test_migrated_watch_respects_deadline_and_snooze(self):
        prior = self.store.ingest(dict(id=1, artist='Band', title='Record',
                                       tracks=[dict(title='Song', file_id=5)],
                                       files=[dict(id=5, codec='FLAC', bits=16, sample_rate_hz=44100)]),
                                  [], territory='US', search_complete=True)
        watch = self.scheduler.watch.watch(1, 'US')
        self.assertEqual(self.start(), 'idle')
        self.assertEqual(self.scheduler.watch.get(1, 'US')['next_check_at'], watch['next_check_at'])
        self.now = watch['next_check_at']
        self.store._db.execute('INSERT INTO catalog_suppressions VALUES(1,?,?,?)',
                               ('US', prior['snapshot_id'], self.now + 10000))
        self.scheduler.tick()
        self.assertEqual(self.scheduler.tick(), 'idle')
        self.assertEqual(status(self.store)['tidarr_used'], 0)
        self.now += 10000
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(self.latest()['decision']['status'], 'recommend')

    def test_budget_stop_spends_no_new_lidarr_reads_when_cache_expires(self):
        self.config = replace(self.config, tidarr_limit=1)
        self.restart()
        self.assertEqual(self.start(), 'budget')
        self.now += DAY
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'budget')
        self.assertEqual(len(self.calls), 5)
