import unittest
from unittest.mock import Mock
import test_planning
from music_upgrader import watchlist
from music_upgrader.adapters import AdapterError, MetadataBackgroundYield, MetadataRateLimited
from music_upgrader.discovery import AutomationService
from music_upgrader.settings import SettingsStore
from music_upgrader.web import create_app


class WatchTests(unittest.TestCase):
    def setUp(self):
        test_planning.PlanningTests.setUp(self)
        self.plan = self.planning.create_plan([1])['id']
        fields = dict(artist='Fixture artist', album='Album 1', country='', label='', year='', distributor='')
        source = dict(album_id=1, musicbrainz_album_id='', musicbrainz_release_id='')
        self.planning.confirm_tidal_request(self.plan, 1, fields, source)
        self.worker = AutomationService(self.planning).watchlist
        self.album = dict(id=11, artist='Fixture artist', title='Album 1', catalog_quality='HI_RES_LOSSLESS')
        self.metadata.search_editions = Mock(return_value={'items': [self.album], 'total': 1})
        original = self.metadata.tidal_snapshot
        self.metadata.tidal_snapshot = lambda tid, **kw: dict(original(tid), **self.album)

    def row(self):
        return watchlist.entries(self.service)[0]

    def run_check(self):
        watchlist.queue(self.service)
        self.assertTrue(self.worker.tick())
        return self.row()

    def test_exact_match_resolves_once_and_acknowledges_without_acquisition(self):
        self.assertFalse(self.worker.tick())
        row = self.run_check()
        self.assertEqual(row['bucket'], 'available')
        self.assertIsNotNone(row['resolved_at'])
        watchlist.queue(self.service)
        self.assertFalse(self.worker.tick())
        with self.service.connect() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT source FROM edition_confirmations')], ['automatic'])
            self.assertEqual(db.execute('SELECT count(*) FROM download_jobs').fetchone()[0], 0)
        client = create_app(self.service, 'session', 'hash', 'fixture').test_client()
        headers = {'Authorization': 'Bearer fixture'}
        self.assertIn('Newly available (1)', client.get('/status', headers=headers).text)
        self.assertIn('Acknowledge', client.get('/plans?watch=available', headers=headers).text)
        client.post('/plans/watchlist', headers=headers, data=dict(action='acknowledge', request_id=row['id']))
        self.assertEqual(watchlist.entries(self.service), [])

    def test_disabled_schedule_manual_queue_dedup_and_missing(self):
        store = SettingsStore(self.service)
        self.assertEqual(store.watch(), dict(enabled=True, hours=24))
        with self.assertRaises(ValueError):
            store.save_watch(True, 0)
        store.save_watch(False, 48)
        self.assertIsNone(self.row()['due'])
        self.metadata.search_editions.return_value = {'items': [], 'total': 0}
        watchlist.queue(self.service)
        stamp = self.row()['queued_at']
        watchlist.queue(self.service, self.row()['id'])
        self.assertEqual(self.row()['queued_at'], stamp)
        self.worker.tick()
        self.assertEqual(self.row()['outcome'], 'waiting')
        store.save_watch(True, 48)
        self.assertEqual(self.row()['due'] - self.row()['checked_at'], 48 * watchlist.HOUR)

    def test_automatic_check_and_transient_failure(self):
        with self.service.connect() as db:
            db.execute('UPDATE tidal_add_requests SET requested_at=1')
        self.metadata.search_editions.side_effect = [MetadataBackgroundYield(), MetadataRateLimited(60), AdapterError()]
        for _ in range(2):
            self.assertTrue(self.worker.tick())
            self.assertIsNone(self.row()['checked_at'])
        self.worker.tick()
        self.assertEqual(self.row()['outcome'], 'error')
        self.assertFalse(self.worker.tick())

    def test_incomplete_ambiguous_and_no_upgrade_require_review(self):
        for page in [{'items': [], 'total': 1}, {'items': [self.album, dict(self.album, id=12)]},
                     {'items': [dict(self.album, catalog_quality='HIGH')]}]:
            self.metadata.search_editions.return_value = page
            self.assertEqual(self.run_check()['outcome'], 'review')
            self.assertIsNone(self.row()['resolved_at'])

    def test_changed_release_requires_review(self):
        with self.service.connect() as db:
            db.execute("""UPDATE tidal_add_requests SET source_json='{"musicbrainz_release_id":"previous"}'""")
        self.assertEqual(self.run_check()['outcome'], 'review')
        self.metadata.search_editions.assert_not_called()

    def test_excluded_plan_drops_from_queue(self):
        watchlist.queue(self.service)
        with self.service.connect() as db:
            db.execute('UPDATE run_albums SET excluded=1')
        self.assertFalse(self.worker.tick())
        self.metadata.search_editions.assert_not_called()

    def test_schema_16_pending_request_survives_upgrade(self):
        from music_upgrader.database import migrate
        with self.service.connect() as db:
            previous = tuple(db.execute('SELECT * FROM tidal_add_requests').fetchone())
            db.execute('DROP TABLE tidal_watch')
            db.execute('PRAGMA user_version=16')
            db.commit()
            migrate(db)
            migrate(db)
            self.assertEqual(previous, tuple(db.execute('SELECT * FROM tidal_add_requests').fetchone()))
            self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())
        self.assertEqual(self.row()['bucket'], 'waiting')

    def test_manual_confirmation_wins_before_automatic_preview(self):
        original = self.planning.preview_edition
        def intervene(run, aid, tid, *args, **kwargs):
            preview = original(run, aid, tid)
            self.planning.confirm_edition(run, aid, preview['snapshot_id'], 0, 'same_edition')
            self.metadata.library_changed = True
            return original(run, aid, tid, *args, **kwargs)
        self.planning.preview_edition = intervene
        watchlist.queue(self.service)
        self.worker.tick()
        self.assertFalse(watchlist.entries(self.service))
        self.assertEqual(self.planning.plan(self.plan)['albums'][0]['state'], 'confirmed')

    def test_pacing_cache_is_private_to_attempt_and_confirmation(self):
        from music_upgrader.scheduling import watch_steps
        policy = self.worker.auto.policy
        steps = {}
        with watch_steps(steps, 'search'):
            policy.save_step('album', {'id': 11})
        with watch_steps(steps, 'search'):
            self.assertEqual(policy.cached_step('album'), {'id': 11})
        with watch_steps(steps, 'confirm'):
            self.assertIsNone(policy.cached_step('album'))
        self.assertIsNone(policy.cached_step('album'))

    def test_watchlist_page_queue_one_and_all(self):
        client = create_app(self.service, 'session', 'hash', 'fixture').test_client()
        headers = {'Authorization': 'Bearer fixture'}
        self.assertEqual(client.post('/plans/watchlist', data={'action': 'all'}).location, '/login')
        self.assertIn('Check now', client.get('/plans?watch=waiting', headers=headers).text)
        for action in ('check', 'all'):
            response = client.post('/plans/watchlist', headers=headers, data=dict(action=action, request_id=self.row()['id']))
            self.assertEqual(response.location, '/plans?watch=all')
            self.assertTrue(self.row()['queued_at'])
