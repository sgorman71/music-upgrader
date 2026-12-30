"""Exercise persisted user decisions against actual immutable matcher results."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from music_upgrader.offline_choices import WEEK, choices, choose, initialize_choices, latest_id
from music_upgrader.offline_store import EvidenceStore
from test_offline_store import library, candidate


class ChoiceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'offers.sqlite'
        self.store = self.enterContext(EvidenceStore(self.path))
        initialize_choices(self.store)
        self.clock = 0
        self.ambiguous = candidate(40, title='Record (Live)')

    def save(self, *items, lib=None, complete=True, territory='US'):
        self.clock += 1
        self.sid = self.store.ingest(lib or library(), items, territory=territory,
                                     observed_at=self.clock, search_complete=complete)['snapshot_id']
        return self.read()

    def read(self, now=100):
        return choices(self.store, self.store.inspect(self.sid), now=now)

    def submit(self, action, target):
        choose(self.store, self.sid, action, target, self.read()['revision'], now=100)
        return self.read()

    def test_rank_two_review_accept_persists_and_undo_restores(self):
        state = self.save(candidate(1, catalog_quality='LOSSLESS'), self.ambiguous)
        self.assertEqual(state['review']['rank'], 2)
        self.assertIsNone(state['upgrade'])
        accepted = self.submit('accept', '40')
        self.assertEqual(accepted['upgrade']['album']['id'], 40)
        with EvidenceStore(self.path) as other:
            initialize_choices(other)
            self.assertEqual(choices(other, other.inspect(self.sid), now=100), accepted)
        restored = self.submit('undo', accepted['history'][0]['id'])
        self.assertIsNone(restored['upgrade'])
        self.assertEqual(restored['review']['tidal_id'], 40)

    def test_superseded_evidence_and_stale_decision_conflict(self):
        state = self.save(self.ambiguous)
        first = self.sid
        self.save(self.ambiguous)
        self.assertEqual(latest_id(self.store, first), self.sid)
        with self.assertRaises(ValueError):
            choose(self.store, first, 'accept', '40', state['revision'])
        revision = self.read()['revision']
        self.submit('reject', 40)
        with self.assertRaises(ValueError):
            choose(self.store, self.sid, 'accept', 40, revision)
        self.assertEqual(len(self.read()['history']), 1)

    def test_keep_offers_alternative_and_scope(self):
        self.save(candidate(1), candidate(2))
        self.assertEqual(self.submit('keep', 1)['upgrade']['tidal_id'], 2)
        self.assertIsNone(self.save(candidate(1, title='RECORD!'))['upgrade'])
        self.assertTrue(self.save(candidate(1, country='CA'), territory='CA')['upgrade'])
        self.assertTrue(self.save(candidate(1), lib=dict(library(), files=[dict(id=5, codec='MP3')]))['upgrade'])

    def test_reject_identity_survives_cosmetic_change_and_not_recording_change(self):
        self.save(self.ambiguous)
        self.assertIsNone(self.submit('reject', 40)['review'])
        self.assertIsNone(self.save(candidate(40, title='RECORD (live)'))['review'])
        self.assertTrue(self.save(candidate(40, title='Record (demo)'))['review'])

    def test_snooze_and_expire(self):
        self.save(self.ambiguous)
        self.assertIsNone(self.submit('skip', 40)['review'])
        self.assertIsNone(self.read(100 + WEEK - 1)['review'])
        self.assertTrue(self.read(100 + WEEK)['review'])

    def test_review_only_if_higher_or_no_confirmed_gain(self):
        lossy = dict(library(), files=[dict(id=5, codec='AAC')])
        state = self.save(candidate(1, catalog_quality='LOSSLESS'), self.ambiguous, lib=lossy)
        self.assertEqual(state['upgrade']['tidal_id'], 1)
        self.assertEqual(state['review']['tidal_id'], 40)
        self.assertEqual(self.submit('accept', 40)['upgrade']['tidal_id'], 40)
        self.assertIsNone(self.save(candidate(1), candidate(22, version='Live'))['review'])

    def test_uncertain_partial_requires_strong_overlap_and_quality_gain(self):
        from test_offline_discovery import release, edition
        songs = ['Alpha', 'Beta', 'Gamma', 'Delta', 'Echo', 'Foxtrot']
        lib = release(songs)
        for count, expected in [(3, False), (4, True)]:
            item = edition(songs=songs[:count])
            state = self.save(item, lib=lib)
            self.assertEqual(bool(state['review']), expected)
            self.assertIsNone(state['upgrade'])
            self.assertIsNone(self.save(dict(item, catalog_quality='LOSSLESS'), lib=lib)['review'])
            self.assertIsNone(self.save(dict(item, stream_ready=False), lib=lib)['review'])

    def test_missing_conflicting_or_unverified_not_actionable(self):
        lib = dict(library(), musicbrainz_release_group_id='f0000000-0000-4000-8000-000000000001')
        for album in (candidate(2, catalog_quality='HIGH'),
                      candidate(2, musicbrainz_release_group_id='f0000000-0000-4000-8000-000000000002'),
                      candidate(2, tracks=[]), candidate(2, stream_ready=False),
                      candidate(2, tracks=[dict(title='XYZ', disc=1, number=1)])):
            with self.subTest(album=album):
                self.assertFalse(self.save(album, lib=lib)['alternatives'])
                with self.assertRaises(ValueError):
                    self.submit('accept', 2)
        self.assertFalse(self.save(candidate(2), complete=False)['alternatives'])
        self.assertFalse(self.save(candidate(2), lib=library(24))['alternatives'])

    def test_mixed_album_requires_track_evidence_and_no_downgrade(self):
        lib = library()
        lib['files'].append(dict(id=6, codec='AAC'))
        lib['tracks'].append(dict(title='Final', disc=1, number=2, file_id=6))
        album = candidate(1, catalog_quality='LOSSLESS')
        album['tracks'].append(dict(title='Final', disc=1, number=2))
        self.assertFalse(self.save(album, lib=lib)['alternatives'])
        for t in album['tracks']:
            t['catalog_quality'] = 'LOSSLESS'
        self.assertTrue(self.save(album, lib=lib)['upgrade'])
        lib['files'][0]['bits'] = 24
        self.assertFalse(self.save(album, lib=lib)['alternatives'])

    def test_legacy_keep_is_scoped_and_reversible(self):
        self.save(candidate(1))
        db = self.store._db
        db.execute('CREATE TABLE v1_backlog(snapshot_id TEXT, decision TEXT, disposition TEXT)')
        db.execute("INSERT INTO v1_backlog VALUES (?, 'keep_current', 'retained')", (self.sid,))
        self.assertTrue(self.read()['kept'])
        self.assertIsNone(self.read()['upgrade'])
        self.assertEqual(self.submit('undo', 'legacy')['upgrade']['tidal_id'], 1)
        self.assertFalse(self.read()['kept'])

    def test_legacy_snooze_suppresses_and_undo_releases_scheduler(self):
        self.save(candidate(1))
        db = self.store._db
        db.execute('CREATE TABLE catalog_suppressions(album_id,territory,snapshot_id,until_ms)')
        db.execute("INSERT INTO catalog_suppressions VALUES (1,'US',?,200)", (self.sid,))
        self.assertIsNone(self.read()['upgrade'])
        self.assertTrue(self.read(200)['upgrade'])
        self.assertTrue(self.submit('undo', 'snooze')['upgrade'])
        self.assertIsNone(db.execute('SELECT 1 FROM catalog_suppressions').fetchone())

    def test_portal_rank_two_target_and_stale_post(self):
        from music_upgrader.offline_portal import create_portal
        app = create_portal(self.path, edition='https://example.invalid/album/{id}')
        app.testing = True
        client = app.test_client()
        state = self.save(candidate(1, catalog_quality='LOSSLESS'), self.ambiguous)
        form = dict(csrf=app.jinja_env.globals['csrf'], target='40', revision=state['revision'])
        endpoint = '/choice/' + self.sid + '/'
        for bad in ({}, dict(form, csrf='bad')):
            self.assertEqual(client.post(endpoint + 'accept', data=bad).status_code, 403)
        self.assertFalse(self.read()['history'])
        self.assertEqual(client.post(endpoint + 'accept', data=form).status_code, 303)
        for path in ('/', '/album/' + self.sid):
            html = client.get(path)
            self.assertEqual(html.status_code, 200)
            self.assertIn('https://example.invalid/album/40', html.text)
            self.assertNotIn('https://example.invalid/album/1"', html.text)
        result = client.post(endpoint + 'reject', data=form)
        self.assertEqual(result.status_code, 303)
        self.assertIn('changed=1', result.location)
        self.assertEqual(self.read()['upgrade']['tidal_id'], 40)
