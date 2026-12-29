"""Store tests use only synthetic catalog and library inputs."""
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from music_upgrader import offline_discovery as engine
from music_upgrader.offline_store import EvidenceStore, VERSION


def library(bits=16):
    return dict(id=1, artist='Band', title='Record', observed_at=1234,
                tracks=[dict(title='Song', disc=1, number=1, duration_ms=180000, file_id=5)],
                files=[dict(id=5, codec='FLAC', bits=bits, sample_rate_hz=44100)])


def candidate(tid, **changes):
    album = dict(id=tid, artist='Band', title='Record', observed_at=4567,
                 catalog_quality='HI_RES_LOSSLESS', country='US',
                 tracks=[dict(title='Song', disc=1, number=1, duration_ms=180200)])
    return dict(album, **changes)


class OfflineStoreTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'v2.sqlite'
        self.store = self.enterContext(EvidenceStore(self.path))

    def test_refuse_v1_without_writing(self):
        v1 = self.path.with_name('workflow.sqlite')
        db = sqlite3.connect(v1)
        db.executescript('PRAGMA user_version=17; CREATE TABLE runs(id TEXT);')
        db.close()
        original = v1.read_bytes()
        with self.assertRaises(ValueError):
            EvidenceStore(v1)
        self.assertEqual(v1.read_bytes(), original)
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)

    def test_immutable_snapshots_preserve_evidence_and_order(self):
        items = [candidate(9, title='Elsewhere', search_rank=1, evidence_source='summary'),
                 candidate(11, catalog_quality='LOSSLESS', search_rank=2),
                 candidate(14, search_rank=None, evidence_source='direct')]
        result = self.store.ingest(library(), iter(items), territory='us', search_complete=True,
                                   source_complete=True, search_total=3, search_pages=1, observed_at=6789)
        self.assertEqual(result['selected_id'], 14)
        with EvidenceStore(self.path) as reader:
            info = reader.inspect(result['snapshot_id'])
        self.assertEqual(info['library'], library())
        self.assertEqual(info['candidates'], items)
        self.assertEqual(info['territory'], 'US')
        self.assertEqual(info['observed_at'], 6789)
        self.assertEqual([r['position'] for r in info['results']], [1, 2, 3])
        self.assertEqual([r['rank'] for r in info['results']], [None, 2, 1])
        self.assertEqual(info['results'][0]['reason'], 'below_screen')
        self.assertEqual(info['results'][2]['alignment'], [[0, 0, False]])

    def test_cache_version_and_evidence_invalidation(self):
        first = self.store.ingest(library(), [candidate(3)], territory='US')
        sid = first['snapshot_id']
        with patch.object(engine, 'discover', side_effect=AssertionError('unexpected replay')):
            duplicate = self.store.ingest(library(), [candidate(3)], territory='US')
            self.assertTrue(duplicate['cached'])
            self.assertEqual(duplicate['snapshot_id'], sid)
        new = self.store.replay(sid, version='next')
        self.assertFalse(new['cached'])
        self.assertEqual(self.store.inspect(sid)['decision']['version'], VERSION)
        self.assertEqual(self.store.inspect(sid, version='next')['decision']['version'], 'next')
        for c, territory in [(candidate(3, observed_at=9999), 'US'), (candidate(3, country='CA'), 'CA')]:
            self.assertNotEqual(self.store.ingest(library(), [c], territory=territory)['snapshot_id'], sid)
        self.assertEqual(len(list(self.store.snapshot_ids())), 3)
        self.assertEqual(self.store.counts(), dict(snapshots=3, decisions=4, candidates=3))

    def test_skipped_search_does_not_become_absence_on_replay(self):
        def forbidden():
            self.fail('consumed skipped candidate list')
            yield
        result = self.store.ingest(library(24), forbidden(), territory='US', search_complete=True)
        self.assertEqual(result['status'], 'ceiling')
        self.assertTrue(self.store.inspect(result['snapshot_id'])['retrieval_skipped'])
        with patch.object(engine, 'eligibility', return_value='eligible'):
            self.assertEqual(self.store.replay(result['snapshot_id'], version='next')['status'], 'incomplete')

    def test_provenance_and_completeness(self):
        for supplied, source, total, expected in [
                (None, None, None, 'incomplete'), (False, True, 9, 'incomplete'),
                (True, True, 5, 'incomplete'), (True, False, 0, 'incomplete'),
                (True, True, 0, 'not_found')]:
            result = self.store.ingest(library(), [], territory='ZZ', search_complete=supplied,
                                       source_complete=source, search_total=total)
            self.assertEqual(result['status'], expected)
            info = self.store.inspect(result['snapshot_id'])
            self.assertEqual(info['source_complete'], source)
            self.assertEqual(info['search_complete'], supplied)

    def test_batch_rollback_and_limits(self):
        with self.assertRaises(ValueError), self.store.atomic():
            self.store.ingest(library(), [candidate(3)], territory='US')
            self.store.ingest(library(), [candidate(4), candidate(4)], territory='US')
        self.assertEqual(sum(self.store.counts().values()), 0)
        for changes in [dict(search_rank=0), dict(evidence_source='other')]:
            with self.assertRaises(ValueError):
                self.store.ingest(library(), [candidate(5, **changes)], territory='US')
        self.assertEqual(sum(self.store.counts().values()), 0)

    def test_drop_non_music_fields(self):
        left = library()
        left['files'][0]['path'] = 'discard-this'
        left['tracks'][0]['internal'] = 'discard-this'
        self.store.ingest(left, [candidate(3, reason='discard-this')], territory='US')
        self.assertNotIn(b'discard-this', self.path.read_bytes())

    def test_reject_wrong_territory_or_injected_path(self):
        for c in [candidate(2, country='CA'), candidate(2, title='/private/files/audio.flac'),
                  candidate(2, version='https://example.org/data')]:
            with self.assertRaises(ValueError):
                self.store.ingest(library(), [c], territory='US')
        self.assertEqual(sum(self.store.counts().values()), 0)

    def test_paginated_snapshot_index(self):
        with self.store.atomic():
            for aid in range(1, 104):
                self.store.ingest(dict(library(), id=aid), [], territory='US')
        page = self.store.index(limit=1000)
        self.assertEqual(len(page), 100)
        tail = self.store.index(after=page[-1]['cursor'])
        self.assertEqual([row['album_id'] for row in tail], [101, 102, 103])
        self.assertEqual(self.store.index(album_id=103), tail[-1:])
        self.assertEqual(self.store.index(after=tail[-1]['cursor']), [])
        for invalid in [dict(after=-1), dict(limit=0), dict(album_id=-1)]:
            with self.assertRaises(ValueError):
                self.store.index(**invalid)
