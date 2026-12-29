"""Synthetic detached schema-17 fixtures only. No live database or provider."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from music_upgrader.backlog import BacklogService
from music_upgrader.database import migrate
from music_upgrader.offline_migration import rehearse
from music_upgrader.offline_store import EvidenceStore
from music_upgrader.offline_watch import Watchlist
from test_offline_store import library, candidate


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('No network')))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source, self.base, self.out = (root / name for name in ('v1.sqlite', 'base.sqlite', 'copy.sqlite'))
        self.db = self.enterContext(closing(sqlite3.connect(self.source, isolation_level=None)))
        self.db.execute('PRAGMA foreign_keys=ON')
        migrate(self.db)
        self.db.execute("INSERT INTO discovery_scans(id,state,created_at) VALUES('scan','complete',1)")
        with EvidenceStore(self.base) as store:
            for aid in range(1, 6):
                store.ingest(dict(library(24 if aid == 2 else 16), id=aid),
                             [candidate(22)] if aid == 3 else [], territory='US',
                             search_complete=True, observed_at=10, version='prior')
            Watchlist(store).defer(3500)
        self.db.close()

    def change(self, sql, args=()):
        with closing(sqlite3.connect(self.source, isolation_level=None)) as db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute(sql, args)

    def request(self, ref, aid, stamp=100, resolved=None, country='US', release=''):
        self.change("INSERT INTO runs(id,test_run,state,created_at,mode) VALUES(?,0,'planned',1,'metadata_only')", (ref,))
        self.change("""INSERT INTO run_albums(run_id,album_id,position,state)
                       VALUES(?,?,1,'awaiting_confirmation')""", (ref, aid))
        self.change("INSERT INTO tidal_add_requests VALUES(?,?,?,?,?,?,?)",
                    (ref, ref, aid, json.dumps(dict(country=country, label='DO_NOT_COPY')),
                     json.dumps(dict(album_id=aid, musicbrainz_release_id=release)), stamp, resolved))

    def available(self):
        self.request('found', 3, resolved=310)
        for source in ['lidarr', 'tidal']:
            self.change("""INSERT INTO review_snapshots(id,run_id,album_id,source,source_entity_id,country,
                           schema_version,canonical_json,content_hash,observed_at)
                           VALUES(?,'found',3,?,22,'US',1,'{}','hash',150)""", (source, source))
        self.change("""INSERT INTO edition_confirmations(id,run_id,album_id,revision,library_snapshot_id,
                       tidal_snapshot_id,edition_intent,decision,reason,request_json,created_at)
                       VALUES('confirmation','found',3,1,'lidarr','tidal','same_edition','confirmed','','{}',290)""")
        self.change("UPDATE run_albums SET state='confirmed',confirmation_id='confirmation' WHERE album_id=3")
        self.change("""INSERT INTO tidal_watch(request_id,checked_at,outcome,confirmation_id)
                       VALUES('found',300,'available','confirmation')""")

    def run_copy(self, output=None, base=None):
        return rehearse(self.source, base or self.base, territory='US', output=output, now_ms=1000)

    def test_dry_run_duplicate_history_unread_ceiling_and_final_delta(self):
        self.request('early', 1, resolved=150)
        self.request('late', 1, 200, country='United States of America')
        self.change("INSERT INTO tidal_watch(request_id,checked_at,outcome) VALUES('late',250,'error')")
        self.request('ceiling', 2)
        self.available()
        self.change('UPDATE catalog_control SET blocked_until=2000,next_request_at=5000,backoff_level=2')
        self.change('INSERT INTO discovery_schedule VALUES(1,7100)')
        self.change("INSERT INTO discovery_failures(scan_id,album_id,next_retry_at) VALUES('scan',1,5500)")
        original = self.source.read_bytes(), self.base.read_bytes()
        dry = self.run_copy()
        self.assertFalse(dry['published'])
        self.assertEqual((dry['mapped'], dry['watch_keys'], dry['visible_albums']), (4, 3, 5))
        done = self.run_copy(self.out)
        self.assertTrue(done['published'])
        self.assertEqual(original, (self.source.read_bytes(), self.base.read_bytes()))
        self.assertNotIn(b'DO_NOT_COPY', self.out.read_bytes())
        with EvidenceStore(self.out) as store:
            watches = Watchlist(store)
            self.assertEqual(watches.unread_count(), 1)
            self.assertEqual(watches.get(2, 'US')['status'], 'paused')
            self.assertEqual(watches.get(1, 'US')['next_check_at'], 250 + 3600000)
            self.assertEqual(watches.get(1, 'US')['requested_at'], 200)
            self.assertEqual([r['at'] for r in watches.history(1, 'US')], [250, 200, 150, 100])
            self.assertEqual(done['cooldown_until'], 5000)
            self.assertEqual(store._db.execute('SELECT next_retry_at FROM v1_deadlines').fetchone(), (5500,))
            self.assertEqual(store._db.execute('SELECT discovery_due FROM watch_settings').fetchone(), (7100,))
            self.assertEqual(store._db.execute('SELECT backoff_level FROM discovery_settings').fetchone(), (2,))
            self.assertEqual(watches.get(3, 'US')['notified_at'], 300)
        self.change("UPDATE tidal_watch SET acknowledged_at=600 WHERE request_id='found'")
        delta = self.out.with_name('delta.sqlite')
        result = self.run_copy(delta, self.out)
        self.assertEqual(result['watch_events'], done['watch_events'] + 1)
        with EvidenceStore(delta) as store:
            item = Watchlist(store).get(3, 'US')
            self.assertFalse(item['active'])
            self.assertEqual(item['acknowledged_at'], 600)

    def test_unmapped_territory_release_and_pending_work_block_publication(self):
        self.request('unknown', 99)
        self.request('country', 2, country='unrecognized')
        self.request('changed', 1, release='another-release')
        self.available()
        self.change("INSERT INTO download_authorizations VALUES('auth','found',NULL,'{}','running',101)")
        self.change("""INSERT INTO download_jobs(id,authorization_id,run_id,album_id,confirmation_id,state)
                       VALUES('job','auth','found',3,'confirmation','queued')""")
        result = self.run_copy(self.out)
        reasons = {x[0] for x in result['issues']}
        self.assertTrue({'unmapped_request','unverified_request_identity','release_changed',
                         'unfinished_download_jobs'} <= reasons)
        self.assertFalse(self.out.exists())

    def test_snooze_and_stale_catalog_conclusions(self):
        self.change("INSERT INTO backlog_batches(id,scan_id,country,created_at) VALUES('b','scan','US',1)")
        for aid, action in enumerate(['snooze', 'no_match', 'no_lossless'], 1):
            item = dict(library=dict(library(), id=aid))
            self.change("INSERT INTO discovery_items VALUES('scan',?,'ready',?)", (aid, json.dumps(item)))
            self.change("""INSERT INTO backlog_resolutions(album_id,country,decision,fingerprint,
                           details_json,batch_id,created_at,expires_at) VALUES(?,'US',?,?,'{}','b',20,3000)""",
                        (aid, action, BacklogService(None).fingerprint(item)))
        result = self.run_copy(self.out)
        self.assertEqual(result['backlog'], {'suppressed':1, 'recheck_catalog':2})
        with EvidenceStore(self.out) as store:
            self.assertEqual(store._db.execute('SELECT album_id,until_ms FROM catalog_suppressions').fetchall(),
                             [(1,3000)])

        self.change("UPDATE backlog_batches SET undone_at=999 WHERE id='b'")
        delta = self.out.with_name('undo.sqlite')
        self.assertTrue(self.run_copy(delta, self.out)['published'])
        with EvidenceStore(delta) as store:
            self.assertEqual(store._db.execute('SELECT count(*) FROM catalog_suppressions').fetchone()[0], 0)

    def test_watch_and_discovery_preferences_survive_restart(self):
        self.request('pref', 1)
        for name, value in [('tidal_watch', dict(enabled=False, hours=12)),
                            ('discovery', dict(request_spacing_seconds=8))]:
            self.change('INSERT INTO preferences VALUES(?,?)', (name, json.dumps(value)))
        self.assertTrue(self.run_copy(self.out)['published'])
        with EvidenceStore(self.out) as store:
            watches = Watchlist(store)
            self.assertFalse(watches.enabled)
            self.assertEqual(watches.interval, 12 * 3600000)
            self.assertIsNone(watches.get(1, 'US')['next_check_at'])
            config, = store._db.execute('SELECT config FROM discovery_settings').fetchone()
            self.assertEqual(json.loads(config)['request_spacing_seconds'], 8)

    def test_recover_only_verified_missing_library_links(self):
        self.request('verified', 6, release='mb')
        lib = dict(library(), id=6, file_count=1, track_count=1)
        tracks = lib.pop('tracks')
        with EvidenceStore(self.base) as store:
            store.ingest(lib, [], territory='US')
        tracks[0]['has_file'] = True
        saved = dict(lib, tracks=tracks, complete=True, tracked_release=dict(foreignReleaseId='mb'))
        self.change("INSERT INTO edition_matches(run_id,album_id,result_json) VALUES('verified',6,?)",
                    (json.dumps(dict(library=saved)),))
        self.change("INSERT INTO lidarr_albums(album_id,artist_id,summary_json,files_json) VALUES(6,1,?,?)",
                    (json.dumps(lib), json.dumps(lib['files'])))
        self.assertTrue(self.run_copy(self.out)['repeat_verified'])
        with EvidenceStore(self.out) as store:
            watch = Watchlist(store).get(6, 'US')
            self.assertEqual(watch['status'], 'waiting')
            proof = store.inspect(watch['snapshot_id'])
            self.assertIsNone(proof['observed_at'])
            self.assertEqual(proof['library']['tracks'], tracks)
        self.change('UPDATE lidarr_albums SET files_json=?', (json.dumps([dict(id=9)]),))
        self.assertIn('release_changed', [issue[0] for issue in self.run_copy()['issues']])

    def test_keep_current_is_bound_to_snapshot_not_a_permanent_hold(self):
        self.change("INSERT INTO backlog_batches(id,scan_id,country,created_at) VALUES('b','scan','US',1)")
        item = dict(library=library())
        self.change("INSERT INTO discovery_items VALUES('scan',1,'ready',?)", (json.dumps(item),))
        self.change("""INSERT INTO backlog_resolutions(album_id,country,decision,fingerprint,
                       details_json,batch_id,created_at) VALUES(1,'US','keep_current',?,'{}','b',20)""",
                    (BacklogService(None).fingerprint(item),))
        self.assertEqual(self.run_copy(self.out)['backlog'], {'retained': 1})
        with EvidenceStore(self.out) as store:
            self.assertEqual(store._db.execute('SELECT count(*) FROM catalog_suppressions').fetchone(), (0,))
            self.assertTrue(store._db.execute('SELECT snapshot_id FROM v1_backlog').fetchone()[0])
        item['library']['files'][0]['id'] = 8
        self.change("UPDATE discovery_items SET result_json=?", (json.dumps(item),))
        self.assertEqual(self.run_copy(base=self.out)['backlog'], {'recheck_changed': 1})

    def test_closed_job_must_have_finished_cleanup_if_held(self):
        self.available()
        self.change("INSERT INTO download_authorizations VALUES('auth','found',NULL,'{}','complete',101)")
        self.change("""INSERT INTO download_jobs(id,authorization_id,run_id,album_id,confirmation_id,state)
                       VALUES('job','auth','found',3,'confirmation','complete')""")
        self.assertFalse(self.run_copy()['ready'])
        self.change("UPDATE runs SET lifecycle='abandoned'")
        self.assertEqual(self.run_copy()['jobs'], {'closed_without_decision': 1})
        self.change("UPDATE download_jobs SET state='held'")
        self.change("""INSERT INTO import_decisions(job_id,decision,decided_at,state,cleanup_state)
                       VALUES('job','rejected',120,'rejected','pending')""")
        self.assertFalse(self.run_copy()['ready'])
        self.change("UPDATE import_decisions SET cleanup_state='complete'")
        self.assertEqual(self.run_copy()['jobs'], {'closed_held_cleaned': 1})

    def test_cli_dry_run_and_explicit_new_destination(self):
        self.request('cli', 1, country='')
        cmd = [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/rehearse-migration.py'),
               '--detached-v1', str(self.source), '--detached-v2', str(self.base), '--territory', 'US']
        result = json.loads(subprocess.check_output(cmd))
        self.assertTrue(result['repeat_verified'])
        self.assertFalse(result['published'])
        result = json.loads(subprocess.check_output(cmd + ['--output', str(self.out)]))
        self.assertTrue(result['published'])
        self.assertEqual(self.out.stat().st_mode & 0o077, 0)
        self.assertEqual(result['output_sha256'], hashlib.sha256(self.out.read_bytes()).hexdigest())

    def test_recovery_restores_baseline_and_preserves_post_cutover_state(self):
        self.available()
        self.run_copy(self.out)
        prior = self.out.read_bytes()
        with EvidenceStore(self.out) as store:
            w = Watchlist(store, clock=lambda: 800)
            w.watch(4, 'US')
            w.acknowledge(3, 'US')
            w.defer(9900)
        archive = self.out.with_name('recovery.sqlite')
        shutil.copyfile(self.out, archive)
        self.out.write_bytes(prior)
        self.assertEqual(hashlib.sha256(self.out.read_bytes()).digest(), hashlib.sha256(prior).digest())
        with EvidenceStore(archive) as store:
            self.assertEqual(store._db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            w = Watchlist(store, clock=lambda: 900)
            self.assertTrue(w.get(4,'US')['active'])
            self.assertEqual(w.get(3,'US')['acknowledged_at'], 800)
            self.assertFalse(w.due([(5,'US')]))
        self.change("UPDATE tidal_watch SET acknowledged_at=901 WHERE request_id='found'")
        self.assertIn('watch_conflict', [issue[0] for issue in self.run_copy(base=archive)['issues']])

    def test_reject_sidecars_schema_drift_and_existing_destinations(self):
        with self.assertRaises(FileExistsError):
            self.run_copy(self.base)
        sidecar = Path(str(self.source)+'-wal')
        sidecar.touch()
        with self.assertRaises(ValueError):
            self.run_copy()
        sidecar.unlink()
        self.change('PRAGMA user_version=16')
        with self.assertRaises(ValueError):
            self.run_copy()
