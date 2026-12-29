"""Synthetic alternate-release, identification and complete-import regressions."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from m4_fixtures import MetadataFixture
from music_upgrader.acquisition import AcquisitionService
from music_upgrader.backlog import BacklogService
from music_upgrader.edition_matching import match_editions
from music_upgrader.imports import ImportService, ImportReviewRequired
from music_upgrader.planning import PlanningService, PlanningError
from music_upgrader.policy import evaluate_track
from music_upgrader.track_matching import alignment, candidate_score, track_key
from music_upgrader.workflow import Service


class ExpandedMetadata(MetadataFixture):
    def library_snapshot(self, aid, refresh=False):
        library = super().library_snapshot(aid, refresh)
        library.update(artist='Band', title='First Album', release_date='2006-01-01', track_count=2)
        library['tracks'] = [dict(library['tracks'][0], id=i, number=i, file_id=i, title=title)
                             for i, title in enumerate(['All Right', 'Second Song'], 1)]
        library['files'] = [dict(library['files'][0], id=i, codec='mp3' if i == 1 else 'flac') for i in (1, 2)]
        return library

    def tidal_snapshot(self, tid, refresh=False):
        album = super().tidal_snapshot(tid, refresh)
        album.update(artist='Band', title='First Album (Remastered 2016)', release_date='2016-01-01',
                     catalog_quality='HI_RES_LOSSLESS', track_count=3)
        album['tracks'] = [dict(album['tracks'][0], id=100+i, title=title, number=i)
                           for i, title in enumerate(['Second Song [2016 Remaster]', 'All Rights', 'Bonus'], 1)]
        return album

    def search_editions(self, query):
        return dict(items=[self.tidal_snapshot(11)], total=1)


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.source = ExpandedMetadata()
        self.library = self.source.library_snapshot(1)
        self.album = self.source.tidal_snapshot(11)
        self.automation = SimpleNamespace(planning=PlanningService)

    def test_reorder_typo_remaster_and_extra(self):
        result = match_editions(self.automation, self.source, self.library)
        self.assertEqual(result['state'], 'matched')
        comparison = PlanningService.compare(self.library, self.album)
        self.assertFalse(comparison['requires_review'])
        self.assertTrue(comparison['alignment']['different_release'])
        self.assertEqual([r['library'] and r['library']['id'] for r in comparison['rows']], [2, 1, None])
        self.assertEqual(track_key('Texas Pt. I & II'), track_key('Texas Pt. 1 & 2'))
        self.assertEqual(track_key('Big Blue III'), track_key('Big Blue, Pt. 3'))
        self.assertGreaterEqual(candidate_score(self.library, dict(self.album, title='First Album (Deluxe Remastered Anniversary Edition)')), 1.4)

    def test_lossy_ep_is_identified_and_never_a_search_miss(self):
        self.library.update(artist='1000mods', title='Liquid Sleep')
        self.album.update(artist='1000mods', title='Liquid Sleep EP', catalog_quality='HIGH', track_count=2)
        self.album['tracks'] = self.album['tracks'][:2]
        for l, r, title in zip(self.library['tracks'], self.album['tracks'], ['Burnt Sleep', 'Liquid Sleep']):
            l['title'] = r['title'] = title
            r['catalog_quality'] = 'HIGH'
        self.source.tidal_snapshot = lambda tid: self.album
        result = match_editions(self.automation, self.source, self.library)
        self.assertEqual(result['state'], 'no_upgrade')
        self.assertEqual(result['matching_diagnostics']['identity'], 'matched')
        self.assertEqual(BacklogService.classify(dict(result, state='skipped'))[0], 'no_proven_upgrade')

    def test_equal_or_unknown_quality_does_not_erase_identity(self):
        self.library['files'][0]['codec'] = 'flac'
        self.source.tidal_snapshot = lambda tid: dict(self.album, catalog_quality='LOSSLESS')
        result = match_editions(self.automation, self.source, self.library)
        self.assertEqual(result['matching_diagnostics']['identity'], 'matched')
        self.assertEqual(result['upgrade_potential'], 'unknown')
        self.assertEqual(BacklogService.classify(result)[0], 'no_proven_upgrade')

    def test_group_identity_never_waives_track_coverage(self):
        self.library['musicbrainz_release_group_id'] = '1931c477-914c-44ef-82a6-0123456789aa'
        self.album.update(musicbrainz_release_group_id=self.library['musicbrainz_release_group_id'], tracks=[])
        comparison = PlanningService.compare(self.library, self.album)
        self.assertEqual(comparison['alignment']['identity'], 'matched')
        self.assertTrue(comparison['requires_review'])
        self.album['musicbrainz_release_group_id'] = '1931c477-914c-44ef-82a6-0123456789bb'
        self.assertEqual(alignment(self.library, self.album)[0]['identity'], 'conflict')

    def test_ambiguous_duplicates_remixes_and_similar_compilations(self):
        self.album['tracks'][-1]['title'] = 'Second Song'
        self.assertTrue(PlanningService.compare(self.library, self.album)['requires_review'])
        remix = dict(self.source.tidal_snapshot(11), version='Remix')
        self.assertTrue(PlanningService.compare(self.library, remix)['requires_review'])
        collection = dict(self.source.tidal_snapshot(11), title='Greatest Hits')
        self.assertEqual(alignment(self.library, collection)[0]['identity'], 'uncertain')

    def test_release_provenance_is_distinct_from_musical_variants(self):
        self.assertEqual(track_key('Single (B-Side) [2016 Remaster]'), track_key('Single'))
        self.album['tracks'][0]['title'] = 'Second Song (Remixed/Remastered)'
        comparison = PlanningService.compare(self.library, self.album)
        self.assertEqual(comparison['alignment']['identity'], 'matched')
        self.assertTrue(comparison['requires_review'])
        self.assertTrue(any('Track version' in issue for issue in comparison['blockers']))

    def test_bonus_still_requires_lossless_stereo_and_decode(self):
        delivered = dict(bits=24, sample_rate_hz=96000, codec='flac', channels=2, atmos=False, decode_status='complete')
        for change in (dict(codec='aac'), dict(channels=1), dict(decode_status='failed'), dict(atmos=True)):
            self.assertNotEqual(evaluate_track({}, dict(delivered, **change), edition_confirmed=True, bonus=True)['outcome'], 'eligible')
        self.assertNotEqual(evaluate_track({}, delivered, edition_confirmed=True)['outcome'], 'eligible')


class AlternateImportTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        service = Service(root/'workflow.sqlite')
        planning = PlanningService(service, ExpandedMetadata())
        plan = planning.create_plan([1])['id']
        preview = planning.preview_edition(plan, 1, 11)
        planning.confirm_edition(plan, 1, preview['snapshot_id'], preview['revision'], 'different_release', 'Full remaster')
        staging = root/'staging'
        staging.mkdir()
        self.paths = [staging/f'{i}.wav' for i in (1, 2, 3)]
        for path in self.paths:
            path.write_bytes(b'measured fixture')
        worker = SimpleNamespace(workspace=staging, shared_staging=True,
                                 readiness=lambda: dict(ready=True, budget_roots=[str(staging)], max_attempt_bytes=1000000),
                                 submit=lambda payload: {'id': 'synthetic'},
                                 observe=lambda identity: dict(state='complete', writer_complete=True, workspace=str(staging),
                                    tracks=[dict(relative_path=path.name, provider_track_id=101+i) for i, path in enumerate(self.paths)]))
        service_acquisition = AcquisitionService(service, planning, worker)
        service_acquisition.start(plan)
        service_acquisition.step()
        with patch('music_upgrader.policy.measure_file', side_effect=lambda path: dict(
                bits=24, sample_rate_hz=96000, channels=2, codec='flac', atmos=False, decode_status='complete')):
            service_acquisition.step()
        self.job = service_acquisition.status(plan)['jobs'][0]
        self.id = self.job['id']
        self.release = dict(id=77, trackCount=3, monitored=False, title='2016 Remaster',
                            foreignReleaseId='1931c477-914c-44ef-82a6-0123456789cc')
        self.submissions = []
        self.client = SimpleNamespace(
            discover=lambda folder: [dict(path=folder+'/'+p.name, album=dict(id=1), artist=dict(id=1), albumReleaseId=77,
                                          tracks=[dict(id=i)], quality={'quality': {'id': 21}}) for i, p in enumerate(self.paths, 1)],
            album=lambda aid: dict(id=1, artistId=1, releases=[self.release]),
            release_tracks=lambda rid: [dict(id=i, title=t, trackNumber=i, mediumNumber=1, albumReleaseId=rid)
                                        for i, t in enumerate(['Second Song', 'All Rights', 'Bonus'], 1)],
            submit=lambda files: self.submissions.append(files) or dict(id=11),
            command=lambda cid: dict(status='completed'),
            tracks=lambda aid: [dict(id=i, trackFileId=20+i) for i in (1, 2, 3)],
            files=lambda aid: [dict(id=20+i, path=f'/music/{i}.flac',
                                mediaInfo=dict(audioBits='24bit', audioSampleRate='96kHz', audioChannels=2, audioCodec='FLAC'))
                               for i in (1, 2, 3)])
        self.imports = ImportService(service, planning, self.client, staging)
        self.review = self.imports.review(self.id)
        self.mapping = [dict(path=row['path'], track_id=row['selected']) for row in self.review['rows']]

    def test_complete_approved_release_including_bonus_is_verified(self):
        tracks = sorted(self.job['report']['tracks'], key=lambda t: t['number'])
        self.assertEqual([t['library_track_id'] for t in tracks], [2, 1, None])
        self.assertEqual([t['bonus'] for t in tracks], [False, False, True])
        self.assertEqual([t['baseline'].get('id') for t in tracks], [2, 1, None])
        self.assertEqual(self.job['report']['importable_count'], 0)
        with self.assertRaises(ImportReviewRequired):
            self.imports.accept(self.id)
        self.assertFalse(self.submissions)
        self.imports.accept(self.id, self.mapping, self.review['token'])
        self.assertEqual([f['trackIds'] for f in self.submissions[0]], [[1], [2], [3]])
        self.assertTrue(all(f['albumReleaseId'] == 77 and not f['disableReleaseSwitching'] for f in self.submissions[0]))
        self.release['monitored'] = True
        self.imports.poll()
        self.assertEqual(self.imports.status(self.id)['state'], 'imported')
        self.assertFalse(any(p.exists() for p in self.paths))

    def test_mismatched_or_stale_mapping_and_partial_are_blocked(self):
        with self.assertRaises(PlanningError):
            self.imports.accept(self.id, partial=True)
        wrong = [dict(row, track_id=4-row['track_id']) for row in self.mapping]
        with self.assertRaises(PlanningError):
            self.imports.accept(self.id, wrong, self.review['token'])
        self.release['foreignReleaseId'] = '1931c477-914c-44ef-82a6-0123456789dd'
        with self.assertRaises(PlanningError):
            self.imports.accept(self.id, self.mapping, self.review['token'])
        self.assertFalse(self.submissions)
        self.assertTrue(all(p.exists() for p in self.paths))

    def test_missing_bonus_in_lidarr_retains_all_staged_files(self):
        self.imports.accept(self.id, self.mapping, self.review['token'])
        self.release['monitored'] = True
        self.client.tracks = lambda aid: [dict(id=i, trackFileId=20+i) for i in (1, 2)]
        self.imports.poll()
        self.assertEqual(self.imports.status(self.id)['state'], 'failed')
        self.assertTrue(all(p.exists() for p in self.paths))
