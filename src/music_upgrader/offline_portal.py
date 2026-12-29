"""Loopback-only discovery UI. No v1 service or download endpoints."""
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
from urllib.parse import quote, urlsplit

from flask import Flask, abort, g, redirect, render_template, request, url_for

from .offline_store import EvidenceStore, VERSION
from .offline_watch import Watchlist, LATEST_SQL

LABELS = dict(recommend='Potential upgrade', no_upgrade='Matched · no upgrade indicated',
              review='Needs review', incomplete='Incomplete evidence',
              not_found='Not found', ceiling='24-bit FLAC', unknown='Check Lidarr quality',
              unavailable='Library unavailable', error='Service error')
REASONS = dict(hires_unverified='This saved lossless label lacks Hi-Res tags. Recheck catalog quality.',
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


def _retained(db):
    """A v1 keep decision applies only to its reconciled evidence snapshot."""
    if not any(col[1] == 'disposition' for col in db.execute('PRAGMA table_info(v1_backlog)')):
        return 'SELECT NULL AS snapshot_id WHERE 0'
    return ("SELECT DISTINCT snapshot_id FROM v1_backlog WHERE disposition='retained' "
            "AND decision='keep_current' AND snapshot_id IS NOT NULL")


def create_portal(path, search=None, edition=None, *, configure=None):
    validate_link(search, '{query}')
    validate_link(edition, '{id}')
    if not Path(path).is_file():
        raise ValueError('Provide a detached v2 database copy')
    with EvidenceStore(path) as store:
        Watchlist(store).refresh()
    app = Flask(__name__, static_folder=None, template_folder="offline-ui")
    app.config['TRUSTED_HOSTS'] = ['127.0.0.1', 'localhost']
    token = secrets.token_hex(32)
    app.jinja_env.globals.update(labels=LABELS, reasons=REASONS, csrf=token, quality=quality,
                                  search=bool(search), edition=bool(edition), version=VERSION)
    app.jinja_env.filters['utc'] = lambda ms: (
        datetime.fromtimestamp(ms / 1000, timezone.utc).strftime('%d %b %Y · %H:%M UTC')
        if ms is not None else '—')

    if configure is not None:
        configure(app)

    @app.before_request
    def begin():
        # The sign-in form has a separate, per-session token.
        if request.endpoint in ('login', 'health'):
            return
        if request.method == 'POST' and request.form.get('csrf') != token:
            abort(403)
        g.store = EvidenceStore(path)
        g.watch = Watchlist(g.store)
        g.theme = request.cookies.get('theme', 'system')
        g.alerts = g.watch.unread_count()

    @app.teardown_request
    def close(error):
        if 'store' in g:
            g.store.__exit__(None, None, None)

    @app.after_request
    def secure(response):
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                                 'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; "
                                 "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})
        return response

    def handoff(album, tid):
        if tid and edition:
            return edition.replace('{id}', quote(str(tid), safe='')), 'Open edition in Tidarr'
        if search:
            query = album['artist'] + ' ' + album['title']
            return search.replace('{query}', quote(query, safe='')), 'Search Tidarr by artist and album'
        return None

    @app.get('/')
    @app.get('/<any(library,watchlist,settings):view>')
    def home(view='upgrades'):
        page = request.args.get('page', 1, type=int)
        if not 1 <= page <= 1000000:
            abort(400)
        offset = (page - 1) * 30
        q = request.args.get('q', '').strip()[:250]
        status = 'recommend' if view == 'upgrades' else request.args.get('status', '')
        rows = []
        if view == 'watchlist':
            rows = g.watch.page(offset=offset, limit=31)
        elif view != 'settings':
            db = g.store._db
            db.create_function('fold', 1, lambda s: (s or '').casefold())
            query = f"""WITH latest AS ({LATEST_SQL}), kept AS ({_retained(db)})
                SELECT s.id,a.metadata,d.outcome,k.snapshot_id FROM latest l JOIN snapshots s ON s.id=l.id
                JOIN albums a ON a.digest=s.library JOIN decisions d ON d.snapshot_id=s.id
                LEFT JOIN kept k ON k.snapshot_id=s.id
                WHERE (?=0 OR k.snapshot_id IS NULL) AND d.version=? AND (?='' OR json_extract(d.outcome,'$.status')=?)
                AND (?='' OR instr(fold(json_extract(a.metadata,'$.artist') || ' ' ||
                    json_extract(a.metadata,'$.title')),?))
                ORDER BY json_extract(a.metadata,'$.artist') COLLATE NOCASE,s.id LIMIT 31 OFFSET ?"""
            for sid, metadata, outcome, kept in db.execute(query, (view == 'upgrades', VERSION, status, status, q, q.casefold(), offset)):
                row = dict(json.loads(outcome), library=json.loads(metadata), kept=bool(kept))
                if row['status'] == 'recommend':
                    row.update(best=best_result(g.store.inspect(sid)),
                               link=handoff(row['library'], row['selected_id']))
                rows.append(row)
        sync = None
        cfg = app.config.get('SYNC_CONFIG')
        if cfg and cfg.enabled and view in ('settings', 'watchlist', 'upgrades'):
            from .v2_sync import status as sync_status
            sync = dict(sync_status(g.store), lidarr_limit=cfg.lidarr_limit,
                        tidarr_limit=cfg.tidarr_limit)
        return render_template('offline.html', view=view, rows=rows[:30], more=len(rows)>30, sync=sync,
                               q=q, status=status, page=page)

    @app.get('/album/<sid>')
    def detail(sid):
        try:
            data = g.store.inspect(sid)
        except KeyError:
            abort(404)
        key = data['library']['id'], data['territory']
        best = best_result(data)
        db = g.store._db
        kept = db.execute(f"SELECT 1 FROM ({_retained(db)}) WHERE snapshot_id=?", (sid,)).fetchone()
        return render_template('offline.html', view='album', data=data, best=best, kept=bool(kept),
                               link=handoff(data['library'], best and best['tidal_id']),
                               watch=g.watch.get(*key), history=g.watch.history(*key))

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
            data = g.store.inspect(sid)
            actions[action](data['library']['id'], data['territory'])
        except KeyError:
            abort(404)
        except ValueError:
            abort(409)
        return redirect(url_for('detail', sid=sid), 303)

    return app


def best_result(data):
    for row in data['results']:
        if row.get('rank') == 1:
            return dict(row, album=data['candidates'][row['position'] - 1])
    return None
