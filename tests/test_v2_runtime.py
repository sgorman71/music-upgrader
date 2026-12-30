"""Exercise only isolated disposable discovery databases."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import re
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from music_upgrader.offline_store import EvidenceStore
from music_upgrader.v2_runtime import arguments, create_app, read_secret
from test_offline_store import library, candidate


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.database = Path(tmp.name) / 'discovery.sqlite'
        self.password = secrets.token_urlsafe()
        self.settings = dict(password_hash=generate_password_hash(self.password, method='pbkdf2:sha256:1000'),
                             session_secret=secrets.token_urlsafe(48))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('Network')))

    def verification(self, lossy=False, accepted=False):
        from music_upgrader.v2_sync import SyncConfig
        from test_v2_sync import fixtures
        config = SyncConfig('https://library.invalid', 'https://catalog.invalid', 'fixture',
                            enabled=True, rolling_24h=True, tidarr_limit=1500, manual_reserve=100)
        client = create_app(self.database, no_password=True, sync_config=config,
                            session_secret=self.settings['session_secret']).test_client()
        store = self.enterContext(EvidenceStore(self.database))
        lib = library()
        if lossy:
            lib['files'][0].update(codec='MP3', bits=None)
        edition = candidate(9, catalog_quality='LOSSLESS' if lossy else 'HI_RES_LOSSLESS')
        if accepted:
            for n, title in enumerate(['Mount Pilot', 'Three', 'Four', 'Bonus'], 2):
                lib['tracks'].append(dict(lib['tracks'][0], title=title, number=n, file_id=n+5))
                lib['files'].append(dict(lib['files'][0], id=n+5))
                if title != 'Bonus':
                    edition['tracks'].append(dict(edition['tracks'][0], title=title, number=n))
        sid = store.ingest(lib, [edition],
                           territory='US', search_complete=True)['snapshot_id']
        if accepted:
            from music_upgrader.offline_choices import choose, choices
            choose(store, sid, 'accept', 9, choices(store, store.inspect(sid))['revision'])
        db = store._db
        db.execute("INSERT INTO sync_queue VALUES (1,'US','old',42)")
        db.execute("INSERT INTO sync_jobs(album_id,territory,snapshot) VALUES (1,'US',?)", (sid,))
        lidarr = self.enterContext(patch('music_upgrader.v2_runtime.LidarrClient')).return_value
        f = fixtures(16 if lossy else 24)
        lidarr.album.return_value = f['/api/v1/album/1']
        lidarr.tracks.return_value = f['/api/v1/track']
        lidarr.track_files.return_value = f['/api/v1/trackfile']
        page = client.get('/').text
        self.assertIn('Verify Upgrade', page)
        self.assertIn('Verify Upgrade', client.get('/album/' + sid).text)
        csrf = re.search('name="csrf" value="(.*?)"', page)[1]
        path = '/album/' + sid + '/verify'
        self.assertEqual(client.post(path).status_code, 403)
        lidarr.album.assert_not_called()
        def verify():
            return client.post(path, data=dict(csrf=csrf), follow_redirects=True).text
        return client, db, lidarr, verify

    def test_verify_replacement_with_new_track_count_and_stale_resubmit(self):
        from music_upgrader.v2_sync import WAIT_FOR_CHANGE
        client, db, api, verify = self.verification()
        api.album.return_value['statistics'].update(trackCount=2, trackFileCount=2)
        api.tracks.return_value.append(dict(api.tracks.return_value[0], id=6, trackNumber=2, trackFileId=7))
        api.track_files.return_value.append(dict(api.track_files.return_value[0], id=7))
        page = verify()
        self.assertIn('Upgrade verified', page)
        self.assertIn('All 2 tracks verified', page)
        self.assertIn('16-bit FLAC · 44.1 kHz → 24-bit FLAC · 44.1 kHz', page)
        self.assertNotIn('Verify Upgrade', client.get('/').text)
        self.assertEqual(db.execute('SELECT due FROM sync_queue').fetchone()[0], WAIT_FOR_CHANGE)
        verify()
        api.album.assert_called_once_with(1)
        self.assertEqual(db.execute('SELECT lidarr_used,tidarr_used FROM sync_state').fetchone(), (3, 0))
        self.assertEqual(db.execute('SELECT count(*) FROM upgrade_verifications').fetchone()[0], 1)

    def test_verify_accepted_edition_with_gap(self):
        client, db, api, verify = self.verification(lossy=True, accepted=True)
        api.album.return_value['statistics'].update(trackCount=5, trackFileCount=4)
        tracks, files = api.tracks.return_value, api.track_files.return_value
        for n, title in enumerate(['Mt Pilot', 'Bonus', 'Three', 'Wrong'], 2):
            tracks.append(dict(tracks[0], title=title, id=n+10, trackNumber=n,
                               hasFile=n != 3, trackFileId=n+4 if n != 3 else 0))
            if n != 3:
                files.append(dict(files[0], id=n+4))
        self.assertIn('Retry verification', verify())
        tracks[-1].update(title='Four', trackFileId=4)
        self.assertIn('Retry verification', verify())
        tracks[-1]['trackFileId'] = 9
        page = verify()
        self.assertIn('All 4 tracks verified', page)
        self.assertIn('Omitted from the accepted edition: Bonus', page)
        self.assertIn('Omitted tracks: Bonus', page)
        self.assertNotIn('Verify Upgrade', client.get('/').text)
        self.assertEqual(db.execute('SELECT tidarr_used FROM sync_state').fetchone()[0], 0)

    def test_verify_lossy_to_cd_reschedules(self):
        from music_upgrader.v2_sync import DAY
        client, db, api, verify = self.verification(lossy=True)
        self.assertIn('MP3 · 44.1 kHz → 16-bit FLAC · 44.1 kHz', verify())
        delay, = db.execute('SELECT due-verified_at FROM sync_queue,upgrade_verifications').fetchone()
        self.assertIn(delay, range(30 * DAY, 61 * DAY, DAY))
        self.assertNotIn('Verify Upgrade', client.get('/').text)

    def test_verify_higher_rate_and_retire_saved_offer(self):
        from music_upgrader.v2_sync import DAY
        client, db, api, verify = self.verification()
        media = api.track_files.return_value[0]['mediaInfo']
        media.update(audioBits='16bit', audioSampleRate='32kHz')
        self.assertIn('does not show a higher quality', verify())
        media['audioSampleRate'] = '192kHz'
        page = verify()
        self.assertIn('16-bit FLAC · 44.1 kHz → 16-bit FLAC · 192 kHz', page)
        self.assertIn('192 kHz', client.get('/library').text)
        self.assertNotIn('Verify Upgrade', client.get('/').text)
        delay, = db.execute('SELECT due-verified_at FROM sync_queue,upgrade_verifications').fetchone()
        self.assertIn(delay, range(30 * DAY, 61 * DAY, DAY))
        self.assertEqual(db.execute('SELECT tidarr_used FROM sync_state').fetchone()[0], 0)

    def test_rate_gain_requires_every_file_and_no_bit_depth_loss(self):
        from music_upgrader.v2_sync import _higher_sample_rate
        old = library()
        replacement = library()
        f = replacement['files'][0]
        f['sample_rate_hz'] = 48000
        self.assertTrue(_higher_sample_rate(old, replacement))
        self.assertFalse(_higher_sample_rate(library(24), replacement))
        for rate in [44100, 32000, None]:
            replacement['files'] = [f, dict(f, sample_rate_hz=rate)]
            self.assertFalse(_higher_sample_rate(old, replacement))

    def test_verify_preserves_offer_on_failure_or_partial_replacement(self):
        client, db, api, verify = self.verification()
        api.album.side_effect = ValueError('invalid response')
        self.assertIn('Retry verification', verify())
        api.album.side_effect = None
        api.track_files.return_value[0]['mediaInfo']['audioBits'] = '16bit'
        self.assertIn('does not show a higher quality', verify())
        api.album.return_value['statistics'].update(trackCount=2, trackFileCount=2)
        self.assertIn('could not confirm', verify())
        api.tracks.return_value.append(dict(api.tracks.return_value[0], id=6, trackNumber=2, trackFileId=7))
        api.track_files.return_value.append(dict(id=7, albumId=1, mediaInfo=dict(audioCodec='FLAC', audioBits='24bit')))
        self.assertIn('mixed file qualities', verify())
        self.assertEqual(db.execute('SELECT due FROM sync_queue').fetchone(), (42,))
        self.assertEqual(db.execute('SELECT count(*) FROM snapshots').fetchone(), (1,))
        self.assertIn('Verify Upgrade', client.get('/').text)

    def test_private_network_forms_and_settings(self):
        from music_upgrader.offline_watch import Watchlist

        def browser():
            return create_app(self.database, no_password=True,
                              session_secret=self.settings['session_secret']).test_client()

        first = browser()
        with EvidenceStore(self.database) as store:
            sid = store.ingest(library(), [], territory='US', search_complete=True)['snapshot_id']
            Watchlist(store).watch(1, 'US')
        self.assertEqual(first.get('/').status_code, 200)
        self.assertEqual(first.get('/login').location, '/')
        settings = first.get('/settings').text
        self.assertNotIn('Sign out', settings)
        self.assertNotIn('<a href="/settings">Settings</a>', settings)
        page = first.get('/album/' + sid).text
        token = re.search('name="csrf" value="([^"]+)"', page)[1]
        path = '/watch/' + sid + '/stop'
        second = browser()
        for data in ({}, {'csrf': 'expired'}, {'csrf': token}):
            response = second.post(path, data=data)
            self.assertEqual(response.status_code, 403)
            self.assertIn('No changes were made', response.text)
        self.assertIn('Stop watching', second.get('/album/' + sid).text)
        second.set_cookie('upgrader_v2', first.get_cookie('upgrader_v2').value)
        result = second.post(path, data={'csrf': token}, follow_redirects=True)
        self.assertIn('Stopped watching.', result.text)
        self.assertNotIn('Stop watching', result.text)

    def client(self):
        app = create_app(self.database, **self.settings)
        app.testing = True
        return app.test_client()

    def login(self, client):
        body = client.get('/login').text
        csrf = re.search('name="csrf" value="([^"]+)"', body)[1]
        self.assertEqual(client.post('/login', data={'password': self.password}).status_code, 403)
        data = {'csrf': csrf, 'password': self.password}
        self.assertEqual(client.post('/login', data=data).status_code, 303)

    def test_album_shortcuts(self):
        from music_upgrader.v2_sync import SyncConfig
        group = '1711c59f-2c12-4574-86a7-736aeff6c704'
        self.settings.update(sync_config=SyncConfig('https://library.invalid', 'https://catalog.invalid',
                                                   secrets.token_hex(), enabled=True, tidarr_limit=1),
                             search='https://catalog.invalid/search/{query}',
                             edition='https://catalog.invalid/album/{id}')
        client = self.client()
        self.login(client)
        with EvidenceStore(self.database) as store:
            def save(i, **kwargs):
                return store.ingest(dict(library(), id=i, **kwargs), [], territory='US')['snapshot_id']
            known = save(1, musicbrainz_release_group_id=group)
            legacy = save(2, artist='A & B', title='C/D?')
            removed = save(3, available=False)
        with patch('music_upgrader.v2_runtime.LidarrClient.album') as lookup:
            page = client.get('/album/' + legacy).text
            self.assertIn('View in Lidarr', page)
            self.assertIn('Search in Tidarr', page)
            self.assertIn('https://catalog.invalid/search/A%20%26%20B%20C%2FD%3F', page)
            def open_album(sid):
                return client.get('/album/' + sid + '/lidarr')
            self.assertEqual(open_album(known).location, 'https://library.invalid/album/' + group)
            self.assertEqual(open_album(removed).status_code, 404)
            lookup.assert_not_called()
            lookup.return_value = dict(id=2, foreignAlbumId=group)
            self.assertEqual(open_album(legacy).location, 'https://library.invalid/album/' + group)
            lookup.assert_called_once_with(2)
            lookup.return_value = dict(id=2, foreignAlbumId='//invalid')
            self.assertEqual(open_album(legacy).status_code, 404)

    def test_green_icon_before_and_after_login(self):
        client = self.client()
        for path in ('/favicon.svg', '/favicon.ico'):
            with client.get(path) as icon:
                self.assertEqual(icon.status_code, 200)
                self.assertEqual(icon.mimetype, 'image/svg+xml')
                self.assertIn('#006747', icon.text)
        self.assertEqual(client.get('/').status_code, 303)
        login = client.get('/login')
        self.login(client)
        for response in (login, client.get('/')):
            self.assertEqual(response.status_code, 200)
            self.assertIn('rel="icon" type="image/svg+xml" href="/favicon.svg"', response.text)
            self.assertIn("img-src 'self'", response.headers['Content-Security-Policy'])

    def test_imported_watch_preferences_in_settings(self):
        from music_upgrader.offline_watch import set_watch_settings
        client = self.client()
        self.login(client)
        for enabled, hours, display in ((True, 24, '24 hours'), (False, 12, 'Off')):
            with EvidenceStore(self.database) as store:
                set_watch_settings(store, enabled=enabled, hours=hours)
            self.assertIn('Watch interval · ' + display, client.get('/settings').text)

    def test_library_reads_during_inventory_cache_spill(self):
        client = self.client()
        self.login(client)
        with EvidenceStore(self.database) as writer:
            self.assertEqual(writer._db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            writer._db.execute('PRAGMA cache_size=10')
            writer._db.execute('BEGIN IMMEDIATE')
            try:
                writer._db.execute("INSERT INTO albums VALUES ('test', zeroblob(500000))")
                self.assertEqual(client.get('/library').status_code, 200)
                self.assertEqual(client.get('/watchlist').status_code, 200)
            finally:
                writer._db.rollback()

    def test_protected_portal_and_logout(self):
        client = self.client()
        self.assertEqual(client.get('/healthz').status_code, 200)
        self.assertEqual(client.get('/readyz').status_code, 200)
        self.assertEqual(client.get('/', base_url='http://unexpected.invalid').status_code, 400)
        with patch('music_upgrader.offline_portal.EvidenceStore', side_effect=AssertionError('DB')):
            self.assertEqual(client.get('/library').location, '/login')
            self.assertEqual(client.post('/settings').status_code, 403)
        self.login(client)
        self.assertEqual(client.get('/library').status_code, 200)
        self.assertEqual(client.get('/plans').status_code, 404)
        self.assertEqual(client.post('/settings/discovery').status_code, 403)
        settings = client.get('/settings').text
        self.assertNotIn('Offline preview', settings)
        self.assertIn('/logout', settings)
        token = re.search('name="csrf" value="([^"]+)"', settings)[1]
        self.assertEqual(client.post('/logout').status_code, 403)
        self.assertEqual(client.post('/logout', data={'csrf': token}).status_code, 303)
        self.assertEqual(client.get('/library').location, '/login')

    def test_replay_prior_version_once(self):
        with EvidenceStore(self.database) as store:
            store.ingest(library(), [candidate(8)], territory='US', search_complete=True, version='old')
        client = self.client()
        self.login(client)
        self.assertIn('Record', client.get('/library').text)
        self.client()
        with EvidenceStore(self.database) as store:
            self.assertEqual(store.counts()['decisions'], 2)

    def test_default_off_and_owner_only_files(self):
        self.assertFalse(arguments([]).enable_sync)
        args = arguments(['--enable-sync', '--lidarr-url', 'http://library.invalid',
                          '--tidarr-url', 'http://catalog.invalid', '--lidarr-api-key-file', 'key',
                          '--tidarr-limit', '500', '--rolling-24h'])
        self.assertEqual((args.lidarr_limit, args.tidarr_limit), (0, 500))
        self.assertEqual(arguments(['--rolling-24h', '--tidarr-limit', '1500',
                                    '--manual-reserve', '100']).manual_reserve, 100)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            arguments(['--rolling-24h', '--tidarr-limit', '100', '--manual-reserve', '100'])
        self.assertFalse(arguments([]).rolling_24h)
        self.assertTrue(arguments(['--rolling-24h']).rolling_24h)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            arguments(['--enable-sync'])
        path = self.database.with_name('session')
        path.write_text(self.settings['session_secret'])
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            read_secret(path)
        path.chmod(0o600)
        self.assertEqual(read_secret(path), self.settings['session_secret'])

    def test_pause_is_protected_and_durable(self):
        from music_upgrader.v2_sync import SyncConfig, status
        self.settings['sync_config'] = SyncConfig(
            'https://lidarr.invalid', 'https://tidarr.invalid', secrets.token_hex(),
            lidarr_limit=2, tidarr_limit=3, enabled=True)
        client = self.client()
        self.login(client)
        page = client.get('/settings').text
        self.assertIn('Resume', page)
        self.assertIn('Lidarr 0 (unlimited)', page)
        self.assertIn('Tidarr 0 of 3', page)
        token = re.search('name="csrf" value="([^"]+)"', page)[1]
        for action in ('resume', 'pause'):
            self.assertEqual(client.post('/settings/discovery', data={'action': action}).status_code, 403)
            response = client.post('/settings/discovery', data={'action': action, 'csrf': token})
            self.assertEqual(response.status_code, 303)
            with EvidenceStore(self.database) as store:
                values = status(store)
                self.assertEqual(values['paused'], action == 'pause')
                self.assertEqual(values['tidarr_used'] + values['lidarr_used'], 0)

    def test_image_includes_assets_and_excludes_workflow(self):
        repo = Path(__file__).resolve().parents[1]
        rules = (repo / '.dockerignore').read_text().splitlines()
        docker = (repo / 'Dockerfile.v2').read_text()
        for asset in (repo / 'src/music_upgrader/offline-ui').glob('*.html'):
            self.assertIn('!' + asset.relative_to(repo).as_posix(), rules)
        self.assertIn('ENTRYPOINT ["python", "-m", "music_upgrader.v2_runtime"]', docker)
        self.assertIn('--require-hashes', docker)
        self.assertIn('USER ${APP_UID}:${APP_GID}', docker)
        for blocked in ('worker.py', 'workflow.py', 'acquisition.py', 'COPY src/ ', 'ffmpeg'):
            self.assertNotIn(blocked, docker)
