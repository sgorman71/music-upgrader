"""Warning-only editions may download, but require complete, verified audio to import."""
import shutil
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from werkzeug.security import generate_password_hash

from m4_fixtures import MetadataFixture
from music_upgrader.acquisition import AcquisitionService
from music_upgrader.edition_matching import match_editions
from music_upgrader.imports import ImportService
from music_upgrader.planning import PlanningError, PlanningService
from music_upgrader.web import create_app, quality_summary
from music_upgrader.workflow import Service


class WarningMetadata(MetadataFixture):
    """Twelve MP3 baselines, one unavailable track and two explicit-label differences."""
    def library_snapshot(self, aid, refresh=False):
        result = super().library_snapshot(aid, refresh)
        result.update(track_count=12, file_count=12, disc_count=1)
        result['tracks'] = [dict(result['tracks'][0], id=100+i, file_id=200+i,
                                 number=i, title=f'Track {i}') for i in range(1, 13)]
        result['files'] = [dict(result['files'][0], id=200+i, codec='MP3', bits=None)
                           for i in range(1, 13)]
        return result

    def tidal_snapshot(self, tid, refresh=False):
        result = super().tidal_snapshot(tid, refresh)
        result.update(title='Album 1', track_count=12, issues=['Catalog availability is unproven'])
        result['tracks'] = [dict(result['tracks'][0], id=300+i, number=i, title=f'Track {i}',
                                 available=i != 2, explicit=i in (5, 8)) for i in range(1, 13)]
        return result

    def search_editions(self, query, offset=0):
        return {'items': [self.tidal_snapshot(11)], 'total': 1}


class WarningPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.service = Service(self.root / 'state.sqlite')
        self.metadata = WarningMetadata()
        self.planning = PlanningService(self.service, self.metadata)
        self.plan = self.planning.create_plan([1])

    def confirm(self, decision='confirmed'):
        preview = self.planning.preview_edition(self.plan['id'], 1, 11)
        result = self.planning.confirm_edition(self.plan['id'], 1, preview['snapshot_id'],
                                               preview['revision'], 'same_edition', decision=decision)
        return result['albums'][0]

    def test_warnings_allow_confirmation_and_download_submission(self):
        album = self.confirm()
        self.assertEqual(album['state'], 'confirmed')
        self.assertEqual(album['confirmation']['blockers'], [])
        warnings = album['confirmation']['warnings']
        self.assertEqual(len(warnings), 3)
        for position in (2, 5, 8):
            self.assertTrue(any(f'Track 1/{position} — Track {position}:' in warning for warning in warnings))
        self.assertFalse(album['confirmation']['tidal']['tracks'][1]['available'])
        workspace = self.root / 'worker'
        workspace.mkdir()
        calls = []
        worker = SimpleNamespace(workspace=workspace, local_test_worker=True,
                                 readiness=lambda: {'ready': True, 'max_attempt_bytes': 1000000,
                                                    'budget_roots': [str(workspace)]},
                                 submit=lambda payload: calls.append(payload) or {'id': 'job'})
        acquisition = AcquisitionService(self.service, self.planning, worker)
        self.assertEqual(acquisition.status(self.plan['id'])['summary']['ready'], 1)
        acquisition.start(self.plan['id'])
        acquisition.step()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['tidal_album_id'], 11)

    def test_keep_for_review_requires_explicit_reconfirmation(self):
        self.assertEqual(self.confirm('review_required')['state'], 'review_required')
        self.assertEqual(self.planning.plan(self.plan['id'])['albums'][0]['state'], 'review_required')
        self.assertEqual(self.confirm()['state'], 'confirmed')
        with self.service.connect() as db:
            decisions = [row[0] for row in db.execute('SELECT decision FROM edition_confirmations ORDER BY revision')]
        self.assertEqual(decisions, ['review_required', 'confirmed'])

    def test_automatic_matching_retains_warnings_without_rejecting_edition(self):
        result = match_editions(SimpleNamespace(planning=self.planning), self.metadata,
                                self.metadata.library_snapshot(1))
        self.assertEqual(result['state'], 'matched')
        candidate = result['matching_diagnostics']['candidates'][0]
        self.assertEqual(candidate['reasons'], [])
        self.assertEqual(len(candidate['warnings']), 3)

    def test_false_and_unknown_album_and_track_availability_are_warnings(self):
        for available in (False, None):
            with self.subTest(available=available):
                tidal = self.metadata.tidal_snapshot(11)
                tidal['available'] = available
                tidal['tracks'][1]['available'] = available
                comparison = self.planning.compare(self.metadata.library_snapshot(1), tidal)
                self.assertFalse(comparison['requires_review'])
                status = 'unavailable' if available is False else 'unknown'
                self.assertTrue(any(f'Album: catalog streaming availability is {status}' in w for w in comparison['warnings']))
                self.assertTrue(any(f'Track 1/2 — Track 2: catalog streaming availability is {status}' in w for w in comparison['warnings']))

    def test_warning_does_not_hide_structural_or_audio_mode_blockers(self):
        for change in ('missing', 'duplicate', 'atmos', 'version', 'lossy'):
            with self.subTest(change=change):
                tidal = self.metadata.tidal_snapshot(11)
                if change == 'missing':
                    tidal['tracks'].pop()
                elif change == 'duplicate':
                    tidal['tracks'][1]['number'] = 1
                elif change == 'atmos':
                    tidal['tracks'][0]['audio_modes'] = ['DOLBY_ATMOS']
                elif change == 'version':
                    tidal['version'] = 'Remastered'
                else:
                    tidal['tracks'][0]['catalog_quality'] = 'HIGH'
                comparison = self.planning.compare(self.metadata.library_snapshot(1), tidal)
                self.assertTrue(comparison['requires_review'])
                self.assertTrue(comparison['blockers'])
                self.assertTrue(comparison['warnings'])

    def test_web_and_api_show_warnings_and_track_flags(self):
        self.confirm()
        client = create_app(self.service, 'fixture-session', generate_password_hash('fixture-password'),
                            'fixture-token', metadata=self.metadata).test_client()
        headers = {'Authorization': 'Bearer fixture-token'}
        prefix = f"/plans/{self.plan['id']}"
        html = client.get(prefix + '/albums/1/editions/11', headers=headers).text
        for label in ('Warnings — do not block downloads', 'Track 1/2 — Track 2:',
                      'Explicit: Yes', 'Explicit: No', 'Streaming availability: Unavailable',
                      'Lossy (bit depth not applicable)', 'Every imported track must pass audio verification'):
            self.assertIn(label, html)
        self.assertNotIn('Unknown bit', html)
        html = client.get(prefix, headers=headers).text
        self.assertIn('Download warnings (3)', html)
        self.assertNotIn('review blocked readiness', html)
        confirmation = client.get('/api/v1' + prefix, headers=headers).json['albums'][0]['confirmation']
        self.assertEqual(confirmation['blockers'], [])
        self.assertEqual(len(confirmation['warnings']), 3)
        self.assertIn('Library and Tidal explicit/clean track labels differ.', confirmation['issues'])
        quality = quality_summary([{'baseline': self.metadata.library_snapshot(1)['files'][0]}], 'baseline')
        self.assertIn('bit depth not applicable', quality)
        self.assertNotIn('unknown bit depth', quality)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'Requires full audio decoding')
    def test_warning_editions_still_require_complete_decodable_lossless_stereo_audio(self):
        self.confirm()
        # Each scenario uses a fresh service because an authorized album is attempted once.
        for scenario in ('complete', 'incomplete', 'corrupt', 'mono'):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                service = Service(root / 'state.sqlite')
                planning = PlanningService(service, WarningMetadata())
                plan = planning.create_plan([1])
                preview = planning.preview_edition(plan['id'], 1, 11)
                planning.confirm_edition(plan['id'], 1, preview['snapshot_id'], preview['revision'], 'same_edition')
                workspace = root / 'staging'
                workspace.mkdir()
                entries = []
                for number in range(1, 12 if scenario == 'incomplete' else 13):
                    path = workspace / f'{number}.wav'
                    with wave.open(str(path), 'wb') as audio:
                        audio.setnchannels(1 if scenario == 'mono' else 2)
                        audio.setsampwidth(2)
                        audio.setframerate(44100)
                        audio.writeframes(b'\0' * 400)
                    if scenario == 'corrupt' and number == 2:
                        path.write_bytes(b'not an audio file')
                    entries.append({'relative_path': path.name, 'provider_track_id': 300+number})
                worker = SimpleNamespace(workspace=workspace, shared_staging=True,
                                         readiness=lambda: {'ready': True, 'max_attempt_bytes': 1000000,
                                                            'budget_roots': [str(workspace)]},
                                         submit=lambda payload: {'id': 'job'},
                                         observe=lambda identity: {'state': 'complete', 'writer_complete': True,
                                                                   'workspace': str(workspace), 'tracks': entries,
                                                                   'policy_evidence': {'stereo': True, 'no_atmos': True}})
                acquisition = AcquisitionService(service, planning, worker)
                acquisition.start(plan['id'])
                acquisition.step()
                acquisition.step()
                job = acquisition.status(plan['id'])['jobs'][0]
                report = job['report']
                self.assertEqual(report['outcome'], 'eligible' if scenario == 'complete' else 'review_required')
                if scenario == 'complete':
                    self.assertEqual(len(report['tracks']), 12)
                    self.assertTrue(all(t['delivered']['decode_status'] == 'complete' for t in report['tracks']))
                else:
                    client = SimpleNamespace(submit=lambda files: self.fail('Unverified audio must not reach Lidarr'))
                    imports = ImportService(service, planning, client, staging=workspace)
                    with self.assertRaisesRegex(PlanningError, 'Verified eligible files required'):
                        imports.accept(job['id'])
                    if scenario == 'incomplete':
                        self.assertIn('coverage_incomplete', report['reasons'])
                        selected = imports.selected_evidence(job['id'], partial=True)
                        self.assertEqual(len(selected[3]), 11)
                    else:
                        reason = 'decode_not_complete' if scenario == 'corrupt' else 'stereo_not_proven'
                        self.assertTrue(any(reason in track['reasons'] for track in report['tracks']))
