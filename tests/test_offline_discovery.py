"""Synthetic tests. Never include private benchmark examples in the repository."""
from copy import deepcopy
import unittest

from music_upgrader.offline_discovery import SCREEN, candidate_score, compare, discover, eligibility


def release(songs=('Alpha', 'Beta', 'Gamma', 'Delta'), *, bits=16):
    tracks = [dict(title=s, disc=1, number=i, file_id=i, duration_ms=200000)
              for i, s in enumerate(songs, 1)]
    files = [dict(id=i, codec='FLAC', bits=bits, sample_rate_hz=44100)
             for i in range(1, len(tracks) + 1)]
    return dict(id=1, artist='The Band', title='Songs', tracks=tracks, files=files)


def edition(**kwargs):
    t = release(**kwargs)
    t.pop('files')
    return dict(t, id=5, catalog_quality='HI_RES_LOSSLESS')


class OfflineDiscoveryTests(unittest.TestCase):
    def test_preflight_never_consumes_catalog_at_ceiling_or_unknown(self):
        def unexpected():
            self.fail('read catalog')
            yield
        l = release(bits=24)
        self.assertEqual(discover(l, unexpected())['status'], 'ceiling')
        l['tracks'][0]['file_id'] = 2
        self.assertEqual(discover(l, unexpected())['status'], 'unknown')
        for changes in [dict(available=False), dict(sync_error=True), dict(track_count=5),
                        dict(files=[]), dict(tracks=[])]:
            self.assertIn(discover(dict(release(bits=24), **changes), unexpected())['status'],
                          ('unknown', 'unavailable'))

    def test_preserve_ordinal_after_repeated_artist(self):
        for a, b in [('The Band VII', 'VII'), ('V', 'The Band V'), ('IV', 'The Band 4')]:
            self.assertGreaterEqual(candidate_score(dict(release(), title=a),
                                                    dict(edition(), title=b)), SCREEN)
        self.assertLess(candidate_score(dict(release(), title='The Band VI'),
                                        dict(edition(), title='The Band VII')), SCREEN)

    def test_remaster_and_bonus_alignment(self):
        l = release()
        t = dict(edition(songs=['Beta', 'Gamma', 'Delta', 'Alpha', 'Extra']),
                 title='Songs (Remastered 2022)', release_date='2022-01-01')
        for tr in t['tracks']:
            tr['title'] += ' (2022 Remaster)'
            tr['duration_ms'] += 9750
        result = compare(l, t)
        self.assertEqual((result['matched'], result['extra'], result['variants']), (4, 1, 0))
        self.assertEqual(result['decision'], 'recommend')
        self.assertEqual(l, release())

    def test_recording_warnings_leave_song_pairs_intact(self):
        l = release(songs=['Alpha (live)', 'Beta', 'Gamma', 'Delta (remix)'])
        t = edition(songs=['Alpha (Live) [Alternative Outtake] [2022 Remaster]',
                           'Beta (Alternative Mix)', 'Gamma (Single Edit)', 'Delta (Remix)'])
        result = compare(l, t)
        self.assertEqual((result['identity'], result['matched'], result['variants']), ('matched', 4, 3))
        self.assertEqual(len(result['rows']), 4)
        self.assertEqual(result['decision'], 'review')

    def test_ambiguous_repeated_titles_cannot_share_a_recording(self):
        r = compare(release(songs=['Song', 'Song']), edition(songs=['Song (Live)']))
        self.assertEqual(r['matched'], 0)
        self.assertNotEqual(r['decision'], 'recommend')

    def test_album_can_match_while_missing_originals(self):
        r = compare(release(), edition(songs=['Alpha', 'Gamma', 'Delta']))
        self.assertEqual((r['identity'], r['missing'], r['decision']), ('matched', 1, 'review'))

    def test_collection_and_wrong_artist_never_recommended(self):
        collection = dict(edition(), title='Songs of a Generation')
        r = compare(release(songs=['Alpha']), collection)
        self.assertEqual(r['identity'], 'uncertain')
        r = compare(release(), dict(edition(), artist='Impostor'))
        self.assertNotEqual(r['identity'], 'matched')

    def test_group_conflict_and_insufficient_track_evidence(self):
        l = dict(release(), musicbrainz_release_group_id='11111111-1111-1111-1111-111111111111')
        t = dict(edition(), musicbrainz_release_group_id='22222222-2222-2222-2222-222222222222')
        self.assertEqual(compare(l, t)['identity'], 'conflict')
        t['musicbrainz_release_group_id'] = l['musicbrainz_release_group_id']
        t['tracks'] = []
        self.assertEqual(compare(l, t)['compatibility'], 'unknown')

    def test_no_upgrade_not_absent_and_mixed_no_downgrade(self):
        l = release()
        t = dict(edition(), catalog_quality='LOSSLESS')
        self.assertEqual(compare(l, t)['identity'], 'matched')
        self.assertEqual(discover(l, [t], search_complete=True)['status'], 'no_upgrade')
        l['files'][0]['bits'] = 24
        self.assertEqual(eligibility(l), 'eligible')
        self.assertEqual(compare(l, t)['decision'], 'review')
        for f in l['files']:
            f.update(codec='MP3', bits=None)
        self.assertEqual(compare(l, t)['decision'], 'recommend')

    def test_completed_negative_is_distinct_from_missing_evidence(self):
        l = release()
        self.assertEqual(discover(l, [], search_complete=True)['status'], 'not_found')
        for complete in (None, False):
            self.assertEqual(discover(l, [], search_complete=complete)['status'], 'incomplete')
        for t in [dict(edition(), tracks=[]), dict(edition(), track_count=5), {}]:
            r = discover(l, [t], search_complete=True)
            self.assertEqual(r['status'], 'incomplete')
            self.assertFalse(r['evidence_complete'])

    def test_known_match_precedes_uncertain_review_without_losing_variant_warning(self):
        partial = dict(edition(songs=['Alpha', 'Beta']), id=6)
        for title, compatibility in [('Songs', 'complete'), ('Songs (Live)', 'review')]:
            known = dict(edition(), title=title, catalog_quality='LOSSLESS')
            for order in ([partial, known], [known, partial]):
                result = discover(release(), order, search_complete=True)
                self.assertEqual((result['status'], result['selected_id']), ('no_upgrade', None))
                first, other = result['results']
                self.assertEqual((first['identity'], first['compatibility']), ('matched', compatibility))
                self.assertEqual((other['identity'], other['decision']), ('uncertain', 'review'))

    def test_matched_variant_with_potential_gain_still_needs_review(self):
        equal = dict(edition(), id=6, catalog_quality='LOSSLESS')
        variant = dict(edition(), id=7, version='Alternative Mix')
        candidates = [equal, variant]
        result = discover(release(), candidates, search_complete=True)
        self.assertEqual(result['status'], 'review')
        self.assertTrue(result['results'][0]['album_variant'])
        candidates.append(edition())
        self.assertEqual(discover(release(), candidates, search_complete=True)['selected_id'], 5)
        candidates.append(dict(edition(), id=8, tracks=[]))
        result = discover(release(), candidates, search_complete=True)
        self.assertEqual((result['status'], result['selected_id']), ('incomplete', None))

    def test_rank_compatible_better_edition_over_first_hit(self):
        l = release()
        candidates = [dict(edition(), id=6, catalog_quality='LOSSLESS'), edition()]
        initial = deepcopy(candidates)
        for order in [candidates, reversed(candidates)]:
            r = discover(l, order, search_complete=True)
            self.assertEqual((r['status'], r['selected_id']), ('recommend', 5))
        self.assertEqual(candidates, initial)

    def test_album_level_recording_differences_need_review(self):
        for t in (dict(edition(), title='Songs (Live)'), dict(edition(), version='Alternative Mix')):
            r = compare(release(), t)
            self.assertTrue(r['album_variant'])
            self.assertEqual(r['decision'], 'review')

    def test_unavailable_and_malformed_tracks_cannot_recommend(self):
        for change in (dict(available=False), dict(title=''), dict(number=None), dict(number=2)):
            t = edition()
            t['tracks'][0].update(change)
            self.assertNotEqual(compare(release(), t)['decision'], 'recommend')

    def test_credit_variation_requires_strong_anchors(self):
        l = dict(release(), artist='The Long Journey')
        t = dict(edition(), artist='The Long Journey & Guest')
        self.assertEqual(compare(l, t)['identity'], 'matched')
        self.assertEqual(compare(l, t)['decision'], 'review')
        t['tracks'].pop()
        self.assertEqual(compare(l, t)['identity'], 'uncertain')
