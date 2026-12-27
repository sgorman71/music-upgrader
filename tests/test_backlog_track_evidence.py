"""Individual track quality changes can reopen a resolved album."""
import copy
import unittest

from test_backlog import BacklogFixture


class BacklogTrackEvidenceTests(BacklogFixture, unittest.TestCase):
    def seed_catalog(self):
        self.seed(1)
        def add_catalog(data):
            catalog = copy.deepcopy(data['matching_diagnostics']['quality_evidence'][0])
            catalog['audio_modes'] = ['STEREO']
            catalog['tracks'] = [dict(id=2001, disc=1, number=1, title='Song', version='',
                                      catalog_quality='LOSSLESS', audio_modes=['STEREO'],
                                      available=False, explicit=False)]
            data['catalog_evidence'] = catalog
        self.update(1, add_catalog)

    def test_track_quality_improvement_reopens_with_unchanged_album_tier(self):
        self.seed_catalog()
        self.resolve([1])
        self.update(1, lambda data: data['catalog_evidence']['tracks'][0].update(catalog_quality='HI_RES_LOSSLESS'))
        item = self.item(1)
        self.assertEqual(item['catalog_evidence']['catalog_quality'], 'LOSSLESS')
        self.assertEqual(item['triage_bucket'], 'needs_choice')
        self.assertIsNone(item['triage_recommendation'])

    def test_track_audio_mode_change_reopens_with_unchanged_album_modes(self):
        self.seed_catalog()
        self.resolve([1])
        self.update(1, lambda data: data['catalog_evidence']['tracks'][0].update(audio_modes=['DOLBY_ATMOS']))
        item = self.item(1)
        self.assertEqual(item['catalog_evidence']['audio_modes'], ['STEREO'])
        self.assertNotEqual(item['triage_bucket'], 'resolved')

    def test_track_timestamps_case_and_warning_flags_do_not_reopen(self):
        self.seed_catalog()
        self.resolve([1])
        def same_upgrade_evidence(data):
            data['catalog_evidence']['tracks'][0].update(
                catalog_quality='lossless', audio_modes=['stereo', 'STEREO'],
                available=True, explicit=True, observed_at=9000)
        self.update(1, same_upgrade_evidence)
        self.assertEqual(self.item(1)['triage_bucket'], 'resolved')

    def test_swapping_quality_between_known_file_ids_reopens(self):
        self.seed(1)
        def second_file(data):
            data['library']['files'].append(dict(id=101,codec='FLAC',bits=24,sample_rate_hz=96000,channels=2))
        self.update(1, second_file)
        self.resolve([1])
        def swapped(data):
            first,second=data['library']['files']
            first.update(bits=24,sample_rate_hz=96000)
            second.update(bits=16,sample_rate_hz=44100)
        self.update(1, swapped)
        self.assertNotEqual(self.item(1)['triage_bucket'],'resolved')
