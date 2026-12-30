"""Loopback-only discovery UI. No v1 service or download endpoints."""
from datetime import datetime
import json
from pathlib import Path
import secrets
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from flask import Flask, abort, g, redirect, render_template, request, send_file, session, url_for, render_template_string

from .offline_choices import choices, choose, initialize_choices, latest_id
from .policy import LOSSLESS, LOSSY
from .offline_store import EvidenceStore, VERSION
from .offline_watch import Watchlist, LATEST_SQL

PAGE_SIZE = 15
STATUS_HELP = {
    'saved': 'Your previous decision is saved. There is nothing to review right now.',
    'recommend': 'Your library quality is on the left. Tidarr lists a higher quality on the right. Open the album to compare.',
    'review': 'Tidarr lists a possible improvement on the right. Check the track match before choosing this edition.',
    'no_upgrade': 'The album matches, but the catalog shows no quality improvement over your files.',
    'hires_unverified': 'The album matches in lossless quality. The saved catalog data cannot confirm Hi-Res availability.',
    'incomplete': 'The search or edition details are incomplete. Discovery needs more information.',
    'not_found': 'The completed search found no matching edition. Open the album to watch for one.',
    'ceiling': 'You already have 24-bit FLAC. Upgrader skips further searches for this album.',
    'unknown': 'File quality information is incomplete.',
    'coverage': 'The saved tracks and files cannot be paired one to one.',
    'pending': 'Library quality is confirmed. The catalog comparison is pending.',
    'unavailable': 'The library copy is unavailable for comparison.',
    'error': 'The service could not finish checking this album.',
}
LABELS = dict(saved='No action needed', recommend='Potential upgrade', no_upgrade='Matched · no upgrade indicated',
              review='Needs review', incomplete='Incomplete evidence',
              not_found='Not found', ceiling='24-bit FLAC', unknown='Check Lidarr quality',
              coverage='Incomplete track coverage', pending='Awaiting catalog check',
              unavailable='Library unavailable', error='Service error')
REASONS = dict(pending=STATUS_HELP['pending'], hires_unverified='This saved lossless label lacks Hi-Res tags. Recheck catalog quality.',
               quality_unknown='Catalog or file quality is uncertain.',
               search_incomplete='The full search result list was not saved.',
               candidate_incomplete='Some editions lack complete evidence.',
               ceiling='Already at the 24-bit FLAC ceiling. Discovery paused.',
               not_found='No match in the complete saved search.',
               tracks_review='Check the recording versions before choosing this edition.',
               tracks_incomplete='Some original tracks are missing.',
               artist_credit='Check the artist credit.',
               identity_uncertain='Album identity is uncertain.',
               quality_none='The catalog shows no quality improvement.',
               quality_potential='Estimated from catalog labels. File quality is unverified.')


def library_status(row, album):
    """Explain the saved gate without changing the matching evidence."""
    if row['status'] == 'incomplete' and row['search_complete'] is None and not row['candidate_count']:
        row.update(status='pending', reason='pending')
        return
    if row['status'] != 'unknown':
        return
    tracks, files = album.get('tracks') or [], album.get('files') or []
    ids = {f.get('id') for f in files}
    paired = {t.get('file_id') for t in tracks if t.get('has_file') is not False}
    if album.get('sync_error'):
        issue = 'The Lidarr sync did not finish. The saved album details may be incomplete.'
    elif not tracks:
        issue = 'No track list was saved. File quality alone cannot confirm coverage of every track.'
    elif not files:
        issue = 'No file records were returned for this album.'
    elif len(tracks) != len(files) or album.get('file_count', len(files)) != len(files) or (
            album.get('track_count', len(tracks)) != len(tracks)):
        issue = (f"Lidarr reports {album.get('track_count', len(tracks))} tracks and "
                 f"{album.get('file_count', len(files))} files. The saved list contains "
                 f"{len(tracks)} tracks and {len(files)} files.")
    elif len(ids) != len(files) or not all(ids) or ids != paired:
        issue = 'Some tracks have missing or duplicate file links in Lidarr.'
    elif album.get('complete') is False:
        issue = 'Track or disc numbering is incomplete in Lidarr.'
    else:
        missing = set()
        for item in files:
            codec = (item.get('codec') or '').lower()
            if codec in LOSSY or (codec == 'flac' and item.get('bits') == 24):
                continue
            if codec not in LOSSLESS:
                missing.add('recognized codec')
                continue
            for field, label in [('bits', 'bit depth'), ('sample_rate_hz', 'sample rate')]:
                if type(item.get(field)) is not int or item[field] <= 0:
                    missing.add(label)
        row['explanation'] = 'Check Lidarr file details for missing or invalid ' + ', '.join(sorted(missing)) + '.'
        return
    row.update(status='coverage', explanation=issue)


def quality(album):
    labels = set()
    for item in album.get('files') or []:
        bits = item.get('bits')
        labels.add((f'{bits}-bit ' if bits else '') + (item.get('codec') or 'Unknown').upper())
    return ' / '.join(sorted(labels)) or 'Check Lidarr'


def validate_link(template, token):
    if template is None:
        return
    parts = urlsplit(template)
    if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
            or token in parts.netloc or token not in template or '\\' in template):
        raise ValueError('Invalid Tidarr URL template')


def watch_label(watch, state):
    if state['upgrade']:
        return 'Upgrade available'
    if state['review']:
        return 'Check edition in Review'
    if watch['decision'] in ('recommend', 'review'):
        return 'No action needed'
    return watch['label']


def create_portal(path, search=None, edition=None, *, configure=None):
    validate_link(search, '{query}')
    validate_link(edition, '{id}')
    if not Path(path).is_file():
        raise ValueError('Provide a detached v2 database copy')
    with EvidenceStore(path) as store:
        Watchlist(store).refresh()
        initialize_choices(store)
    app = Flask(__name__, static_folder=None, template_folder="offline-ui")
    app.config['TRUSTED_HOSTS'] = ['127.0.0.1', 'localhost']
    token = secrets.token_hex(32)
    app.jinja_env.globals.update(labels=LABELS, status_help=STATUS_HELP, reasons=REASONS, csrf=token, quality=quality,
                                  search=bool(search), edition=bool(edition), version=VERSION)
    display_zone = ZoneInfo('America/New_York')
    app.jinja_env.filters['local_time'] = lambda ms: (
        datetime.fromtimestamp(ms / 1000, display_zone).strftime('%d %b %Y · %H:%M %Z')
        if ms is not None else '—')

    if configure is not None:
        configure(app)

    @app.get('/favicon.ico')
    @app.get('/favicon.svg')
    def favicon():
        return send_file(Path(app.root_path) / 'offline-ui' / 'favicon.svg', mimetype='image/svg+xml')

    @app.context_processor
    def form_context():
        return {'csrf': g.get('csrf', token)}

    @app.errorhandler(403)
    def stale_form(error):
        sid = (request.view_args or {}).get('sid')
        target = url_for('detail', sid=sid) if sid else '/settings' if request.path.startswith('/settings') else '/'
        return render_template_string('''<!doctype html><title>Refresh required</title>
            <h1>This form could not be verified</h1><p>No changes were made.</p>
            <a href="{{ target }}">Reload the page and try again</a>''', target=target), 403

    @app.before_request
    def begin():
        # The sign-in form has a separate, per-session token.
        if request.endpoint in ('login', 'health', 'favicon'):
            return
        g.csrf = token
        if app.config.get('NO_PASSWORD') and request.endpoint != 'ready':
            g.csrf = session.setdefault('form_token', secrets.token_hex(32))
        if request.method == 'POST' and request.form.get('csrf') != g.csrf:
            abort(403)
        g.store = EvidenceStore(path)
        g.watch = Watchlist(g.store)
        g.theme = request.cookies.get('theme', 'system')
        g.now = g.watch.clock()

    @app.teardown_request
    def close(error):
        if 'store' in g:
            g.store.__exit__(None, None, None)

    @app.after_request
    def secure(response):
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                                 'Content-Security-Policy': "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
                                 "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})
        return response

    def handoff(album, tid):
        if tid and edition:
            return edition.replace('{id}', quote(str(tid), safe='')), 'Open edition in Tidarr'
        if search:
            query = album['artist'] + ' ' + album['title']
            return search.replace('{query}', quote(query, safe='')), 'Search Tidarr by artist and album'
        return None

    def action_rows(view, offset):
        # Apply user decisions before pagination, including accepted alternate editions.
        counts = dict(upgrades=0, review=0)
        rows = []
        query = f"""SELECT l.id FROM ({LATEST_SQL}) l JOIN decisions d ON d.snapshot_id=l.id
                    JOIN albums a ON a.digest=l.library WHERE d.version=? AND
                    json_extract(d.outcome,'$.status') IN ('recommend','review','no_upgrade')
                    ORDER BY json_extract(a.metadata,'$.artist') COLLATE NOCASE,l.id"""
        for sid, in g.store._db.execute(query, (VERSION,)):
            data = g.store.inspect(sid)
            state = choices(g.store, data)
            for key, option in [('upgrades', 'upgrade'), ('review', 'review')]:
                best = state[option]
                if not best:
                    continue
                if view == key and offset <= counts[key] < offset + PAGE_SIZE:
                    rows.append(dict(data['decision'], library=data['library'], best=best,
                                     revision=state['revision'], status='recommend' if key == 'upgrades' else 'review',
                                     link=handoff(data['library'], best['tidal_id'])))
                counts[key] += 1
        return rows, counts

    @app.get('/')
    @app.get('/<any(library,watchlist,settings,review):view>')
    def home(view='upgrades'):
        page = request.args.get('page', 1, type=int)
        if not 1 <= page <= 1000000:
            abort(400)
        total = 0
        offset = (page - 1) * PAGE_SIZE
        q = request.args.get('q', '').strip()[:250]
        status = request.args.get('status', '')
        rows, counts = [], {}
        if view == 'watchlist':
            loader = g.watch.missing_page if status == 'missing' else g.watch.page
            total = g.watch.list_count(missing=status == 'missing')
            rows = loader(offset=offset, limit=PAGE_SIZE)
            for row in rows:
                if row['decision'] in ('recommend', 'review', 'no_upgrade'):
                    row['label'] = watch_label(row, choices(g.store, g.store.inspect(row['snapshot_id'])))
        elif view in ('upgrades', 'review'):
            rows, counts = action_rows(view, offset)
            total = counts[view]
        elif view == 'library':
            db = g.store._db
            db.create_function('fold', 1, lambda s: (s or '').casefold())
            query = f"""SELECT s.id,a.metadata,d.outcome FROM ({LATEST_SQL}) s
                JOIN albums a ON a.digest=s.library JOIN decisions d ON d.snapshot_id=s.id
                WHERE d.version=? AND (?='' OR instr(fold(json_extract(a.metadata,'$.artist') || ' ' ||
                    json_extract(a.metadata,'$.title')),?))
                ORDER BY json_extract(a.metadata,'$.artist') COLLATE NOCASE,s.id"""
            for sid, metadata, outcome in db.execute(query, (VERSION, q, q.casefold())):
                row = json.loads(outcome)
                if not status and not offset <= total < offset + PAGE_SIZE:
                    total += 1
                    continue
                if row['status'] in ('unknown', 'incomplete'):
                    library_status(row, json.loads(metadata))
                if row['status'] in ('recommend', 'review', 'no_upgrade'):
                    state = choices(g.store, g.store.inspect(sid))
                    row['kept'] = state['kept']
                    best = state['review'] if status == 'review' else state['upgrade'] or state['review']
                    if best:
                        row.update(best=best, status='recommend' if best == state['upgrade'] else 'review',
                                   link=handoff(json.loads(metadata), best['tidal_id']))
                    elif row['status'] in ('review','recommend'):
                        row['status'] = 'saved'
                if status and status != row['status']:
                    continue
                if offset <= total < offset + PAGE_SIZE:
                    rows.append(dict(row, library=json.loads(metadata)))
                total += 1
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > pages:
            return redirect(url_for('home', view=view, page=pages, q=q, status=status), 303)
        sync = coverage = None
        cfg = app.config.get('SYNC_CONFIG')
        if view != 'library':
            from .v2_sync import progress, status as sync_status
            coverage = progress(g.store, cfg)
            if cfg and cfg.enabled:
                sync = dict(sync_status(g.store, cfg),
                            tidarr_limit=cfg.tidarr_limit)
        return render_template('offline.html', view=view, rows=rows, pages=pages, sync=sync,
                               coverage=coverage, watching=g.watch.list_count(), counts=counts, q=q, status=status, page=page)

    @app.get('/album/<sid>')
    def detail(sid):
        try:
            current = latest_id(g.store, sid)
            if current != sid:
                return redirect(url_for('detail', sid=current, changed=1), 303)
            data = g.store.inspect(sid)
        except KeyError:
            abort(404)
        key = data['library']['id'], data['territory']
        state = choices(g.store, data)
        watch = g.watch.get(*key)
        if watch:
            watch['label'] = watch_label(watch, state)
        review = state['review']
        best = state['upgrade'] or review or best_result(data)
        cfg = app.config.get('SYNC_CONFIG')
        from .v2_sync import progress
        library_status(data['decision'], data['library'])
        return render_template('offline.html', view='album', data=data, best=best, kept=state['kept'],
                               state=state, coverage=progress(g.store, cfg),
                               link=handoff(data['library'], best and best['tidal_id']),
                               watch=watch, history=g.watch.history(*key))

    @app.post('/choice/<sid>/<action>')
    def decision(sid, action):
        if action not in ('accept','reject','skip','keep','undo'):
            abort(400)
        try:
            choose(g.store, sid, action, request.form.get('target',''), request.form.get('revision',''))
        except (ValueError, KeyError):
            return redirect(url_for('detail', sid=sid, changed=1), 303)
        return redirect(url_for('detail', sid=sid, saved=action), 303)

    if configure is not None:
        @app.post('/settings/discovery')
        def control_discovery():
            cfg = app.config.get('SYNC_CONFIG')
            if not cfg or not cfg.enabled:
                abort(404)
            action = request.form.get('action')
            if action not in ('pause', 'resume'):
                abort(400)
            from .v2_sync import set_paused
            set_paused(g.store, action == 'pause')
            return redirect('/settings', 303)

    @app.post('/settings')
    def theme():
        value = request.form.get('theme')
        if value not in ('light', 'dark', 'system'):
            abort(400)
        response = redirect('/settings', 303)
        response.set_cookie('theme', value, samesite='Strict', max_age=31536000)
        return response

    @app.post('/watch/<sid>/<action>')
    def change(sid, action):
        actions = {'watch': g.watch.watch, 'stop': g.watch.unwatch,
                   'confirm': g.watch.confirm, 'read': g.watch.acknowledge}
        if action not in actions:
            abort(404)
        if action == 'confirm' and request.form.get('submitted') != 'yes':
            abort(400)
        try:
            if action != 'read' and latest_id(g.store, sid) != sid:
                return redirect(url_for('detail', sid=sid, changed=1), 303)
            data = g.store.inspect(sid)
            actions[action](data['library']['id'], data['territory'])
        except KeyError:
            abort(404)
        except ValueError:
            abort(409)
        return redirect(url_for('detail', sid=sid, stopped=1 if action == 'stop' else None), 303)

    return app


def best_result(data):
    for row in data['results']:
        if row.get('rank') == 1:
            return dict(row, album=data['candidates'][row['position'] - 1])
    return None
