"""Authenticated, single-process discovery service. Provider reads are opt-in."""
import argparse
from collections import deque
from datetime import timedelta
import fcntl
import os
from pathlib import Path
import secrets
import signal
import stat
import threading
import time

from flask import abort, url_for, g, redirect, render_template, request, session
from waitress import serve
from werkzeug.security import check_password_hash

from .adapters import LidarrClient
from .track_matching import mbid
from .authentication import PasswordStore
from .offline_portal import create_portal
from .offline_store import EvidenceStore, VERSION


def read_secret(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ValueError('Expected an owner-only secret file')
    value = path.read_text().strip()
    if not value:
        raise ValueError('Empty secret file')
    return value


def prepare_database(database):
    """Re-evaluate saved evidence after an engine change, before serving lists."""
    with EvidenceStore(database) as store:
        # Inventory reconciliation can exceed SQLite's page cache. WAL keeps
        # portal readers on the previous committed snapshot during a large write.
        if store._db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
            raise RuntimeError('Discovery requires local SQLite WAL support')
        while True:
            batch = store._db.execute(
                'SELECT id FROM snapshots s WHERE NOT EXISTS '
                '(SELECT 1 FROM decisions WHERE snapshot_id=s.id AND version=?) LIMIT 64',
                (VERSION,)).fetchall()
            if not batch:
                break
            for sid, in batch:
                store.replay(sid)


def create_app(database, *, password_hash=None, no_password=False, session_secret, trusted_hosts=(), search=None,
               edition=None, secure_cookie=False, sync_config=None):
    if len(session_secret) < 32:
        raise ValueError('Session secret must have at least 32 characters')
    password = None if no_password else PasswordStore(Path(database).with_name('admin-password-hash'), password_hash)
    prepare_database(database)
    if sync_config and sync_config.enabled:
        from .v2_sync import initialize_sync
        with EvidenceStore(database) as store:
            initialize_sync(store)
    failures = deque(maxlen=8)
    login_lock = threading.Lock()

    def configure(app):
        app.config.update(
            SECRET_KEY=session_secret, SESSION_COOKIE_NAME='upgrader_v2',
            SESSION_COOKIE_SECURE=secure_cookie, SESSION_COOKIE_SAMESITE='Strict',
            SESSION_COOKIE_HTTPONLY=True, PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
            SESSION_REFRESH_EACH_REQUEST=False, MAX_CONTENT_LENGTH=16384,
            TRUSTED_HOSTS=['localhost', '127.0.0.1', *trusted_hosts],
            NO_PASSWORD=no_password, SYNC_CONFIG=sync_config)
        app.jinja_env.globals.update(v2_runtime=True)
        # The portal CSRF token is private to this process and authenticated pages.
        generation = secrets.token_hex(32)

        @app.before_request
        def authenticate():
            if request.routing_exception is not None:
                raise request.routing_exception
            if no_password or request.endpoint in ('health', 'ready', 'login', 'favicon'):
                return
            if session.get('owner') != generation:
                if request.method not in ('GET', 'HEAD') and 'owner' not in session:
                    abort(403)
                return redirect('/login', 303)

        if sync_config and sync_config.enabled:
            from .v2_sync import verify_upgrade
            app.jinja_env.globals.update(can_verify=True)

            @app.post('/album/<sid>/verify')
            def verify(sid):
                client = LidarrClient(sync_config.lidarr_url, sync_config.lidarr_key)
                try:
                    current, outcome = verify_upgrade(
                        g.store, sync_config, sid, client, request.form.get('revision'))
                except KeyError:
                    return redirect(url_for('detail', sid=sid, changed=1), 303)
                except (ValueError, TypeError, AttributeError, OverflowError, OSError):
                    current, outcome = sid, 'unavailable'
                return redirect(url_for('detail', sid=current, verification=outcome), 303)

        @app.get('/album/<sid>/lidarr')
        def lidarr_album(sid):
            if not sync_config or not sync_config.enabled:
                abort(404)
            try:
                album = g.store.inspect(sid)['library']
            except KeyError:
                abort(404)
            if album.get('available') is False:
                abort(404)
            client = LidarrClient(sync_config.lidarr_url, sync_config.lidarr_key)
            identifier = mbid(album.get('musicbrainz_release_group_id'))
            if not identifier:
                try:
                    record = client.album(album['id'])
                except ValueError:
                    return 'Could not open this album in Lidarr. Check Lidarr access and try again.', 502
                if isinstance(record, dict) and record.get('id') == album['id']:
                    identifier = mbid(record.get('foreignAlbumId'))
            if not identifier:
                return 'Lidarr has no album link for this record.', 404
            return redirect(f'{client.base_url}/album/{identifier}', 303)

        @app.get('/healthz')
        def health():
            return 'ok\n'

        @app.get('/readyz')
        def ready():
            worker = app.extensions.get('sync_thread')
            if worker and not worker.is_alive():
                return 'sync stopped\n', 503
            return 'ready\n'

        @app.route('/login', methods=['GET', 'POST'])
        def login():
            if no_password:
                return redirect('/', 303)
            csrf = session.setdefault('login_csrf', secrets.token_hex(32))
            if request.method == 'GET':
                return render_template('login-v2.html', login_csrf=csrf)
            if request.form.get('csrf') != csrf:
                abort(403)
            with login_lock:
                now = time.monotonic()
                if len(failures) == failures.maxlen and now - failures[0] < 60:
                    return 'Try again later.', 429, {'Retry-After': '60'}
                value = request.form.get('password', '')
                if not value or not check_password_hash(password.current_hash, value):
                    failures.append(now)
                    return render_template('login-v2.html', login_csrf=csrf, failed=True), 401
                failures.clear()
            session.clear()
            session.permanent = True
            session['owner'] = generation
            return redirect('/', 303)

        @app.post('/logout')
        def logout():
            if no_password:
                return redirect('/', 303)
            session.clear()
            return redirect('/login', 303)

    return create_portal(database, search, edition, configure=configure)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, default=Path('/state/discovery.sqlite'))
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=8787)
    parser.add_argument('--trusted-host', action='append', default=[])
    parser.add_argument('--secure-cookie', action='store_true')
    parser.add_argument('--no-password', action='store_true', help='Allow anyone with network access to manage the portal')
    parser.add_argument('--admin-password-hash-file', type=Path, default=Path('/run/secrets/admin-password-hash'))
    parser.add_argument('--session-secret-file', type=Path, default=Path('/run/secrets/session-secret'))
    parser.add_argument('--tidarr-search')
    parser.add_argument('--tidarr-edition')
    parser.add_argument('--manual-reserve', type=int, default=0)
    parser.add_argument('--rolling-24h', action='store_true')
    parser.add_argument('--enable-sync', action='store_true')
    parser.add_argument('--territory', default='US')
    for service in ('lidarr', 'tidarr'):
        parser.add_argument(f'--{service}-url')
        parser.add_argument(f'--{service}-api-key-file', type=Path)
        parser.add_argument(f'--{service}-limit', type=int, default=0)
    args = parser.parse_args(argv)
    if args.manual_reserve < 0 or (args.manual_reserve and
            (not args.rolling_24h or args.manual_reserve >= args.tidarr_limit)):
        parser.error('Manual reserve must be smaller than the rolling Tidarr limit')
    if args.enable_sync and not (args.lidarr_url and args.tidarr_url and args.lidarr_api_key_file
                                 and args.tidarr_limit > 0):
        parser.error('Sync requires both origins, a Lidarr key file and a positive Tidarr limit')
    return args


def main():
    os.umask(0o077)
    args = arguments()
    with open(str(args.database) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = None
        if args.enable_sync:
            from .v2_sync import SyncConfig, run
            config = SyncConfig(lidarr_url=args.lidarr_url, tidarr_url=args.tidarr_url,
                                lidarr_key=read_secret(args.lidarr_api_key_file),
                                tidarr_key=read_secret(args.tidarr_api_key_file) if args.tidarr_api_key_file else '',
                                territory=args.territory, lidarr_limit=args.lidarr_limit,
                                tidarr_limit=args.tidarr_limit, manual_reserve=args.manual_reserve,
                                rolling_24h=args.rolling_24h, enabled=True)
        app = create_app(args.database, no_password=args.no_password,
                         password_hash=None if args.no_password else read_secret(args.admin_password_hash_file),
                         session_secret=read_secret(args.session_secret_file), trusted_hosts=args.trusted_host,
                         secure_cookie=args.secure_cookie, search=args.tidarr_search,
                         edition=args.tidarr_edition, sync_config=config)
        stop = threading.Event()
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        if config:
            worker = threading.Thread(target=run, args=(args.database, config, stop), daemon=True)
            app.extensions['sync_thread'] = worker
            worker.start()
        try:
            serve(app, host=args.host, port=args.port, threads=4, clear_untrusted_proxy_headers=True,
                  max_request_body_size=16384, max_request_header_size=16384)
        finally:
            stop.set()
            if config:
                worker.join()


if __name__ == '__main__':
    main()
