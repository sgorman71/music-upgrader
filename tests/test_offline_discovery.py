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
    def test_reprise_with_distinct_lengths_requires_strong_layout(self):
        songs = ['North', 'Echo', 'East', 'West', 'Echo (Reprise)', 'South']
        library = release(songs)
        candidate = edition(songs=[s.replace(' (Reprise)', '') for s in songs])
        library['tracks'][4]['duration_ms'] = 45000
        candidate['tracks'][4]['duration_ms'] = 47000
        r = compare(library, candidate)
        self.assertEqual((r['matched'], r['decision']), (6, 'review'))
        self.assertEqual([p['library']['number'] for p in r['rows']], list(range(1, 7)))
        self.assertEqual(sum(p['inferred'] for p in r['rows']), 2)
        for changes in [dict(duration_ms=200000), dict(version='Live'), dict(duration_ms=None)]:
            changed = deepcopy(candidate)
            changed['tracks'][4].update(changes)
            self.assertEqual(compare(library, changed)['matched'], 4)
        candidate['tracks'][1]['duration_ms'], candidate['tracks'][4]['duration_ms'] = 47000, 200000
        self.assertEqual(compare(library, candidate)['matched'], 4)

    def test_spelling_inference_is_not_an_automatic_upgrade(self):
        library = release(['Sun', 'Moon', 'Old Goldie', 'Stars', 'Rain'])
        candidate = edition(songs=['Sun', 'Moon', 'Old Goldy', 'Stars', 'Rain'])
        r = compare(library, candidate)
        self.assertEqual((r['matched'], r['decision']), (5, 'review'))
        self.assertTrue(r['rows'][2]['inferred'])
        library['tracks'][2]['isrc'] = 'A'
        candidate['tracks'][2]['isrc'] = 'B'
        self.assertEqual(compare(library, candidate)['matched'], 4)
        self.assertEqual(compare(release(['Old Goldie']), edition(songs=['Old Goldy']))['matched'], 0)

    def test_unusable_alternatives_cannot_hide_a_full_non_upgrade_match(self):
        library = release()
        known = dict(edition(), catalog_quality='LOSSLESS')
        alternative = dict(id=8, artist='The Band', title='Songs', track_count=4,
                           available=True, catalog_quality='LOSSLESS')
        short = dict(alternative, track_count=1, catalog_quality='HI_RES_LOSSLESS')
        for alt in (alternative, short):
            result = discover(library, [alt, known], search_complete=True)
            self.assertEqual(result['status'], 'no_upgrade')
            self.assertFalse(result['evidence_complete'])
            self.assertEqual(result['results'][0]['tidal_id'], known['id'])
            self.assertIsNone(result['selected_id'])
            for other in ([], [edition()], [dict(known, tracks=known['tracks'][:3])]):
                self.assertEqual(discover(library, [alt, *other], search_complete=True)['status'], 'incomplete')
        for changes in (dict(available=None), dict(track_count=0), dict(catalog_quality=None),
                        dict(catalog_quality='HI_RES_LOSSLESS'), dict(sync_error=True),
                        dict(complete=False), dict(tracks=known['tracks'][:1])):
            result = discover(library, [known, dict(alternative, **changes)], search_complete=True)
            self.assertEqual(result['status'], 'incomplete')
        library['musicbrainz_release_group_id'] = '11111111-1111-1111-1111-111111111111'
        alternative['musicbrainz_release_group_id'] = '22222222-2222-2222-2222-222222222222'
        self.assertEqual(discover(library, [known, alternative], search_complete=True)['status'], 'incomplete')

    def test_bonus_demos_leave_unique_studio_recordings(self):
        lib = release()
        album = edition(songs=['Alpha', 'Beta', 'Gamma', 'Delta', 'Beta', 'Delta'])
        for index, track in enumerate(album['tracks']):
            if index >= 4:
                track.update(disc=2, number=index - 3, version='2001 Demo Version')
            else:
                track.update(version='2025 Remastered Version', duration_ms=198000)
        result = compare(lib, album)
        self.assertEqual((result['decision'], result['matched'], result['extra']), ('recommend', 4, 2))
        self.assertEqual([row['library'] for row in result['rows']], lib['tracks'] + [None, None])
        album['tracks'][4]['version'] = ''
        album['tracks'][3]['duration_ms'] = 260000
        self.assertEqual(compare(lib, album)['missing'], 2)

    def test_demo_provenance_preserves_distinct_studio_recording(self):
        library = release(['Song', 'Another (demo)', 'Song (demo version)'])
        candidate = edition(songs=['Song (Previously Unreleased Demo Version)', 'Song',
                                   'Another (Demo) (Previously Unreleased Song)'])
        result = compare(library, candidate)
        self.assertEqual((result['matched'], result['variants']), (3, 0))
        self.assertEqual([r['library']['number'] for r in result['rows']], [3, 1, 2])
        self.assertEqual(compare(release(['Song']), edition(songs=['Song (Demo)']))['decision'], 'review')

    def test_one_shared_song_is_not_a_release(self):
        unrelated = dict(edition(songs=['Alpha', 'Different']), artist='Other Act')
        single = dict(edition(songs=['Alpha']), title='Alpha')
        for candidate in (unrelated, single):
            self.assertEqual(compare(release(), candidate)['identity'], 'not_found')
        group = '11111111-1111-1111-1111-111111111111'
        self.assertEqual(compare(dict(release(), musicbrainz_release_group_id=group),
                                 dict(single, musicbrainz_release_group_id=group))['identity'], 'uncertain')

    def test_self_title_needs_track_evidence_and_same_artist(self):
        library = dict(release(), title='The Band')
        alias = dict(edition(), title='Self-Titled', tracks=[])
        self.assertEqual(discover(library, [alias], search_complete=True)['status'], 'incomplete')
        self.assertLess(candidate_score(library, dict(alias, artist='Unrelated')), SCREEN)
        self.assertEqual(compare(library, dict(edition(), title='Self-Titled'))['identity'], 'matched')

    def test_exact_contributor_requires_strong_context_and_retains_review(self):
        candidate = dict(edition(), artist='The Band & A Rather Different Collective')
        result = compare(release(), candidate)
        self.assertEqual((result['identity'], result['decision']), ('matched', 'review'))
        self.assertTrue(result['credit_review'])
        self.assertEqual(compare(release(), dict(candidate, catalog_quality='LOSSLESS'))['decision'],
                         'no_upgrade')
        self.assertNotEqual(compare(release(), dict(candidate, artist='The Bands & Another Artist'))['identity'],
                            'matched')
        candidate['tracks'].pop()
        self.assertNotEqual(compare(release(), candidate)['identity'], 'matched')

    def test_repeated_titles_on_distinct_discs_need_layout_and_keep_warnings(self):
        songs = ['Song', 'First Anchor', 'Song', 'Second Anchor']
        library, candidate = release(songs), edition(songs=songs)
        for side in (library, candidate):
            for i, track in enumerate(side['tracks']):
                track.update(disc=i // 2 + 1, number=i % 2 + 1)
        candidate['tracks'][2]['version'] = 'Live'
        result = compare(library, candidate)
        self.assertEqual((result['matched'], result['variants'], result['decision']), (4, 1, 'review'))
        candidate['tracks'][2]['version'] = ''
        self.assertEqual(compare(library, candidate)['decision'], 'review')
        candidate['tracks'][1]['title'], candidate['tracks'][3]['title'] = songs[3], songs[1]
        self.assertEqual(compare(library, candidate)['matched'], 2)
        self.assertEqual(compare(release(['Song', 'Song']), edition(songs=['Song', 'Song']))['matched'], 0)

    def test_malformed_gap_only_allows_known_non_upgrade_below_screen(self):
        gap = dict(id=99, artist='XYZ', title=None)
        equal = dict(edition(), catalog_quality='LOSSLESS')
        result = discover(release(), [gap, equal], search_complete=True)
        self.assertEqual(result['status'], 'no_upgrade')
        self.assertFalse(result['evidence_complete'])
        for candidates in ([gap], [gap, edition()], [dict(gap, artist='The Band'), equal],
                           [gap, equal, dict(edition(), id=7, tracks=[])], [{}, equal]):
            self.assertEqual(discover(release(), candidates, search_complete=True)['status'], 'incomplete')
        self.assertEqual(discover(release(), [gap, equal], search_complete=False)['status'], 'incomplete')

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

    def test_bonus_track_suffix_on_either_side_keeps_original_evidence(self):
        library = release(['Alpha', 'Beta (Bonus Track)', 'Gamma', 'Delta'])
        candidate = edition(songs=['Alpha (BONUS TRACK)', 'Beta', 'Gamma', 'Delta', 'Extra (Bonus Track)'])
        original = deepcopy((library, candidate))
        result = compare(library, candidate)
        self.assertEqual((result['matched'], result['extra'], result['variants']), (4, 1, 0))
        self.assertEqual(result['decision'], 'recommend')
        self.assertEqual((library, candidate), original)

    def test_bonus_track_suffix_preserves_recording_warnings(self):
        candidate = edition(songs=['Alpha (Live) (Bonus Track)', 'Beta (Bonus Track)', 'Gamma', 'Delta'])
        candidate['tracks'][1]['version'] = 'Bonus Track - Unreleased Song 2009'
        result = compare(release(), candidate)
        self.assertEqual((result['matched'], result['variants'], result['decision']), (4, 2, 'review'))

    def test_bonus_track_does_not_resolve_ambiguous_or_extended_labels(self):
        for songs in (['Alpha (Bonus Track)', 'Alpha (Bonus Track)'], ['Alpha (Bonus Track 2)']):
            candidate = edition(songs=[*songs, 'Beta', 'Gamma', 'Delta'])
            result = compare(release(), candidate)
            self.assertEqual((result['matched'], result['missing']), (3, 1))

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
