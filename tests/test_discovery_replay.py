"""Offline replay contract with synthetic inputs only."""
import csv
import io
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from zipfile import ZipFile

runner = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'benchmark-discovery.py'))


class DiscoveryReplayTests(unittest.TestCase):
    def test_direct_pair_precedes_prior_and_joined_evidence(self):
        left = dict(id=1, tracks=[dict(title='Song')])
        right = dict(id=2, title='New')
        direct = [dict(library=left, tidal=right)]
        prior = [dict(library=left, tidal=dict(right, title='Old'))]
        discovery = [dict(album_id=i, library=dict(left, id=i), candidates=[dict(id=2)],
                          quality_evidence=[dict(id=2)]) for i in (1, 3)]
        pairs, catalog = runner['assemble'](discovery, direct, prior)
        self.assertEqual(len(pairs), 2)
        self.assertEqual(pairs[1, 2], ('direct', left, right))
        self.assertEqual(pairs[3, 2][0], 'joined')
        self.assertEqual(catalog[2], right)

    def test_truncated_search_and_duplicate_candidates(self):
        left = dict(id=1, title='A', artist='Band', track_count=1, file_count=1,
                    tracks=[dict(disc=1, number=1, title='Track', file_id=5, has_file=True)],
                    files=[dict(id=5, codec='FLAC', bits=16, sample_rate_hz=44100)])
        candidate = dict(id=2, title='A', artist='Band')
        row = dict(album_id=1, library=left, search_complete=True, search_total=2,
                   quality_evidence=[], candidates=[candidate, candidate])
        result, = runner['measure_searches']([left], [row], {})
        self.assertFalse(result['complete_list'])
        self.assertNotIn(result['decision'], ('recommend', 'not_found'))

    def test_old_review_cannot_override_replaced_file(self):
        current = dict(track_count=1, files=[dict(id=5, codec='FLAC', bits=24)])
        old = dict(tracks=[dict(file_id=4)], files=[dict(id=4, codec='MP3')])
        self.assertNotIn('tracks', runner['baseline'](current, {}, old))
        old['tracks'][0]['file_id'] = 5
        result = runner['baseline'](current, {}, old)
        self.assertEqual(result['files'], current['files'])
        self.assertEqual(result['tracks'], old['tracks'])

    def test_export_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'out.csv'
            runner['write_csv'](path, [dict(album='=SUM(1)', title='Normal')])
            with path.open(encoding='utf-8-sig') as f:
                self.assertEqual(next(csv.DictReader(f))['album'], "'=SUM(1)")
        with self.assertRaises(RuntimeError):
            runner['no_network']('socket.connect', ())

    def test_refuses_baseline_drift(self):
        with ZipFile(io.BytesIO(), 'w') as z:
            z.writestr('manifest.json', json.dumps(dict(source_checksum='unexpected')))
            with self.assertRaisesRegex(ValueError, 'Wrong v1'):
                runner['read_inputs'](z)
