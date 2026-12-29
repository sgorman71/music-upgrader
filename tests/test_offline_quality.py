"""Detached quality observations, including contradictory and legacy metadata."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from music_upgrader.metadata import tidal_summary, track
from music_upgrader.offline_archive import archived_candidates, with_detail
from music_upgrader.offline_discovery import compare, discover
from music_upgrader.offline_store import EvidenceStore
from test_offline_store import library


def raw(tags, **changes):
    return dict(dict(id=9, artist={'name': 'Band'}, title='Record', audioQuality='LOSSLESS',
                     mediaMetadata={'tags': tags}, audioModes=['STEREO'], streamReady=True,
                     numberOfTracks=1, numberOfVolumes=1, allowStreaming=True), **changes)


def album(tags):
    summary = tidal_summary(raw(tags), 'US', include_quality_tags=True)
    detail = tidal_summary(raw(tags[::-1]), 'US', include_quality_tags=True)
    item = raw(tags, id=10, title='Song', trackNumber=1, volumeNumber=1)
    detail['tracks'] = [track(item, 'tidal', include_quality_tags=True)]
    return with_detail(summary, detail)


class CatalogQualityTests(unittest.TestCase):
    def test_tag_order_raw_observations_and_unchanged_v1(self):
        tags = ['LOSSLESS', 'HIRES_LOSSLESS']
        legacy = tidal_summary(raw(tags), 'US')
        self.assertEqual(legacy['catalog_quality'], 'LOSSLESS')
        self.assertNotIn('quality_tags', legacy)
        self.assertNotIn('quality_tags', track(raw(tags, trackNumber=1, volumeNumber=1), 'tidal'))
        item = album(tags)
        for source in (item, item['search_quality'], item['tracks'][0]):
            self.assertEqual(source['catalog_quality'], 'LOSSLESS')
            self.assertEqual(source['quality_tags'], sorted(tags))
        result = compare(library(), item)
        self.assertEqual((result['catalog_tier'], result['decision']), ('HI_RES_LOSSLESS', 'recommend'))
        ordinary = compare(library(), album(['LOSSLESS']))
        self.assertEqual(ordinary['decision'], 'no_upgrade')
        self.assertFalse(ordinary['hires_unverified'])
        self.assertEqual(discover(library(24), [item], search_complete=True)['status'], 'ceiling')

    def test_missing_malformed_and_partial_labels_cannot_promote(self):
        for tags in (None, 'HIRES_LOSSLESS', ['HIRES_LOSSLESS', {}], ['NOT_HIRES_LOSSLESS'],
                     ['HIRES_LOSSLESS'] * 33, ['HIRES_LOSSLESS', '/path']):
            with self.subTest(tags=tags):
                item = album(['HIRES_LOSSLESS'])
                item.update(tidal_summary(raw(tags), 'US', include_quality_tags=True))
                self.assertIn('quality_tags', item)
                self.assertEqual(compare(library(), item)['decision'], 'review')
        with self.assertRaises(ValueError):
            with_detail({'id': 2}, {'id': 3})

    def test_contradictory_or_unavailable_sources_require_review(self):
        for index in range(3):
            for update in [dict(quality_tags=['LOSSLESS']), dict(catalog_quality='HIGH'),
                           dict(audio_modes=['DOLBY_ATMOS']), dict(stream_ready=False),
                           dict(available=False), dict(quality_tags=None)]:
                with self.subTest(source=index, update=update):
                    item = album(['HIRES_LOSSLESS', 'LOSSLESS'])
                    (item, item['search_quality'], item['tracks'][0])[index].update(update)
                    result = compare(library(), item)
                    self.assertEqual((result['identity'], result['decision']), ('matched', 'review'))
        ordinary = album(['LOSSLESS'])
        ordinary['tracks'][0]['quality_tags'].append('HIRES_LOSSLESS')
        self.assertEqual(compare(library(), ordinary)['decision'], 'review')
        mixed = album(['HIRES_LOSSLESS'])
        mixed['track_count'] = 2
        mixed['tracks'].append(dict(mixed['tracks'][0], id=11, number=2, title='Extra', quality_tags=['LOSSLESS']))
        self.assertEqual(compare(library(), mixed)['decision'], 'review')

    def test_summary_alone_cannot_authorize_or_hide_a_possible_upgrade(self):
        summary = album(['HIRES_LOSSLESS'])
        summary.pop('tracks')
        ordinary = dict(album(['LOSSLESS']), id=8)
        for items in [[summary], [ordinary, summary]]:
            result = discover(library(), items, search_complete=True)
            self.assertEqual((result['status'], result['selected_id']), ('incomplete', None))

    def test_archive_and_store_preserve_observations_and_replay(self):
        item = album(['LOSSLESS', 'HIRES_LOSSLESS'])
        summary = dict(item.pop('search_quality'), id=9)
        row = dict(candidates=[summary], quality_evidence=[])
        merged, = archived_candidates(row, {9: item})
        with TemporaryDirectory() as tmp, EvidenceStore(Path(tmp) / 'offline.sqlite') as store:
            first = store.ingest(library(), [merged], territory='US', search_complete=True)
            self.assertEqual(first['selected_id'], 9)
            sid = first['snapshot_id']
            saved = store.inspect(sid)['candidates'][0]
            self.assertEqual(saved['search_quality'], merged['search_quality'])
            for source, expected in ((saved, merged), (saved['tracks'][0], merged['tracks'][0])):
                for key in ('catalog_quality', 'quality_tags', 'audio_modes', 'available', 'stream_ready'):
                    self.assertEqual(source[key], expected[key])
            self.assertEqual(store.replay(sid, version='forced')['selected_id'], 9)
            summary['quality_tags'] = ['LOSSLESS']
            other, = archived_candidates(row, {9: item})
            second = store.ingest(library(), [other], territory='US', search_complete=True)
            self.assertNotEqual(sid, second['snapshot_id'])
            self.assertEqual(second['status'], 'review')
            self.assertEqual(store.inspect(sid)['decision']['status'], 'recommend')
