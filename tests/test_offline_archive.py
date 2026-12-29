"""Synthetic checks for the private evidence import path."""
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from zipfile import ZipFile

from music_upgrader import track_matching
from music_upgrader.offline_archive import archived_candidates, complete_list
from music_upgrader.offline_store import EvidenceStore, VERSION

run = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'offline-discovery.py'))['run']


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'private.sqlite'
        self.zip = self.db.with_suffix('.zip')
        self.library = dict(id=1, artist='Artist', title='Album', files=[
            dict(id=7, codec='FLAC', bits=16, sample_rate_hz=44100)])
        self.search = dict(album_id=1, search_total=1, search_complete=True, last_checked_at=45,
                           candidates=[dict(id=9, artist='Artist', title='Album')],
                           quality_evidence=[dict(id=9, catalog_quality='HI_RES_LOSSLESS')],
                           library=dict(tracks=[dict(title='Song', disc=1, number=1, file_id=7)]))

    def archive(self, **changes):
        rows = {'library': [self.library], 'discovery': [self.search], 'pairs': [],
                'prior-calibration': []}
        rows.update(changes)
        files = {}
        with ZipFile(self.zip, 'w') as z:
            for name, records in rows.items():
                data = ''.join(json.dumps(r) + '\n' for r in records).encode()
                files[name + '.jsonl'] = dict(sha256=hashlib.sha256(data).hexdigest())
                z.writestr(name + '.jsonl', data)
            checksum = hashlib.sha256(Path(track_matching.__file__).read_bytes()).hexdigest()
            z.writestr('manifest.json', json.dumps(dict(source_checksum=checksum, files=files)))

    def command(self, action='load', **args):
        return run(SimpleNamespace(db=self.db, action=action, archive=self.zip, territory='US', **args))

    def test_reload_replay_and_inspect(self):
        tidal = dict(id=9, country='US', tracks=[dict(title='Song', disc=1, number=1)])
        self.archive(pairs=[dict(library=dict(id=1), tidal=tidal)])
        first = self.command()
        self.assertEqual(first['statuses'], {'recommend': 1})
        second = self.command()
        self.assertEqual(first['stored'], second['stored'])
        self.assertEqual(second['cached'], 1)
        self.zip.unlink()
        self.assertEqual(self.command('replay')['cached'], 1)
        item, = self.command('index', after=0, limit=10, album_id=1)
        saved = self.command('inspect', snapshot=item['snapshot_id'], version=VERSION)
        self.assertEqual(saved['decision']['selected_id'], 9)
        self.assertEqual(saved['candidates'][0]['evidence_source'], 'direct')
        self.assertEqual(saved['candidates'][0]['search_rank'], 1)
        self.assertEqual(saved['observed_at'], 45)

    def test_distinguish_missing_list_from_missing_track_evidence(self):
        self.archive()
        self.assertEqual(self.command()['statuses'], {'incomplete': 1})
        self.archive(discovery=[dict(self.search, search_total=4)])
        self.assertEqual(self.command()['stored']['snapshots'], 2)
        with EvidenceStore(self.db) as store:
            a, b = [store.inspect(key) for key in store.snapshot_ids()]
            self.assertTrue(b['source_complete'])
            self.assertEqual(a['decision']['reason'], 'candidate_incomplete')
            self.assertEqual(b['decision']['reason'], 'search_incomplete')

    def test_quality_only_summary_is_never_first_search_hit(self):
        row = dict(self.search, candidates=[])
        self.assertFalse(complete_list(row))
        item, = archived_candidates(row, {})
        self.assertIsNone(item['search_rank'])
        self.assertEqual(item['evidence_source'], 'summary')

    def test_bad_late_record_rolls_back_whole_import(self):
        self.archive(library=[self.library, dict(self.library, id=-1)])
        with self.assertRaises(ValueError):
            self.command()
        with EvidenceStore(self.db) as store:
            self.assertEqual(store.counts()['snapshots'], 0)

    def test_mixed_territory_input_fails_closed(self):
        self.archive(pairs=[dict(library=dict(id=1), tidal=dict(id=9, country='GB'))])
        with self.assertRaisesRegex(ValueError, 'territory'):
            self.command()

    def test_inventory_only_is_not_a_negative(self):
        self.archive(discovery=[])
        self.assertEqual(self.command()['statuses'], {'unknown': 1})
