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
