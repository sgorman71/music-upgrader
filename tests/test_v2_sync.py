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
from music_upgrader.offline_watch import Watchlist, set_discovery_settings, set_watch_settings
from music_upgrader.v2_sync import DAY, HOUR, Scheduler, SyncConfig, progress, set_paused, status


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
        self.times = []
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
        self.times.append(self.now)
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

    def test_manual_album_links(self):
        from music_upgrader.offline_choices import tidal_album_id
        base = 'http://192.168.1.3:8484'
        for link in ('110240424', 'https://tidal.com/album/7-zuma-7/110240424',
                     'https://tidal.com/album/110240424', base + '/album/110240424',
                     'https://listen.tidal.com/browse/album/110240424/?u#share',
                     base + '/album/110240424?share=1'):
            self.assertEqual(tidal_album_id(link, base), 110240424)
        for link in ('https://tidal.com/track/110240424', base + '/album/0',
                     base + '@example.org/album/110240424', 'http://192.168.1.3:8485/album/110240424',
                     'https://tidal.com/album/123/track/456'):
            with self.assertRaises(ValueError):
                tidal_album_id(link, base)

    def submit_match(self, agent=False):
        import re
        from music_upgrader.offline_portal import create_portal
        self.start()
        self.now += 2000
        sid = self.latest()['decision']['snapshot_id']
        client = create_portal(self.path).test_client()
        path = '/review/missing?agent=1' if agent else '/album/' + sid
        page = client.get(path).text
        csrf = re.search('name="csrf" value="(.*?)"', page)[1]
        response = client.post(path if agent else '/manual/' + sid,
                               data=dict(csrf=csrf, sid=sid, cutoff=0, action='lookup', album='9'),
                               follow_redirects=True)
        self.assertIn('Comparison queued' if agent else 'queued for comparison', response.text)
        self.store._db.execute('DELETE FROM sync_cache')
        return client

    def assert_saved(self, outcome):
        data = self.latest()
        self.assertEqual(data['manual'], 'confirmed')
        self.assertEqual(data['decision']['status'], outcome)
        self.assertIsNone(self.store._db.execute('SELECT 1 FROM manual_previews').fetchone())

    def test_manual_clean_bonus_edition_completes(self):
        client = self.submit_match()
        self.provider['/proxy/tidal/v1/albums/9'].update(
            title='Alternate title (2022 Remaster)', artist={'name': 'B A N D'}, numberOfTracks=2)
        tracks = self.provider['/proxy/tidal/v1/albums/9/tracks']
        tracks['totalNumberOfItems'] = 2
        tracks['items'].append(dict(tracks['items'][0], id=11, title='Bonus', trackNumber=2))
        self.scheduler.tick()
        self.assert_saved('recommend')
        self.assertNotIn('Review manual match', client.get('/review?status=manual').text)

    def test_agent_match_without_upgrade_completes(self):
        self.provider['/proxy/tidal/v2/search']['albums'] = dict(totalNumberOfItems=0, items=[])
        for item in (self.provider['/proxy/tidal/v1/albums/9'],
                     self.provider['/proxy/tidal/v1/albums/9/tracks']['items'][0]):
            item['mediaMetadata'] = {'tags': ['LOSSLESS']}
        client = self.submit_match(agent=True)
        self.scheduler.tick()
        self.assert_saved('no_upgrade')
        self.assertIn('End of pass', client.get('/review/missing?agent=1').text)

    def test_resume_clean_preview_without_requests(self):
        self.start()
        self.store._db.execute("INSERT INTO manual_previews VALUES (1,'US',9,'prior','ready',?)",
                               (json.dumps(self.latest()['candidates'][0]),))
        before = len(self.calls)
        self.restart()
        self.scheduler.tick()
        self.assert_saved('recommend')
        self.assertEqual(len(self.calls), before)

    def test_manual_override_and_automatic_return(self):
        import re
        from music_upgrader.offline_portal import create_portal
        self.start()
        self.now += 2000
        sid = self.latest()['decision']['snapshot_id']
        app = create_portal(self.path)
        app.testing = True
        client = app.test_client()
        page = client.get('/album/' + sid).text
        csrf = re.search('name="csrf" value="(.*?)"', page)[1]
        def post(action, **fields):
            return client.post('/manual/' + sid, data=dict(csrf=csrf, action=action, **fields),
                               follow_redirects=True).text
        self.assertIn('Use a Tidal or Tidarr album', post('lookup', album='https://example.org/album/9'))
        page = post('lookup', album='https://listen.tidal.com/album/9')
        self.assertIn('queued for comparison', page)
        self.store._db.execute('DELETE FROM sync_cache')
        self.provider['/proxy/tidal/v1/albums/9/tracks']['items'][0]['title'] = 'Different'
        self.scheduler.tick()
        self.assertEqual(status(self.store)['tidarr_used'], 5)
        page = client.get('/album/' + sid).text
        self.assertIn('1 library tracks unpaired', page)
        self.assertIn('Review manual match', client.get('/review?status=manual').text)
        self.assertIn(sid, client.get('/library?status=review').text)
        token = re.search('name="token" value="(.*?)"', page)[1]
        self.assertIn('comparison changed', post('confirmed', token='old'))
        self.assertIn('Manual match', post('confirmed', token=token))
        self.assertEqual(self.latest()['decision']['status'], 'recommend')
        self.restart()
        self.now = self.latest()['observed_at'] + 8 * DAY
        self.scheduler.tick()
        self.scheduler.tick()
        self.assertEqual(self.latest()['manual'], 'confirmed')
        self.assertEqual(self.calls.count('/proxy/tidal/v2/search'), 1)
        sid = self.latest()['decision']['snapshot_id']
        self.assertIn('Request on Tidal', post('absent'))
        sid = self.latest()['decision']['snapshot_id']
        self.assertIn('Comparison Pending', post('automatic'))
        self.assertNotIn('manual', self.latest())

    def test_edition_rechecks_only_raise_unresolved_after_processing(self):
        from music_upgrader.v2_sync import queue_edition_rechecks
        from music_upgrader.offline_portal import create_portal
        self.start()
        data = self.latest()
        result = self.store.ingest(data['library'], [dict(data['candidates'][0], tracks=[])],
                                   territory='US', observed_at=self.now + 1, search_complete=True)
        self.assertEqual(result['reason'], 'candidate_incomplete')
        self.assertEqual(queue_edition_rechecks(self.store, 'US'), 1)
        self.assertEqual(queue_edition_rechecks(self.store, 'US'), 0)
        self.assertGreater(progress(self.store, self.config, now=self.now)['oldest_pending'], 0)
        client = create_portal(self.path).test_client()
        self.assertNotIn('Check manually', client.get('/review?status=manual').text)
        self.now += 2 * HOUR
        self.provider['/proxy/tidal/v2/search']['albums'] = dict(totalNumberOfItems=0, items=[])
        self.scheduler.tick()
        self.assertIn('Check manually', client.get('/review/missing').text)
        self.assertIn('Leave automatic', client.get('/album/' + self.latest()['decision']['snapshot_id']).text)

    def test_manual_match_is_not_a_quality_override(self):
        self.start()
        data = self.latest()
        album = dict(data['candidates'][0], quality_tags=['LOSSLESS'])
        album.pop('search_quality')
        for t in album['tracks']:
            t['quality_tags'] = ['LOSSLESS']
        result = self.store.ingest(data['library'], [album], territory='US', manual='confirmed')
        self.assertEqual(result['status'], 'no_upgrade')

    def test_status_remains_read_only_during_an_inventory_write(self):
        with EvidenceStore(self.path) as reader, self.store.atomic():
            self.store._db.execute("UPDATE sync_state SET state='running'")
            reader._db.execute('PRAGMA query_only=ON')
            self.assertTrue(status(reader)['paused'])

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

    def seed_missing_tracks(self, bits):
        self.provider = fixtures(bits)
        self.store.ingest(dict(id=1, artist='Band', title='Record', tracks=[], track_count=1,
                               files=[dict(id=4, codec='FLAC', bits=bits)]), [], territory='US', observed_at=1)
        self.store._db.execute('UPDATE sync_state SET tidarr_used=?', (self.config.tidarr_limit,))
        self.assertEqual(self.start(), 'running')
        self.assertEqual(len(self.calls), 4)
        self.assertTrue(all(p.startswith('/api/v1/') for p in self.calls))

    def test_library_explains_scheduled_and_paused_checks(self):
        from music_upgrader.offline_portal import create_portal
        self.seed_missing_tracks(16)
        app = create_portal(self.path)
        app.config['SYNC_CONFIG'] = self.config
        client = app.test_client()
        self.assertIn('Tidarr request limit reached', client.get('/library').text)
        set_paused(self.store, True)
        self.assertIn('Discovery is paused', client.get('/library').text)
        set_paused(self.store, False)
        self.store._db.execute('UPDATE sync_state SET tidarr_used=0')
        self.assertIn('Queued for automatic checking', client.get('/library').text)

    def test_repair_ceiling_at_catalog_limit(self):
        self.seed_missing_tracks(24)
        self.assertEqual(self.latest()['decision']['status'], 'ceiling')
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'budget')
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(progress(self.store, self.config, now=self.now)['ceiling'], 1)

    def test_repair_waits_for_catalog_and_reuses_reads(self):
        self.seed_missing_tracks(16)
        self.assertEqual(self.latest()['decision']['status'], 'incomplete')
        self.assertIsNone(self.latest()['decision']['search_complete'])
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'budget')
        self.assertEqual(len(self.calls), 4)
        self.store._db.execute('UPDATE sync_state SET tidarr_used=0')
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(self.latest()['decision']['status'], 'recommend')
        self.assertEqual(len(self.calls), 7)

    def test_unknown_baseline_and_ceiling_skip_catalog(self):
        self.provider['/api/v1/track'][0]['hasFile'] = False
        self.start()
        self.assertEqual(self.latest()['decision']['status'], 'unknown')
        self.assertEqual(status(self.store)['tidarr_used'], 0)

    def test_incomplete_catalog_cannot_be_not_found(self):
        self.provider['/proxy/tidal/v1/albums/9/tracks']['items'][0]['album']['id'] = 100
        self.start()
        self.assertEqual(self.latest()['decision']['status'], 'incomplete')

    def test_retire_watch_keeps_request_and_routine_deadline(self):
        self.provider['/proxy/tidal/v2/search'] = {'albums': dict(totalNumberOfItems=0, items=[])}
        self.start()
        archive = Watchlist(self.store, clock=lambda: self.now)
        archive.confirm(1, 'US')
        due = self.store._db.execute('SELECT due FROM sync_queue').fetchone()[0]
        self.restart()
        self.restart()
        row = archive.get(1, 'US')
        self.assertFalse(row['active'])
        self.assertIsNone(row['next_check_at'])
        self.assertIsNotNone(row['requested_at'])
        self.assertEqual(self.store._db.execute('SELECT due FROM sync_queue').fetchone()[0], due)
        self.now += 7 * DAY
        self.scheduler.tick()
        self.assertEqual(self.scheduler.tick(), 'idle')
        self.assertEqual(status(self.store)['tidarr_used'], 1)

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
        watch = Watchlist(self.store, clock=lambda: self.now).watch(1, 'US')
        self.assertEqual(self.start(), 'idle')
        self.assertEqual(Watchlist(self.store, clock=lambda: self.now).get(1, 'US')['next_check_at'], watch['next_check_at'])
        self.now = watch['next_check_at']
        self.store._db.execute('INSERT INTO catalog_suppressions VALUES(1,?,?,?)',
                               ('US', prior['snapshot_id'], self.now + 10000))
        self.scheduler.tick()
        self.assertEqual(self.scheduler.tick(), 'idle')
        self.assertEqual(status(self.store)['tidarr_used'], 0)
        self.now += 10000
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(self.latest()['decision']['status'], 'recommend')

    def test_catalog_budget_allows_inventory_without_repeating_album_reads(self):
        self.config = replace(self.config, tidarr_limit=1)
        self.restart()
        self.assertEqual(self.start(), 'budget')
        self.now += DAY
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(self.calls[5:], ['/api/v1/album'])
        self.assertEqual(self.scheduler.tick(), 'budget')
        self.assertEqual(len(self.calls), 6)

    def test_batch_delay_prepares_local_album_and_reuses_it_after_restart(self):
        self.config = replace(self.config, lidarr_limit=1, rolling_24h=True)
        self.apply_policy()
        db = self.store._db
        db.execute('UPDATE sync_batch SET until_ms=?', (self.now + HOUR,))
        db.execute('UPDATE sync_state SET next_read=?', (self.now + HOUR,))
        self.assertEqual(self.start(), 'running')
        self.assertEqual(self.times, [1000]*4)
        self.assertEqual(self.scheduler.tick(), 'batch_wait')
        self.assertEqual(self.store.counts()['snapshots'], 0)
        self.assertEqual(status(self.store, self.config, now=self.now)['prepared'], 1)
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'batch_wait')
        self.now += HOUR
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(self.times[4:], [1000+HOUR, 9000+HOUR, 17000+HOUR])
        self.assertEqual(status(self.store)['lidarr_used'], 4)
        self.assertEqual(status(self.store)['prepared'], 0)

    def test_catalog_cooldown_does_not_block_quality_ceiling(self):
        Watchlist(self.store, clock=lambda: self.now).defer(self.now + DAY)
        self.provider = fixtures(24)
        self.assertEqual(self.start(), 'running')
        self.assertEqual(self.latest()['decision']['status'], 'ceiling')
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.scheduler.tick(), 'cooldown')
        self.assertEqual(status(self.store)['tidarr_used'], 0)

    def test_catalog_spacing_leaves_time_for_library_work(self):
        self.store._db.execute('UPDATE sync_batch SET next_catalog=?', (self.now+8000,))
        self.assertEqual(self.start(), 'running')
        self.assertEqual(self.times, [1000]*4)
        self.assertEqual(status(self.store)['prepared'], 1)

    def test_exhausted_catalog_still_queues_lidarr_work(self):
        self.config = replace(self.config, tidarr_limit=1)
        self.restart()
        self.store._db.execute('UPDATE sync_state SET tidarr_used=1')
        self.assertEqual(self.start(), 'running')
        self.assertEqual(self.scheduler.tick(), 'budget')
        self.assertEqual(self.times, [1000]*4)
        self.assertEqual(status(self.store)['tidarr_used'], 1)

    def seed(self, aid=1, bits=16, **overrides):
        prior = dict(id=aid, artist='Band', title='Record', artist_id=2,
                     file_count=1, track_count=1, tracks=[dict(title='Song', file_id=5)],
                     files=[dict(id=5, codec='FLAC', bits=bits, sample_rate_hz=44100)])
        prior.update(overrides)
        return self.store.ingest(prior, [], territory='US', search_complete=True)

    def test_first_inventory_staggers_unchanged_imports_and_detects_removals(self):
        self.seed()
        self.seed(2)
        self.seed(3)
        self.provider['/api/v1/album'].extend([dict(id=2, statistics=None), dict(id=4)])
        self.assertEqual(self.start(), 'idle')
        self.assertEqual(self.calls, ['/api/v1/album'])
        self.assertEqual(self.latest()['decision']['status'], 'unavailable')
        self.assertEqual(self.latest()['library']['id'], 3)
        self.assertEqual(self.store.counts()['snapshots'], 4)
        due, = self.store._db.execute('SELECT due FROM sync_queue').fetchone()
        self.assertTrue(self.now + HOUR <= due < self.now + 7 * DAY)
        self.restart()
        self.now = due
        if due >= 1000 + 6 * HOUR:
            self.scheduler.tick()
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(self.latest()['decision']['status'], 'recommend')

    def test_changed_import_does_not_wait_for_stagger(self):
        self.seed(bits=24, file_count=2)
        self.assertEqual(self.start(), 'running')
        self.assertEqual(self.latest()['decision']['status'], 'recommend')

    def test_ceiling_import_waits_for_change(self):
        self.seed(bits=24)
        self.provider = fixtures(24)
        self.assertEqual(self.start(), 'idle')
        self.now += 8 * DAY
        self.assertEqual(self.start(), 'idle')
        self.assertEqual(len(self.calls), 2)
        self.provider = fixtures()
        self.now += 6 * HOUR
        self.assertEqual(self.start(), 'running')
        self.assertEqual(self.latest()['decision']['status'], 'recommend')

    def test_legacy_watch_cannot_bypass_discovery_delay(self):
        self.seed()
        set_watch_settings(self.store, enabled=True, hours=2, discovery_due=self.now + DAY)
        Watchlist(self.store, clock=lambda: self.now).watch(1, 'US')
        self.restart()
        self.assertEqual(self.start(), 'idle')
        self.now += 2 * HOUR
        self.assertEqual(self.scheduler.tick(), 'idle')
        self.assertEqual(status(self.store)['tidarr_used'], 0)

    def test_retry_deadlines_only_block_their_album(self):
        self.store._db.execute('CREATE TABLE v1_deadlines(album_id,held,next_retry_at)')
        self.store._db.execute('INSERT INTO v1_deadlines VALUES(1,0,5000)')
        self.provider['/api/v1/album'].append(dict(self.provider['/api/v1/album/1'], id=2))
        set_paused(self.store, False)
        self.scheduler.tick()
        self.assertEqual(self.scheduler._next()[0], 2)
        self.now = 5000
        self.assertEqual(self.scheduler._next()[0], 1)

    def apply_policy(self, **overrides):
        policy = dict(albums_per_batch=10, requests_per_batch=60, request_spacing_seconds=8,
                      wait_min_minutes=20, wait_max_minutes=30, recheck_days=30)
        set_discovery_settings(self.store, dict(policy, **overrides))
        self.restart()

    def test_negative_recheck_does_not_follow_watch_interval(self):
        self.provider['/proxy/tidal/v2/search']['albums'] = dict(totalNumberOfItems=0, items=[])
        self.start()
        def due():
            return self.store._db.execute('SELECT due FROM sync_queue').fetchone()[0]
        deadline = due()
        self.assertIn(deadline - self.now, range(30 * DAY, 61 * DAY, DAY))
        self.now += 2 * DAY
        self.restart()
        self.scheduler.tick()
        self.assertEqual(due(), deadline)
        self.assertEqual(self.scheduler.tick(), 'idle')

    def test_imports_due_immediately_and_stagger_once(self):
        from unittest.mock import patch
        db = self.store._db
        db.execute('CREATE TABLE v1_backlog(snapshot_id TEXT)')
        self.seed()
        self.assertEqual(self.start(), 'running')
        db.execute('DELETE FROM sync_stagger')
        with patch('music_upgrader.offline_choices.random.randint', return_value=30):
            self.restart()
        due = self.now + 30 * DAY
        self.assertEqual(db.execute('SELECT due FROM sync_queue').fetchone()[0], due)
        self.restart()
        self.assertEqual(db.execute('SELECT due FROM sync_queue').fetchone()[0], due)

    def test_migrated_policy_spaces_requests_and_honors_album_cap_on_restart(self):
        self.apply_policy(albums_per_batch=1)
        self.assertEqual(self.start(), 'running')
        self.assertEqual(self.times[-1] - self.times[-3], 16000)
        state = status(self.store)
        self.assertEqual(state['recheck_days'], 30)
        delay = self.store._db.execute('SELECT due FROM sync_queue').fetchone()[0] - self.now
        self.assertIn(delay, range(30 * DAY, 61 * DAY, DAY))
        self.assertEqual((state['batch_albums'], state['batch_requests']), (1, 3))
        self.assertTrue(20 * 60000 <= state['batch_until'] - self.now <= 30 * 60000)
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'batch_wait')
        self.now = state['batch_until']
        self.assertEqual(self.scheduler.tick(), 'idle')
        self.assertEqual(status(self.store)['batch_requests'], 0)
        self.assertEqual(status(self.store)['tidarr_used'], 3)

    def test_migrated_request_batch_checkpoint_reuses_search(self):
        self.apply_policy(requests_per_batch=2)
        self.assertEqual(self.start(), 'batch_wait')
        self.assertEqual(self.store.counts()['snapshots'], 0)
        state = status(self.store)
        self.assertEqual(state['batch_requests'], 2)
        self.restart()
        self.now = state['batch_until']
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(self.calls.count('/proxy/tidal/v2/search'), 1)
        self.assertEqual(self.latest()['decision']['status'], 'recommend')
        self.assertEqual(status(self.store)['tidarr_used'], 3)

    def test_migrated_429_uses_progressive_provider_backoff(self):
        self.apply_policy()
        self.provider['/proxy/tidal/v2/search'] = HTTPError('https://catalog.invalid', 429, 'Slow down',
                                                            {'Retry-After': '30'}, BytesIO())
        self.assertEqual(self.start(), 'cooldown')
        self.assertEqual(status(self.store)['until_ms'], self.now + 90 * 60000)
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'cooldown')
        self.now += 90 * 60000
        self.assertEqual(self.scheduler.tick(), 'cooldown')
        self.assertEqual(status(self.store)['until_ms'], self.now + 180 * 60000)


    def report(self):
        return progress(self.store, self.config, now=self.now)

    def test_progress_counts_current_manual_decisions_once(self):
        self.start()
        data = self.latest()
        db = self.store._db
        for action, albums in [('absent', []), ('confirmed', data['candidates'][:1])]:
            with self.subTest(action=action):
                self.now += 1
                sid = self.store.ingest(data['library'], albums, territory='US', manual=action,
                                        observed_at=self.now)['snapshot_id']
                self.assertEqual(self.report()['pending'], 1)
                db.execute('UPDATE sync_jobs SET snapshot=?', (sid,))
                report = self.report()
                self.assertEqual((report['checked'], report['manual_checked'], report['total']), (1, 1, 1))
                self.assertEqual((report['unfinished'], report['incomplete'], report['oldest_pending']), (0, 0, None))
        db.execute("UPDATE sync_jobs SET reason='error'")
        self.assertEqual(self.report()['incomplete'], 1)
        self.assertEqual(self.report()['manual_checked'], 0)
        db.execute('UPDATE sync_queue SET due=?', (self.now,))
        self.assertEqual(self.report()['pending'], 1)
        self.assertEqual(self.report()['manual_checked'], 0)

    def test_inventory_progress_includes_unsampled_albums_and_unknowns_once(self):
        self.assertEqual(self.report()['state'], 'Paused')
        self.provider['/api/v1/album'].extend([dict(id=2, statistics=None), dict(id=3)])
        set_paused(self.store, False)
        self.scheduler.tick()
        initial = self.report()
        self.assertEqual((initial['total'], initial['pending'], initial['unknown']), (3, 1, 2))
        self.assertEqual(initial['last_inventory'], self.now)
        self.scheduler.tick()
        self.assertEqual(self.report()['checked'], 1)
        self.assertEqual(self.report()['unfinished'], 2)
        self.now += 6 * HOUR
        self.provider = fixtures(24)
        self.scheduler.tick()
        update = self.report()
        self.assertEqual((update['total'], update['pending'], update['checked']), (1, 1, 0))
        self.scheduler.tick()
        self.assertEqual(self.report()['ceiling'], 1)
        self.assertEqual(self.report()['unfinished'], 0)
        self.now += 6 * HOUR
        self.provider['/api/v1/album'] = []
        self.scheduler.tick()
        self.assertEqual(self.report()['total'], 0)

    def test_failed_inventory_is_last_known_and_auth_failure_survives_restart(self):
        self.start()
        self.now += 6 * HOUR
        self.provider['/api/v1/album'] = HTTPError('https://library.invalid', 401, 'Denied', {}, BytesIO())
        self.assertEqual(self.scheduler.tick(), 'authentication')
        self.restart()
        self.scheduler.tick()
        self.assertEqual(self.report()['state'], 'Authentication failed')
        self.assertEqual(self.report()['total'], 1)
        self.assertFalse(self.report()['inventory_current'])
        self.assertIsNone(self.report()['next_run'])

    def test_saved_steps_survive_expired_cache_and_budget_pause(self):
        self.config = replace(self.config, tidarr_limit=2)
        self.restart()
        self.assertEqual(self.start(), 'budget')
        self.assertEqual(self.report()['state'], 'Budget exhausted')
        self.assertIsNone(self.report()['next_run'])
        set_paused(self.store, True)
        set_paused(self.store, False)
        self.assertEqual(status(self.store)['tidarr_used'], 2)
        self.now += DAY
        self.config = replace(self.config, tidarr_limit=3)
        self.restart()
        self.scheduler.tick()  # new inventory, unchanged fingerprint
        self.assertEqual(self.scheduler.tick(), 'running')
        self.assertEqual(self.latest()['decision']['status'], 'recommend')
        self.assertEqual(status(self.store)['tidarr_used'], 3)
        self.assertEqual(status(self.store)['lidarr_used'], 5)
        self.assertEqual(self.store._db.execute('SELECT count(*) FROM sync_steps').fetchone()[0], 0)

    def test_changed_library_drops_interrupted_steps(self):
        self.config = replace(self.config, tidarr_limit=2)
        self.restart()
        self.assertEqual(self.start(), 'budget')
        self.now += DAY
        self.provider = fixtures(24)
        self.config = replace(self.config, tidarr_limit=3)
        self.restart()
        self.scheduler.tick()
        self.scheduler.tick()
        self.assertEqual(self.report()['ceiling'], 1)
        self.assertEqual(self.store._db.execute('SELECT count(*) FROM sync_steps').fetchone()[0], 0)
        self.assertEqual(status(self.store)['tidarr_used'], 2)

    def test_retry_parks_bad_step_and_preserves_partial_state(self):
        self.provider['/proxy/tidal/v1/albums/9/tracks']['items'][0]['album']['id'] = 100
        self.start()
        for _ in range(2):
            self.now += HOUR
            self.scheduler.tick()
        row = self.store._db.execute('SELECT failures,retry,reason FROM sync_jobs').fetchone()
        self.assertEqual(row[:2], (3, self.now + DAY))
        self.assertIn('24 hours', row[2])
        self.assertEqual(self.report()['incomplete'], 1)
        self.assertEqual(self.report()['held'], 1)
        self.assertEqual(self.scheduler.tick(), 'idle')

    def test_turns_and_age_survive_restart(self):
        for aid in (1, 2, 3, 4):
            self.seed(aid)
        Watchlist(self.store, clock=lambda: self.now).watch(3, 'US')
        self.provider['/api/v1/album'] = [dict(self.provider['/api/v1/album/1'], id=i) for i in range(1, 5)]
        set_paused(self.store, False)
        self.scheduler.tick()
        db = self.store._db
        db.execute('UPDATE watches SET next_check_at=1')
        db.execute('UPDATE sync_queue SET due=album_id')
        db.execute('UPDATE sync_jobs SET lossy=1 WHERE album_id=2')
        db.execute("UPDATE sync_jobs SET snapshot='previous' WHERE album_id=4")
        self.assertEqual([self.scheduler._next()[0] for _ in range(2)], [2, 2])
        self.restart()
        self.assertEqual([self.scheduler._next()[0] for _ in range(4)], [4, 2, 1, 4])

    def test_legacy_incomplete_starts_without_waiting_a_month(self):
        db = self.store._db
        stale = dict(id=1, artist='Band', title='Record', tracks=[dict(title='Song', file_id=5)],
                     files=[dict(id=5, codec='AAC')])
        self.store.ingest(stale, [], territory='US', search_complete=False)
        db.execute("INSERT INTO sync_queue VALUES (1,'US','prior',?)", (self.now + 20 * DAY,))
        db.execute('DELETE FROM sync_cycle')
        db.execute('UPDATE sync_state SET inventory_due=?', (self.now + 6 * HOUR,))
        self.restart()
        self.assertEqual(self.scheduler._next()[0], 1)
        self.assertEqual(db.execute('SELECT lossy FROM sync_jobs').fetchone()[0], 1)
        db.execute('UPDATE sync_queue SET due=?', (self.now + DAY,))
        self.restart()
        self.assertIsNone(self.scheduler._next())

    def test_window_migrates_while_paused_and_no_restart_bypass(self):
        db = self.store._db
        db.execute('UPDATE sync_state SET lidarr_used=32,tidarr_used=60,inventory_due=?', (self.now + 6 * HOUR,))
        db.execute("INSERT INTO sync_queue VALUES (1,'US','pending',0)")
        db.execute('DELETE FROM sync_cycle')
        self.config = replace(self.config, rolling_24h=True, lidarr_limit=240, tidarr_limit=500)
        self.restart()
        initial = self.report()
        self.assertEqual((initial['state'], initial['pending'], initial['last_inventory']), ('Paused', 1, self.now))
        self.assertEqual(self.scheduler.tick(), 'paused')
        self.assertEqual(self.calls, [])
        carried = db.execute('SELECT provider,at,attempts FROM sync_charges ORDER BY provider').fetchall()
        self.assertEqual(carried, [('lidarr', self.now, 32), ('tidarr', self.now, 60)])
        self.now += DAY - 1
        self.restart()
        self.assertEqual(db.execute('SELECT provider,at,attempts FROM sync_charges ORDER BY provider').fetchall(), carried)
        self.assertEqual(status(self.store, self.config, now=self.now)['tidarr_used'], 60)
        self.now += 1
        self.assertEqual(status(self.store, self.config, now=self.now)['tidarr_used'], 0)
        self.assertEqual(status(self.store)['tidarr_used'], 60)
        self.assertEqual(self.calls, [])

    def test_manual_reserve_preserves_total_and_both_rolling_deadlines(self):
        self.config = replace(self.config, rolling_24h=True, tidarr_limit=1500, manual_reserve=100)
        self.restart()
        db = self.store._db
        db.execute("INSERT INTO sync_charges VALUES ('tidarr',?,1400)", (self.now,))
        first = self.now
        self.start()
        self.assertEqual(self.scheduler._catalog_block(), 'budget_tidarr')
        self.assertFalse(any('/proxy/' in path for path in self.calls))
        db.execute("INSERT INTO manual_previews VALUES (1,'US',9,'test','queued',NULL)")
        self.now += 2000
        db.execute('UPDATE sync_batch SET until_ms=?', (self.now + HOUR,))
        self.scheduler.policy['requests_per_batch'] = 60
        self.assertEqual(self.scheduler._catalog_block(manual=True), 'batch_wait')
        self.scheduler.policy['requests_per_batch'] = None
        db.execute('UPDATE sync_batch SET until_ms=0')
        Watchlist(self.store, clock=lambda: self.now).defer(self.now + 1000)
        self.assertEqual(self.scheduler._catalog_block(manual=True), 'cooldown')
        self.now += 1000
        self.scheduler.tick()
        self.assertEqual(db.execute('SELECT state FROM manual_previews').fetchone(), ('ready',))
        info = status(self.store, self.config, now=self.now)
        self.assertEqual((info['tidarr_used'], info['background_used']), (1402, 1400))
        self.assertEqual(info['budget_due'], first + DAY)
        db.executemany("INSERT INTO sync_charges VALUES (?,?,98)",
                       [(key, self.now + 1) for key in ('tidarr', 'manual')])
        self.now += 1
        self.restart()
        self.assertEqual(self.scheduler._catalog_block(manual=True), 'budget_tidarr')
        self.assertEqual(self.scheduler._catalog_block(), 'budget_tidarr')
        self.now = first + DAY
        self.assertIsNone(self.scheduler._catalog_block())
        self.assertEqual(status(self.store, self.config, now=self.now)['tidarr_used'], 100)

    def test_manual_partial_preview_stops_at_total(self):
        self.config = replace(self.config, rolling_24h=True, tidarr_limit=1500, manual_reserve=100)
        self.restart()
        db = self.store._db
        set_paused(self.store, False)
        self.scheduler.tick()
        db.execute("INSERT INTO sync_charges VALUES ('tidarr',?,1499)", (self.now,))
        db.execute("INSERT INTO manual_previews VALUES (1,'US',9,'partial','queued',NULL)")
        self.assertEqual(self.scheduler.tick(), 'budget')
        self.assertEqual(db.execute('SELECT state FROM manual_previews').fetchone(), ('queued',))
        self.assertEqual(status(self.store, self.config, now=self.now)['tidarr_used'], 1500)
        self.assertNotIn('/proxy/tidal/v1/albums/9/tracks', self.calls)

    def test_rolling_budget_resumes_one_edition_across_windows(self):
        self.config = replace(self.config, tidarr_limit=2, rolling_24h=True)
        self.restart()
        self.assertEqual(self.start(), 'budget')
        first = self.times[-2]
        self.assertEqual(self.report()['next_run'], first + DAY)
        self.now = first + DAY - 1
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'running')  # inventory during catalog wait
        self.assertEqual(self.scheduler.tick(), 'budget')
        self.assertEqual(self.calls[6:], ['/api/v1/album'])
        self.now += 1
        self.assertEqual(self.scheduler.tick(), 'running')  # continued edition
        self.assertEqual(self.latest()['decision']['selected_id'], 9)
        self.assertEqual(status(self.store)['tidarr_used'], 3)
        self.assertEqual(self.calls.count('/proxy/tidal/v2/search'), 1)
        self.assertLessEqual(status(self.store, self.config, now=self.now)['tidarr_used'], 2)
        self.config = replace(self.config, rolling_24h=False)
        self.restart()
        self.assertEqual(self.report()['state'], 'Budget exhausted')
        self.assertIsNone(self.report()['next_run'])

    def test_rolling_auth_is_charged_and_pause_keeps_balance(self):
        self.config = replace(self.config, rolling_24h=True)
        self.restart()
        self.provider['/api/v1/album'] = HTTPError('https://library.invalid', 403, 'Denied', {}, BytesIO())
        set_paused(self.store, False)
        self.assertEqual(self.scheduler.tick(), 'authentication')
        self.restart()
        self.assertEqual(self.scheduler.tick(), 'paused')
        self.assertEqual(self.report()['state'], 'Authentication failed')
        self.assertEqual(status(self.store, self.config, now=self.now)['lidarr_used'], 1)
        self.assertEqual(len(self.calls), 1)
