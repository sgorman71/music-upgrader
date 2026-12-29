"""Detached watch lifecycle with a fake clock, no live clients or workers."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from music_upgrader.offline_store import EvidenceStore
from music_upgrader.offline_watch import LATEST_SQL, Watchlist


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

    def test_notification_independent_of_upgrade_and_once_per_transition(self):
        self.save()
        self.watch.confirm(*self.key)
        self.now += 1
        self.save(edition())
        self.assertEqual(self.watch.refresh(), 1)
        self.assertEqual(self.watch.refresh(), 0)
        alert, = self.watch.notifications()
        self.assertEqual(alert['decision'], 'no_upgrade')
        self.assertEqual(alert['status'], 'available')
        self.assertIsNone(alert['next_check_at'])
        self.watch.acknowledge(*self.key)
        self.watch.acknowledge(*self.key)
        self.now += 1
        self.save(edition('HI_RES_LOSSLESS'))
        self.watch.refresh()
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
        self.assertEqual(len(self.watch.notifications()), 1)
        self.assertEqual(sum(h['event'] == 'available' for h in self.watch.history(*self.key)), 2)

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
        self.save(edition())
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
