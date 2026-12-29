"""Detached watch lifecycle with a fake clock, no live clients or workers."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from music_upgrader.offline_store import EvidenceStore
from music_upgrader.offline_watch import LATEST_SQL, Watchlist, set_watch_settings


def album(bits=16):
    return dict(id=4, artist='The Band', title='Example',
                tracks=[dict(title='Track', disc=1, number=1, file_id=2)],
                files=[dict(id=2, codec='FLAC', bits=bits, sample_rate_hz=44100)])


def edition(quality='LOSSLESS'):
    return dict(id=99, artist='The Band', title='Example', catalog_quality=quality,
                tracks=[dict(title='Track', disc=1, number=1)])


class WatchTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'v2.sqlite'
        self.store = self.enterContext(EvidenceStore(self.path))
        self.now = 1000
        self.watch = Watchlist(self.store, clock=lambda: self.now, interval_ms=400)
        self.key = (4, 'US')

    def save(self, *candidates, country='US', complete=True, bits=16, observed=None):
        return self.store.ingest(album(bits), candidates, territory=country, search_complete=complete,
                                 observed_at=self.now if observed is None else observed)

    def test_confirm_only_after_completed_negative_and_persist(self):
        self.save(complete=False)
        self.assertIsNone(self.watch.watch(*self.key)['requested_at'])
        with self.assertRaises(ValueError):
            self.watch.confirm(*self.key)
        self.now += 1
        self.save()
        self.watch.refresh()
        self.assertEqual(self.watch.confirm(*self.key)['requested_at'], self.now)
        self.now += 1
        self.watch.confirm(*self.key)
        self.watch.unwatch(*self.key)
        self.watch.unwatch(*self.key)
        self.assertEqual(self.watch.entries(), [])
        self.assertFalse(self.watch.get(*self.key)['active'])
        self.watch.watch(*self.key)
        with EvidenceStore(self.path) as fresh:
            restored = Watchlist(fresh)
            self.assertEqual(restored.get(*self.key)['requested_at'], self.now - 1)
            self.assertEqual([r['event'] for r in restored.history(*self.key)],
                             ['watched', 'unwatched', 'requested', 'refreshed', 'watched'])

    def test_waits_quietly_until_quality_improves(self):
        self.save()
        self.watch.confirm(*self.key)
        self.now += 1
        self.save(edition())
        self.assertEqual(self.watch.refresh(), 1)
        self.assertEqual(self.watch.refresh(), 0)
        row = self.watch.get(*self.key)
        self.assertEqual(row['decision'], 'no_upgrade')
        self.assertEqual(row['status'], 'waiting_for_quality')
        self.assertEqual(row['next_check_at'], self.now + 400)
        self.assertEqual(self.watch.notifications(), [])
        self.now += 1
        self.save(edition('HI_RES_LOSSLESS'))
        self.watch.refresh()
        alert, = self.watch.notifications()
        self.assertEqual(alert['decision'], 'recommend')
        self.assertIsNone(alert['next_check_at'])
        self.watch.acknowledge(*self.key)
        self.watch.acknowledge(*self.key)
        self.assertEqual(self.watch.notifications(), [])
        self.now += 1
        self.save(complete=False)
        self.watch.refresh()
        self.now += 1
        self.save(edition())
        self.watch.refresh()
        self.assertEqual(self.watch.notifications(), [])
        self.now += 1
        self.save()
        self.watch.refresh()
        self.now += 1
        self.save(edition())
        self.watch.refresh()
        self.assertEqual(self.watch.notifications(), [])
        self.assertEqual(sum(h['event'] == 'available' for h in self.watch.history(*self.key)), 1)

    def test_pale_horse_existing_low_quality_alert_repaired_without_new_search(self):
        local = dict(album(), artist='On a Pale Horse', title='On a Pale Horse',
                     tracks=[dict(title=f'Track {i}', number=i, disc=1, file_id=i) for i in range(1, 12)],
                     files=[dict(id=i, codec='AAC') for i in range(1, 12)])
        found = dict(edition('HIGH'), artist=local['artist'], title='Self-Titled', tracks=local['tracks'])
        self.store.ingest(local, [], territory='US', search_complete=True, observed_at=self.now)
        requested_at = self.watch.confirm(*self.key)['requested_at']
        self.now += 100
        self.store.ingest(local, [found], territory='US', search_complete=True, observed_at=self.now)
        self.watch.refresh()
        self.assertEqual(self.watch.get(*self.key)['decision'], 'no_upgrade')
        history = self.watch.history(*self.key)
        self.watch.db.execute("UPDATE watches SET status='available',next_check_at=NULL,notified_at=1100")
        set_watch_settings(self.store, enabled=True, hours=24)
        self.now += 500
        for count in (1, 0):
            restored = Watchlist(self.store, clock=lambda: self.now)
            self.assertEqual(restored.refresh(), count)
            self.assertEqual(restored.unread_count(), 0)
            self.assertEqual(restored.history(*self.key), history)
            row = restored.get(*self.key)
            self.assertEqual(row['requested_at'], requested_at)
            self.assertEqual(row['next_check_at'], 1100 + 86400000)
            self.assertEqual(row['status'], 'waiting_for_quality')
        self.now = row['next_check_at']
        self.assertEqual(restored.due(), [self.key])
        self.store.ingest(local, [dict(found, catalog_quality='LOSSLESS')], territory='US',
                          search_complete=True, observed_at=self.now)
        restored.refresh()
        restored.refresh()
        self.assertEqual(restored.get(*self.key)['decision'], 'recommend')
        self.assertEqual(sum(h['event'] == 'available' for h in restored.history(*self.key)), 1)

    def test_automatic_missing_does_not_create_watches_or_revive_stopped_ones(self):
        self.save()
        self.save(country='CA', complete=False)
        self.save(country='FR', observed=None)
        self.watch.confirm(4, 'FR')
        self.watch.confirm(4, 'FR')
        self.assertEqual(sum(h['event'] == 'requested' for h in self.watch.history(4, 'FR')), 1)
        self.watch.unwatch(4, 'FR')
        only, = self.watch.missing_page()
        self.assertTrue(only['automatic'])
        self.assertEqual(only['territory'], 'US')
        self.assertEqual(self.watch.entries(), [])
        self.watch.db.execute('CREATE TABLE sync_queue(album_id,territory,due)')
        self.watch.db.executemany('INSERT INTO sync_queue VALUES (4,?,9000)', [('US',), ('FR',), ('CA',)])
        self.watch.schedule_missing()
        self.assertEqual(self.watch.missing_page()[0]['next_check_at'], 1400)
        self.assertEqual(dict(self.watch.db.execute('SELECT territory,due FROM sync_queue')),
                         {'US': 1400, 'CA': 9000, 'FR': 9000})
        self.watch.db.execute('UPDATE sync_queue SET due=500')
        self.watch.schedule_missing(*self.key)
        self.assertEqual(self.watch.missing_page()[0]['next_check_at'], 500)
        self.now += 1
        self.save(edition())
        self.watch.schedule_missing()
        self.assertEqual(self.watch.missing_page(), [])

    def test_review_is_not_absence_and_errors_preserve_history(self):
        alternate = edition('HI_RES_LOSSLESS')
        alternate['tracks'][0]['title'] += ' (Live)'
        self.save(alternate)
        self.assertEqual(self.watch.watch(*self.key)['status'], 'review')
        with self.assertRaises(ValueError):
            self.watch.confirm(*self.key)
        self.assertEqual(self.watch.failed(*self.key)['status'], 'error')
        self.assertEqual(self.watch.refresh(), 0)
        self.assertEqual(self.watch.get(*self.key)['reason'], 'check_failed')
        self.assertEqual(self.watch.notifications(), [])

    def test_shared_cooldown_and_deduplication(self):
        self.save()
        self.save(country='CA')
        self.watch.watch(*self.key)
        self.watch.watch(4, 'us')
        self.watch.watch(4, 'CA')
        self.assertEqual(len(self.watch.entries()), 2)
        self.assertEqual(self.watch.due(), [])
        self.now += 400
        self.watch.defer(self.now + 5)
        self.watch.defer(self.now + 1)
        self.now += 3
        self.assertEqual(self.watch.due([self.key]), [])
        self.now += 2
        self.assertEqual(self.watch.due([self.key, self.key]), [(4, 'CA'), self.key])

    def test_late_archive_does_not_reactivate_ceiling(self):
        self.save()
        self.watch.confirm(*self.key)
        self.now += 1000
        latest = self.save(bits=24)
        self.save(edition(), observed=self.now - 1)
        self.watch.refresh()
        current = self.watch.get(*self.key)
        self.assertEqual(current['status'], 'paused')
        self.assertEqual(current['requested_at'], 1000)
        self.assertEqual(self.watch.due([self.key]), [])
        self.assertEqual(self.watch.db.execute(LATEST_SQL).fetchone()[1], latest['snapshot_id'])
        self.now += 1
        self.save()
        self.watch.refresh()
        self.assertEqual(self.watch.get(*self.key)['status'], 'waiting')

    def test_watch_actions_rollback_with_outer_batch(self):
        self.save()
        with self.assertRaises(ValueError), self.store.atomic():
            self.watch.confirm(*self.key)
            self.watch.watch(4, 'CA')
        self.assertEqual(self.watch.history(*self.key), [])
        self.assertEqual(self.watch.entries(), [])

    def test_page_orders_unread_first_and_skips_stopped_watches(self):
        for country in ['US', 'CA', 'DE', 'FR']:
            self.save(country=country)
            self.watch.watch(4, country)
            self.now += 1
        self.watch.unwatch(4, 'DE')
        self.save(edition('HI_RES_LOSSLESS'))
        self.watch.refresh()
        with patch.object(self.watch, 'entries', side_effect=AssertionError('unbounded listing')):
            self.assertEqual(self.watch.unread_count(), 1)
            self.assertEqual([r['territory'] for r in self.watch.page(limit=2)], ['US', 'FR'])
            self.assertEqual([r['territory'] for r in self.watch.page(offset=2, limit=2)], ['CA'])
            self.watch.acknowledge(4, 'US')
            self.assertEqual(self.watch.unread_count(), 0)
            self.assertEqual(self.watch.page(limit=1)[0]['territory'], 'FR')
            with self.assertRaises(ValueError):
                self.watch.page(offset=-1)
