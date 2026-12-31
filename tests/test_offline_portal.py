"""Local-only portal exercises using synthetic evidence."""
from datetime import datetime
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from music_upgrader.offline_store import EvidenceStore
from music_upgrader.offline_portal import create_portal
from music_upgrader.offline_watch import Watchlist
from test_offline_store import library, candidate


class PortalTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'portal.sqlite'
        self.store = self.enterContext(EvidenceStore(self.path))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('Network')))
        self.app = create_portal(self.path, 'https://example.invalid/search?q={query}')
        self.app.testing = True
        self.client = self.app.test_client()

    def save(self, items=(), complete=True, **fields):
        return self.store.ingest(dict(library(), **fields), items, territory='US',
                                 search_complete=complete)['snapshot_id']

    def searched(self, aid, title, *, complete=True, observed=100, **fields):
        from music_upgrader.v2_sync import initialize_sync
        initialize_sync(self.store)
        sid = self.store.ingest(dict(library(), id=aid, title=title, **fields), [], territory='US',
                                search_complete=complete, observed_at=observed, search_pages=1)['snapshot_id']
        db = self.store._db
        db.execute("INSERT OR IGNORE INTO sync_queue VALUES (?,'US','abc',1)", (aid,))
        db.execute("INSERT OR REPLACE INTO sync_jobs(album_id,territory,snapshot) VALUES (?,'US',?)", (aid,sid))
        return sid

    def test_unavailable_track_explains_blocked_edition(self):
        for flag in ('available', 'stream_ready'):
            with self.subTest(flag=flag):
                album = candidate(2)
                album['tracks'][0][flag] = False
                sid = self.save([album])
                page = self.client.get('/album/' + sid).text
                self.assertIn('Upgrade blocked by track availability', page)
                self.assertIn('<li>Song</li>', page)
                self.assertNotIn('Verify Upgrade', page)
        sid = self.save([candidate(3)])
        self.assertNotIn('blocked by track availability', self.client.get('/album/' + sid).text)

    def partial(self, tier='HI_RES_LOSSLESS'):
        from music_upgrader.v2_sync import initialize_sync
        initialize_sync(self.store)
        lib = library()
        lib['tracks'].append(dict(title='Bonus', disc=1, number=2, file_id=6))
        lib['files'].append(dict(lib['files'][0], id=6))
        sid = self.save([candidate(55, catalog_quality=tier)], complete=False, **lib)
        db = self.store._db
        db.execute("INSERT INTO sync_queue VALUES (1,'US','abc',1)")
        db.execute("INSERT INTO sync_jobs(album_id,territory,snapshot,retry) VALUES (1,'US',?,99)", (sid,))
        db.execute("INSERT INTO manual_followups VALUES(1,'US',?,?)", (sid, sid))
        page = self.client.get('/album/' + sid).text
        self.assertIn('Use Tidarr Edition', page)
        self.assertIn('Keep Mine &amp; Defer', page)
        self.assertIn('Wrong Match', page)
        self.assertIn('16-bit FLAC', page)
        self.assertIn('1 of your tracks', page)
        return sid, page, re.search('name="csrf" value="(.*?)"', page)[1]

    def test_partial_upgrade_routes_to_review_before_acceptance(self):
        from test_offline_discovery import release, edition
        sid = self.save([edition(songs=['Alpha', 'Beta', 'Gamma'])], **release())
        page = self.client.get('/review').text
        self.assertIn(sid, page)
        self.assertIn('1 library tracks unpaired', page)
        self.assertIn(sid, self.client.get('/library?status=review').text)
        self.assertNotIn('No action needed', self.client.get('/album/' + sid).text)
        self.assertNotIn(sid, self.client.get('/').text)
        csrf = re.search('name="csrf" value="(.*?)"', page)[1]
        revision = re.search('name="revision" value="(.*?)"', page)[1]
        self.client.post('/choice/' + sid + '/accept', data=dict(csrf=csrf, revision=revision, target=5))
        self.assertIn(sid, self.client.get('/').text)
        self.assertNotIn(sid, self.client.get('/review').text)

    def test_partial_upgrade_can_be_selected(self):
        sid, page, csrf = self.partial()
        self.assertIn('Potential 24-bit FLAC', page)
        response = self.client.post('/manual/' + sid, data=dict(action='use', csrf=csrf, album='55'),
                                    follow_redirects=True)
        self.assertIn('Manual match · Edition 55', response.text)
        self.assertIn('Potential Upgrade', response.text)
        self.assertNotIn(sid, self.client.get('/review?status=manual').text)

    def test_partial_defer_clears_retry_and_review(self):
        sid, page, csrf = self.partial('LOSSLESS')
        self.assertIn('24-bit unconfirmed', page)
        with patch('music_upgrader.offline_choices.random.randint', return_value=60):
            response = self.client.post('/manual/' + sid, data=dict(action='defer', csrf=csrf),
                                        follow_redirects=True)
        self.assertIn('Deferred until', response.text)
        self.assertNotIn(sid, self.client.get('/review?status=manual').text)
        db = self.store._db
        self.assertEqual(db.execute('SELECT retry FROM sync_jobs').fetchone()[0], 0)
        due = db.execute('SELECT due FROM sync_queue').fetchone()[0]
        import time
        self.assertAlmostEqual((due - time.time()*1000)/86400000, 60, places=4)

    def test_reject_partial_edition(self):
        sid, page, csrf = self.partial()
        revision = re.search('name="revision" value="(.*?)"', page)[1]
        response = self.client.post('/choice/' + sid + '/reject',
                                    data=dict(csrf=csrf, revision=revision, target=55), follow_redirects=True)
        self.assertIn('Edition rejected', response.text)
        self.assertNotIn(sid, self.client.get('/review?status=manual').text)

    def test_tidal_request_shortcuts_preserve_queue(self):
        from html import unescape
        from urllib.parse import parse_qs, urlsplit

        sid = self.searched(4, 'Volume One & Two + É')
        self.searched(5, 'Next')
        for path in ['/review/missing', '/album/' + sid, '/review/missing']:
            page = self.client.get(path).text
            self.assertEqual(page.count('Request on Tidal'), 1)
            link = re.search(r'<a href="(https://airtable.com/[^"]+)" target="_blank" rel="noopener noreferrer"', page)
            url = urlsplit(unescape(link[1]))
            self.assertEqual(url.path, '/appB0CX2YVdBq18jB/shrCdaNj2xRMOVROe')
            self.assertEqual(parse_qs(url.query), {
                'prefill_What sort of content is missing?': ['Album'],
                'prefill_Who is the artist?': ['Band'],
                'prefill_What is the album or track name?': ['Volume One & Two + É'],
                'prefill_Where do you live (country)?': ['United States of America']})
            if path == '/review/missing':
                self.assertIn('2 remaining', page)
        dated = self.save(id=6, release_date='1991-03-01', artist='A & B')
        page = self.client.get('/album/' + dated).text
        self.assertIn('prefill_...or+the+release+year%3F=1991', page)
        self.assertIn('prefill_Who+is+the+artist%3F=A+%26+B', page)

    def test_matching_pass_excludes_history_and_advances_once(self):
        self.save(id=9, title='Imported')
        self.searched(2, 'Partial', complete=False)
        one = self.searched(4, 'First album')
        two = self.searched(5, 'Second album')
        path = '/review/missing?agent=1'
        page = self.client.get(path).text
        self.assertIn('2 remaining', page)
        self.assertIn('id="guide" open', page)
        self.assertIn('First album', page)
        self.assertNotIn('Second album', page)
        csrf = re.search('name="csrf" value="(.*?)"', page)[1]
        def post(sid, action, album=''):
            return self.client.post(path, data=dict(sid=sid, csrf=csrf, cutoff=0, action=action, album=album),
                                    follow_redirects=True).text
        self.assertEqual(self.client.post(path).status_code, 403)
        self.assertIn('First album', post(one, 'lookup', 'bad'))
        self.assertIn('Second album', post(one, 'skip'))
        self.assertIn('queue changed', post(one, 'absent'))
        self.assertIn('End of pass', post(two, 'lookup', 'https://tidal.com/album/example/22'))
        self.assertIn('End of pass', self.client.get(path).text)
        self.assertEqual(self.store._db.execute('SELECT tidal_id FROM manual_previews').fetchone(), (22,))

    def test_no_match_survives_identical_check(self):
        sid = self.searched(1, 'Same')
        path = '/review/missing'
        csrf = re.search('name="csrf" value="(.*?)"', self.client.get(path).text)[1]
        self.client.post(path, data=dict(csrf=csrf, sid=sid, action='absent', cutoff=0))
        self.assertIn('End of pass', self.client.get(path).text)
        self.searched(1, 'Same', observed=2000000000000)
        self.assertIn('End of pass', self.client.get(path).text)
        self.searched(1, 'Changed', observed=2000000000001)
        self.assertIn('1 remaining', self.client.get(path).text)

    def test_manual_preview_replaces_missing_until_cancel_or_failure(self):
        from music_upgrader.v2_sync import SyncConfig
        sid = self.save()
        db = self.store._db
        def page(path):
            return self.client.get(path).text
        def submit(action, **kwargs):
            html = page('/album/' + sid)
            form = {name: re.search('name="' + name + '" value="(.*?)"', html)[1]
                    for name in ('csrf', 'token')}
            return self.client.post('/manual/' + sid, data=dict(form, action=action, **kwargs))
        self.assertIn(sid, page('/library?status=not_found'))
        self.app.config['SYNC_CONFIG'] = SyncConfig('https://library.invalid', 'http://192.168.1.3:8484', 'fixture', enabled=False)
        submit('lookup', album='http://192.168.1.3:8484/album/110240424')
        self.app.config['SYNC_CONFIG'] = None
        self.assertNotIn(sid, page('/library?status=not_found'))
        self.assertIn(sid, page('/library?status=pending'))
        self.assertNotIn('Missing from Tidarr', page('/album/' + sid))
        db.execute("UPDATE manual_previews SET state='failed'")
        self.assertIn('Retry comparison', page('/review?status=manual'))
        self.assertIn(sid, page('/library?status=not_found'))
        submit('lookup', album='110240424')
        submit('cancel')
        self.assertNotIn(sid, page('/review?status=manual'))

    def test_request_history_and_retired_watch_routes(self):
        sid = self.searched(3, 'Watched')
        archive = Watchlist(self.store)
        archive.confirm(3, 'US')
        page = self.client.get('/album/' + sid).text
        self.assertIn('Request on Tidal', page)
        self.assertEqual(page.count('Request recorded'), 1)
        self.assertNotIn('Watchlist', page)
        self.assertIn('<h2>Watched</h2>', self.client.get('/review/missing').text)
        self.assertEqual(self.client.get('/watchlist').status_code, 404)
        csrf = re.search('name="csrf" value="(.*?)"', page)[1]
        for action in ('watch', 'confirm', 'stop', 'read'):
            self.assertEqual(self.client.post('/watch/' + sid + '/' + action, data=dict(csrf=csrf)).status_code, 404)

    def test_matching_year_only_in_heading(self):
        self.searched(4, 'Apollo', release_date='2006-02-21')
        page = self.client.get('/review/missing').text
        self.assertIn('<h2>Apollo (2006)</h2>', page)
        self.assertIn('name%3F=Apollo&amp;', page)
        self.assertNotIn('Apollo+%282006%29', page)

    def test_excluded_metadata_keeps_match_visible_without_claiming_absence(self):
        unrelated = dict(id=8, artist='XYZ', title=None)
        known = candidate(9, catalog_quality='LOSSLESS')
        for items, label in [([unrelated, known], 'Matched · Hi-Res unverified'),
                             ([unrelated], 'Comparison Pending'),
                             ([unrelated, candidate(9)], 'Comparison Pending')]:
            with self.subTest(label=label):
                sid = self.save(items)
                data = self.store.inspect(sid)
                self.assertFalse(data['decision']['evidence_complete'])
                self.assertIsNone(data['decision']['selected_id'])
                page = self.client.get('/album/' + sid).text
                self.assertIn(label, page)
                self.assertIn('Some editions were excluded', page)
                self.assertNotIn('Record request', page)
                self.assertNotIn('Potential hi-res upgrade', page)

    def test_unverified_alternative_is_disclosed_on_known_match(self):
        known = candidate(7, catalog_quality='LOSSLESS')
        summary = dict(id=8, artist='Band', title='Record', track_count=1, available=True,
                       catalog_quality='LOSSLESS')
        sid = self.save([summary, known])
        page = self.client.get('/album/' + sid).text
        self.assertIn('Matched · Hi-Res unverified', page)
        self.assertIn('Some other editions lack track lists', page)
        self.assertFalse(self.store.inspect(sid)['decision']['evidence_complete'])
        sid = self.save([dict(summary, catalog_quality='HI_RES_LOSSLESS'), known])
        page = self.client.get('/album/' + sid).text
        self.assertIn('Comparison Pending', page)
        self.assertNotIn('rule them out as upgrades', page)

    def test_tag_aware_result_and_legacy_warning_in_library_and_detail(self):
        legacy = candidate(4, catalog_quality='LOSSLESS')
        sid = self.save([legacy])
        for path in ['/library', '/album/' + sid]:
            page = self.client.get(path).text
            self.assertIn('Matched · Hi-Res unverified', page)
            self.assertNotIn('The catalog shows no quality improvement', page)
        tags = dict(catalog_quality='LOSSLESS', quality_tags=['HIRES_LOSSLESS', 'LOSSLESS'],
                    audio_modes=['STEREO'], available=True)
        live = dict(legacy, **tags)
        live['tracks'][0].update(tags)
        sid = self.save([live], observed_at=4000)
        for path in ['/', '/library', '/album/' + sid]:
            page = self.client.get(path).text
            self.assertIn('Hi-Res lossless', page)
            self.assertIn('Potential hi-res upgrade', page)

    def test_unverified_self_title_does_not_claim_missing_songs(self):
        sid = self.save([candidate(6, title='Self-Titled', tracks=[])], title='Band')
        page = self.client.get('/album/' + sid).text
        self.assertIn('Self-Titled', page)
        self.assertIn('Complete track list unavailable', page)
        self.assertNotIn('0 of 1 tracks paired', page)
        self.assertNotIn('Compare tracks', page)
        self.assertNotIn('Record request', page)

    def test_imported_keep_preserves_catalog_explanation(self):
        db = self.store._db
        db.execute('CREATE TABLE v1_backlog(snapshot_id TEXT, decision TEXT, disposition TEXT)')
        for sid, label in [(self.save(id=2), 'Missing from Tidarr'),
                           (self.save([candidate(5, tracks=[])], id=3), 'Comparison Pending')]:
            db.execute("INSERT INTO v1_backlog VALUES (?, 'keep_current', 'retained')", (sid,))
            page = self.client.get('/album/' + sid).text
            self.assertIn('Kept current files', page)
            self.assertIn(label, page)
            self.assertIn('No automatic check is scheduled', page)

    def test_imported_keep_decision_is_limited_to_its_snapshot(self):
        sid = self.save([candidate(4)])
        db = self.store._db
        db.execute('CREATE TABLE v1_backlog(snapshot_id TEXT, decision TEXT, disposition TEXT)')
        db.execute("INSERT INTO v1_backlog VALUES (?, 'keep_current', 'retained')", (sid,))
        self.assertNotIn(sid, self.client.get('/').text)
        self.assertIn('Kept current files', self.client.get('/library').text)
        self.assertIn('Kept current files', self.client.get('/album/' + sid).text)
        new_sid = self.save([candidate(6)])
        self.assertIn(new_sid, self.client.get('/').text)
        self.assertNotIn('Kept current files', self.client.get('/album/' + new_sid).text)

    def test_recommendation_and_handoff(self):
        sid = self.save([candidate(4)])
        page = self.client.get('/').text
        for text in ['16-bit FLAC', 'Potential hi-res upgrade', '1 of 1', 'Band%20Record']:
            self.assertIn(text, page)
        other = create_portal(self.path, edition='https://example.invalid/a/{id}')
        self.assertIn('/a/4', other.test_client().get('/album/' + sid).text)
        with self.assertRaises(ValueError):
            create_portal(self.path, 'javascript:{query}')

    def test_incomplete_history_theme_and_boundaries(self):
        sid = self.save(complete=False, title='<script>long</script>' * 10)
        page = self.client.get('/album/' + sid).text
        self.assertIn('Comparison Pending', page)
        self.assertNotIn('Record request', page)
        self.assertNotIn('<script>', page)
        csrf = re.search('name="csrf" value="(.*?)"', page)[1]
        for theme in ('dark', 'light', 'system'):
            self.client.post('/settings', data={'csrf': csrf, 'theme': theme})
            self.assertIn('data-theme="' + theme + '"', self.client.get('/library').text)
        self.assertEqual(self.client.get('/', headers={'Host': 'evil.invalid'}).status_code, 400)
        for path in ['/plans', '/download', '/import', '/verify', '/api']:
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_coverage_is_separate_from_file_quality(self):
        sid = self.save(tracks=[], title='Floyd')
        detail = self.client.get('/album/' + sid).text
        self.assertIn('16-bit FLAC', detail)
        self.assertIn('No track list was saved', detail)
        self.assertNotIn('Floyd', self.client.get('/library?status=unknown').text)
        self.assertIn('Floyd', self.client.get('/library?status=coverage').text)
        sid = self.save(id=2, title='Missing rate', files=[dict(id=5, codec='FLAC', bits=16)])
        self.assertIn('sample rate', self.client.get('/album/' + sid).text)
        self.assertIn('Missing rate', self.client.get('/library?status=unknown').text)
        sid = self.save(id=3, complete=None, title='Ready')
        self.assertIn('Comparison Pending', self.client.get('/album/' + sid).text)
        self.assertIn('Ready', self.client.get('/library?status=pending').text)

    def test_obsolete_snapshot_hidden_before_pagination_but_preserved(self):
        old = self.save(title='Broken Promises', available=False)
        current = self.save(id=2, title='Broken Promises')
        for i in range(3, 17):
            self.save(id=i)
        page = self.client.get('/library').text
        self.assertNotIn(old, page)
        self.assertIn(current, page)
        self.assertEqual(page.count('<article>'), 15)
        self.assertNotIn('Page number', page)
        self.assertNotIn(old, self.client.get('/library?status=unavailable').text)
        history = self.client.get('/album/' + old).text
        self.assertIn('Removed from Lidarr inventory', history)
        self.assertIn('Last known quality', history)
        self.assertNotIn('Watch album', history)

    def test_catalog_sources_and_filters(self):
        search = self.store.ingest(library(), [candidate(8)], territory='US', search_total=7,
                                   search_complete=False)['snapshot_id']
        edition = self.save([candidate(6, tracks=[])], id=2)
        negative = self.save(id=3)
        for status, sid, message in [
                ('incomplete', search, 'Only 1 of 7 reported Tidarr results'),
                ('edition', edition, 'complete track list with titles'),
                ('not_found', negative, 'Tidarr returned no albums')]:
            page = self.client.get('/library?status=' + status).text
            self.assertEqual(page.count('<article>'), 1 if status == 'not_found' else 2)
            self.assertIn(sid, page)
            self.assertIn(message, page)
            detail = self.client.get('/album/' + sid).text
            self.assertIn(message, detail)
            self.assertIn('No automatic check is scheduled', detail)

    def test_new_york_display_across_clock_changes(self):
        display = self.app.jinja_env.filters['local_time']
        self.assertEqual(display(None), '—')
        for instant, expected in [
            ('2026-03-08T06:59Z', '08 Mar 2026 · 01:59 EST'),
            ('2026-03-08T07:00Z', '08 Mar 2026 · 03:00 EDT'),
            ('2026-11-01T05:59Z', '01 Nov 2026 · 01:59 EDT'),
            ('2026-11-01T06:00Z', '01 Nov 2026 · 01:00 EST'),
            ('2027-01-01T02:00Z', '31 Dec 2026 · 21:00 EST'),
        ]:
            with self.subTest(instant=instant):
                ms = int(datetime.fromisoformat(instant).timestamp() * 1000)
                self.assertEqual(display(ms), expected)

    def test_filter_choices_span_pages_and_follow_search(self):
        def options(query=''):
            page = self.client.get('/library' + query).text
            return re.findall(r'<option value="([^"]*)"', page)
        self.assertEqual(options(), [''])
        for i in range(16):
            self.save(id=i+1, artist='Alpha')
        self.save(id=17, artist='Zulu', files=library(24)['files'])
        self.assertEqual(options(), ['', 'not_found', 'ceiling'])
        self.assertEqual(options('?status=ceiling'), ['', 'not_found', 'ceiling'])
        self.assertEqual(options('?q=Alpha'), ['', 'not_found'])
        self.assertEqual(options('?q=nonexistent'), [''])
        self.save(id=18, files=[dict(id=5, codec='FLAC', bits=16)])
        self.assertIn('unknown', options())
        self.save(id=18, observed_at=9999)
        self.assertNotIn('unknown', options())

    def test_pending_combines_first_and_partial_searches(self):
        self.save(id=1, complete=None)
        self.save(id=2, complete=False)
        self.save(id=3)
        for key in ('pending', 'incomplete'):
            page = self.client.get('/library?status=' + key).text
            self.assertEqual(page.count('<article>'), 2)
            self.assertEqual(page.count('value="pending"'), 1)
            self.assertNotIn('value="incomplete"', page)
            self.assertIn('The saved Tidarr search is incomplete', page)
            self.assertIn('The catalog comparison is pending', page)

    def test_cached_filters_follow_choices_and_dual_offers(self):
        from music_upgrader.offline_choices import choices, choose
        sid = self.save([candidate(1, catalog_quality='LOSSLESS'), candidate(40, title='Record (Live)')],
                        files=[dict(id=5, codec='AAC')])
        for key in ('recommend', 'review'):
            page = self.client.get('/library?status=' + key).text
            self.assertIn('value="review"', page)
            self.assertIn('value="recommend"', page)
            self.assertIn(sid, page)
        state = choices(self.store, self.store.inspect(sid))
        choose(self.store, sid, 'accept', 40, state['revision'])
        page = self.client.get('/library').text
        self.assertNotIn('value="review"', page)
        self.assertIn('value="recommend"', page)

    def test_pagination_and_filter(self):
        for i in range(32):
            self.save(id=i+1, title=f'Album {i:02d}')
        self.assertEqual(self.client.get('/library').text.count('<article>'), 15)
        page = self.client.get('/library?page=2&q=album&status=not_found').text
        self.assertEqual(page.count('role="tooltip"'), 15)
        self.assertIn('page=3&amp;q=album&amp;status=not_found', page)
        self.assertIn('max="3" value="2"', page)
        self.assertIn('of 3', page)
        self.assertNotIn('<a href="/settings">Settings</a>', self.client.get('/').text)
        self.assertEqual(self.client.get('/library?page=99').status_code, 303)
        self.assertEqual(self.client.get('/library?page=3').text.count('<article>'), 2)
        self.assertEqual(self.client.get('/library?q=album+22').text.count('<article>'), 1)
