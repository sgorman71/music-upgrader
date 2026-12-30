"""Loopback-only discovery UI. No v1 service or download endpoints."""
from datetime import datetime
import json
from pathlib import Path
import secrets
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from flask import Flask, abort, g, redirect, render_template, request, send_file, session, url_for, render_template_string

from .offline_discovery import _usable, compare
from .offline_choices import (manual_choice, manual_exception, manual_preview,
                              matching_queue, matching_signature, comparison, defer, recheck_interval)
from .offline_store import _explain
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
    'incomplete': 'The saved Tidarr search is incomplete. No action needed.',
    'edition': 'A Tidarr edition is missing details needed for comparison.',
    'not_found': 'No matching edition was identified in the completed Tidarr search. Watching is optional.',
    'ceiling': 'You already have 24-bit FLAC. Upgrader skips further searches for this album.',
    'unknown': 'File quality information is incomplete.',
    'coverage': 'The saved tracks and files cannot be paired one to one.',
    'pending': 'Library quality is confirmed. The catalog comparison is pending. No action needed.',
    'unavailable': 'This record is no longer in the Lidarr inventory of albums with files. The quality shown is historical.',
    'error': 'The service could not finish checking this album.',
}
FILTERS = dict(recommend='Potential Upgrade', no_upgrade='Matched – No Available Upgrade',
               review='Review Required', pending='Comparison Pending',
               not_found='Missing from Tidarr',
               ceiling='Max Quality Obtained', coverage='Lidarr Track Coverage Incomplete',
               unknown='Lidarr Quality Unknown')
LABELS = dict(FILTERS, edition=FILTERS['pending'], incomplete=FILTERS['pending'], saved='No action needed',
              unavailable='Removed from Lidarr inventory', error='Service error')
REASONS = dict(manual_confirmed='You confirmed this edition. No quality improvement was verified.',
               manual_absent='You found no matching edition. Routine checks will continue.',
               unavailable=STATUS_HELP['unavailable'], pending=STATUS_HELP['pending'], hires_unverified='This saved lossless label lacks Hi-Res tags. Recheck catalog quality.',
               quality_unknown='Catalog or file quality is uncertain.',
               search_incomplete='The full search result list was not saved.',
               candidate_incomplete='Some editions lack complete evidence.',
               ceiling='Already at the 24-bit FLAC ceiling. Discovery paused.',
               not_found=STATUS_HELP['not_found'],
               tracks_review='Check the recording versions before choosing this edition.',
               tracks_incomplete='Some original tracks are missing.',
               artist_credit='Check the artist credit.',
               identity_uncertain='Album identity is uncertain.',
               quality_none='The catalog shows no quality improvement.',
               quality_potential='Estimated from catalog labels. File quality is unverified.')


def library_status(row, album):
    """Explain the saved gate without changing the matching evidence."""
    if row['status'] == 'incomplete':
        if row['search_complete'] is None and not row['candidate_count']:
            row.update(status='pending', reason='pending')
        elif not _usable(album, album.get('tracks') or []):
            row.update(status='coverage', explanation='Lidarr track titles or positions are missing or inconsistent.')
        elif row['reason'] == 'candidate_incomplete':
            row.update(status='edition')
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


def explain_catalog(row, data):
    if row['status'] == 'incomplete':
        total, saved = data.get('search_total'), row['candidate_count']
        if total is not None and saved < total:
            row['explanation'] = f'Only {saved} of {total} reported Tidarr results were saved. No action needed.'
        else:
            row['explanation'] = STATUS_HELP['incomplete']
    elif row['status'] == 'edition':
        gaps = []
        for item in data['results']:
            if item['reason'] == 'missing_metadata':
                gaps.append('album ID, artist or title')
            elif item.get('compatibility') == 'unknown':
                gaps.append('complete track list with titles and positions')
        row['explanation'] = ('Missing or invalid Tidarr edition details — ' + ', '.join(dict.fromkeys(gaps))
                              + '.' if gaps else STATUS_HELP['edition'])
    elif row['status'] == 'not_found' and not data.get('manual'):
        row['explanation'] = (STATUS_HELP['not_found'] if row['candidate_count'] else
                              'Tidarr returned no albums for this search. Watching is optional.')


def follow_up(rows, cfg, detail=False):
    """Report the same per-album holds and deadlines the scheduler uses."""
    from .v2_sync import _work, _timing, status, WAIT_FOR_CHANGE
    targets = {r['snapshot_id']: r for r in rows if detail or r['status'] in
               ('coverage', 'unknown', 'pending', 'incomplete', 'edition', 'not_found')}
    if not targets:
        return
    for r in targets.values():
        r['next_step'] = 'No automatic check is scheduled for this record.'
    if not cfg or not cfg.enabled:
        return
    info = status(g.store, cfg, now=g.now)
    for item in _work(g.store._db, cfg.territory.upper()):
        row = targets.get(item['id'])
        if not row:
            continue
        due, _ = _timing(item, g.watch.enabled, g.watch.discovery_due)
        if item['held']:
            message = 'Automatic checks are on hold for this album.'
        elif info['paused']:
            message = 'Discovery is paused. Check Settings to resume.'
        elif due == WAIT_FOR_CHANGE:
            message = 'Waiting for a Lidarr library change.'
        elif info['tidarr_used'] >= cfg.tidarr_limit and not cfg.rolling_24h:
            message = 'Tidarr request limit reached. Check discovery settings.'
        else:
            if row['status'] not in ('coverage', 'unknown'):
                due = max(due, info['budget_due'] or 0, info['until_ms'], info['batch_until'])
            if due > g.now:
                row['eligible_at'] = due
            message = 'Automatic recheck scheduled. No action needed.' if due > g.now else 'Queued for automatic checking. No action needed.'
        row['next_step'] = message


def tidal_request_url(album, territory):
    fields = {
        'prefill_What sort of content is missing?': 'Album',
        'prefill_Who is the artist?': album.get('artist'),
        'prefill_What is the album or track name?': album.get('title'),
        'prefill_Where do you live (country)?': 'United States of America' if territory == 'US' else territory,
    }
    year = str(album.get('release_date') or '').split('-')[0]
    if len(year) == 4 and year.isdecimal() and year != '0000':
        fields['prefill_...or the release year?'] = year
    return 'https://airtable.com/appB0CX2YVdBq18jB/shrCdaNj2xRMOVROe?' + urlencode(
        {key: value for key, value in fields.items() if value})


def quality(album):
    labels = set()
    for item in album.get('files') or []:
        bits = item.get('bits')
        label = (f'{bits}-bit ' if bits else '') + (item.get('codec') or 'Unknown').upper()
        hz = item.get('sample_rate_hz')
        rate = f'{hz / 1000:g} kHz' if type(hz) is int and hz > 0 else 'sample rate unknown'
        labels.add(f'{label} · {rate}')
    return ' / '.join(sorted(labels)) or 'Check Lidarr'


def validate_link(template, token):
    if template is None:
        return
    parts = urlsplit(template)
    if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
            or token in parts.netloc or token not in template or '\\' in template):
        raise ValueError('Invalid Tidarr URL template')


def watch_result(watch, decision):
    if watch.get('active') and watch['decision'] == 'not_found':
        return 'Waiting for a matching edition in Tidarr'
    label = LABELS[decision['status']]
    previous = watch['label'].partition(' · Previously: ')[2]
    return label + (' · Previously: ' + previous if previous else '')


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
    app.jinja_env.globals.update(tidal_request_url=tidal_request_url, labels=LABELS, status_help=STATUS_HELP, reasons=REASONS, csrf=token, quality=quality,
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
            query = ' '.join(filter(None, (album.get('artist'), album.get('title'))))
            if not query:
                return None
            return search.replace('{query}', quote(query, safe='')), 'Search Tidarr by artist and album'
        return None

    def preview_label(stage):
        return LABELS['pending' if stage == 'queued' else 'review']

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
            if (data['library']['id'], data['territory']) in g.previews:
                continue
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
        counts['confirm'] = counts['review']
        counts['manual'] = 0
        counts['missing'] = len(matching_queue(g.store)[0])
        for sid, stage in g.store._db.execute(f"""SELECT s.id,p.state FROM ({LATEST_SQL}) s
                LEFT JOIN manual_followups f ON s.id=f.review_id
                LEFT JOIN manual_previews p ON p.album_id=s.album_id AND p.territory=s.territory
                JOIN decisions d ON d.snapshot_id=s.id AND d.version=?
                WHERE (p.state IN ('ready','failed') OR (p.state IS NULL AND f.review_id IS NOT NULL
                       AND json_extract(d.outcome,'$.status')='incomplete'))
                AND json_extract(d.outcome,'$.status')!='unavailable' ORDER BY s.cursor""", (VERSION,)):
            if view == 'manual' and offset <= counts['manual'] < offset + PAGE_SIZE:
                data = g.store.inspect(sid)
                rows.append(dict(data['decision'], library=data['library'], manual_review=True, stage=stage))
            counts['manual'] += 1
        counts['review'] = counts['confirm'] + counts['manual'] + counts['missing']
        return rows, counts

    # Cache only filter membership for immutable snapshots, never album payloads.
    # Owner decisions and expiring holds are always evaluated live.
    memberships = {}

    def library_filters(sid, row, metadata):
        if row['status'] in ('unknown', 'incomplete'):
            library_status(row, json.loads(metadata))
        if row['reason'] == 'manual_preview':
            return (row['status'],)
        if row['status'] in ('recommend', 'review', 'no_upgrade'):
            state = choices(g.store, g.store.inspect(sid), now=g.now)
            row['kept'] = state['kept']
            offers = {key: state[kind] for key, kind in [('recommend', 'upgrade'), ('review', 'review')]
                      if state[kind]}
            if offers:
                row['offers'] = offers
                return tuple(offers)
            if row['status'] != 'no_upgrade':
                row['status'] = 'saved'
        return ('pending' if row['status'] in ('incomplete', 'edition') else row['status'],)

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
        available = set()
        g.previews = {(aid, country): stage for aid, country, stage in g.store._db.execute(
            'SELECT album_id,territory,state FROM manual_previews')}
        if view == 'watchlist':
            loader = g.watch.missing_page if status == 'missing' else g.watch.page
            total = g.watch.list_count(missing=status == 'missing')
            rows = loader(offset=offset, limit=PAGE_SIZE)
            for row in rows:
                row['library'] = g.store.inspect(row['snapshot_id'])['library']
                stage = g.previews.get((row['album_id'], row['territory']))
                if stage in ('queued', 'ready'):
                    row.update(label=preview_label(stage), next_check_at=None)
                    continue
                if row.get('status') == 'error':
                    continue
                if row['decision'] == 'not_found':
                    row['label'] = watch_result(row, {'status': 'not_found'})
                elif row['decision'] in ('incomplete', 'unknown', 'unavailable'):
                    data = g.store.inspect(row['snapshot_id'])
                    library_status(data['decision'], data['library'])
                    row['label'] = watch_result(row, data['decision'])
                elif row['decision'] in ('recommend', 'review', 'no_upgrade'):
                    row['label'] = watch_label(row, choices(g.store, g.store.inspect(row['snapshot_id'])))
        elif view in ('upgrades', 'review'):
            panel = 'manual' if view == 'review' and status == 'manual' else view
            rows, counts = action_rows(panel, offset)
            total = counts['confirm' if panel == 'review' else panel]
        elif view == 'library':
            if status in ('incomplete', 'edition'):  # Previously bookmarked search results.
                status = 'pending'
            db = g.store._db
            mutable = set(db.execute('SELECT DISTINCT album_id,territory FROM owner_choices'))
            mutable.update(db.execute('SELECT album_id,territory FROM snapshots s JOIN review_deferrals h ON h.snapshot_id=s.id'))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_suppressions'").fetchone():
                mutable.update(db.execute('SELECT album_id,territory FROM catalog_suppressions'))
            db.create_function('fold', 1, lambda s: (s or '').casefold())
            query = f"""SELECT s.id,a.metadata,d.outcome FROM ({LATEST_SQL}) s
                JOIN albums a ON a.digest=s.library JOIN decisions d ON d.snapshot_id=s.id
                WHERE d.version=? AND json_extract(d.outcome,'$.status')!='unavailable'
                AND (?='' OR instr(fold(json_extract(a.metadata,'$.artist') || ' ' ||
                    json_extract(a.metadata,'$.title')),?))
                ORDER BY json_extract(a.metadata,'$.artist') COLLATE NOCASE,s.id"""
            for sid, metadata, outcome in db.execute(query, (VERSION, q, q.casefold())):
                row = json.loads(outcome)
                key = row['album_id'], row['territory']
                stage = g.previews.get(key)
                if stage in ('queued', 'ready'):
                    row.update(status='pending' if stage == 'queued' else 'review', reason='manual_preview',
                               explanation='Manual comparison queued.' if stage == 'queued' else
                               'Open the album to confirm or cancel your manual match.')
                cacheable = not stage and key not in mutable
                keys = memberships.get(sid) if cacheable else None
                cached = keys is not None
                if not cached:
                    keys = library_filters(sid, row, metadata)
                    if cacheable:
                        if len(memberships) >= 8192:
                            memberships.clear()
                        memberships[sid] = keys
                available.update(keys)
                if status and status not in keys:
                    continue
                if offset <= total < offset + PAGE_SIZE:
                    if cached:
                        library_filters(sid, row, metadata)
                    album = json.loads(metadata)
                    offers = row.pop('offers', None)
                    if offers:
                        key = status or keys[0]
                        best = offers[key]
                        row.update(best=best, status=key, link=handoff(album, best['tidal_id']))
                    if row['status'] in ('incomplete', 'edition', 'not_found'):
                        explain_catalog(row, g.store.inspect(sid))
                    rows.append(dict(row, library=album))
                total += 1
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > pages:
            return redirect(url_for('home', view=view, page=pages, q=q, status=status), 303)
        sync = coverage = None
        cfg = app.config.get('SYNC_CONFIG')
        if view == 'library':
            follow_up([r for r in rows if r.get('reason') != 'manual_preview'], cfg)
        else:
            from .v2_sync import progress, status as sync_status
            coverage = progress(g.store, cfg)
            if cfg and cfg.enabled:
                sync = dict(sync_status(g.store, cfg),
                            tidarr_limit=cfg.tidarr_limit)
        return render_template('offline.html', view=view, rows=rows, pages=pages, sync=sync,
                               filters={k: v for k, v in FILTERS.items() if k in available},
                               coverage=coverage, watching=g.watch.list_count(), counts=counts, q=q, status=status, page=page)

    @app.route('/review/missing', methods=['GET', 'POST'])
    def matching():
        cfg = app.config.get('SYNC_CONFIG')
        agent = request.args.get('agent') == '1'
        cutoff = request.values.get('cutoff', type=int)
        if cutoff is not None and not 0 <= cutoff < 2**63:
            abort(400)
        with g.store.atomic():
            queue, cutoff = matching_queue(g.store, cutoff)
            sid = queue[0] if queue else None
            if request.method == 'POST':
                if not sid or request.form.get('sid') != sid:
                    return redirect(url_for('matching', agent=int(agent), cutoff=cutoff, result='changed'), 303)
                action = request.form.get('action')
                if action not in ('skip', 'lookup', 'absent'):
                    abort(400)
                if action == 'lookup':
                    try:
                        manual_choice(g.store, sid, action, '', request.form.get('album', ''),
                                      g.now, recheck_interval(),
                                      getattr(cfg, 'tidarr_url', None))
                    except ValueError:
                        return redirect(url_for('matching', agent=int(agent), cutoff=cutoff, result='invalid'), 303)
                else:
                    data = g.store.inspect(sid)
                    signature = matching_signature(g.store, sid) if action == 'absent' else None
                    g.store._db.execute("""INSERT OR REPLACE INTO matching_pass(album_id,territory,dismissed)
                                           VALUES(?,?,?)""", (data['library']['id'], data['territory'], signature))
                    if action == 'skip':
                        defer(g.store._db, (data['library']['id'], data['territory']), sid, g.now)
                    if action == 'absent':
                        manual_choice(g.store, sid, action, '', '', g.now,
                                      recheck_interval())
                return redirect(url_for('matching', agent=int(agent), cutoff=cutoff, result=action), 303)
            item = g.store.inspect(sid) if sid else None
        return render_template('offline.html', view='matching', agent=agent, item=item, remaining=len(queue),
                               cutoff=cutoff, sid=sid, search_link=handoff(item['library'], None) if item else None,
                               lidarr_link=url_for('lidarr_album', sid=sid) if sid and cfg and cfg.enabled
                               and 'lidarr_album' in app.view_functions else None)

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
        if watch and watch['status'] != 'error':
            watch['label'] = watch_label(watch, state)
        review = state['review']
        best = state['upgrade'] or review or best_result(data)
        cfg = app.config.get('SYNC_CONFIG')
        from .v2_sync import progress
        library_status(data['decision'], data['library'])
        explain_catalog(data['decision'], data)
        follow_up([data['decision']], cfg, detail=True)
        if watch and watch['status'] != 'error' and data['decision']['status'] in ('pending','incomplete','edition','coverage','unknown','unavailable','not_found'):
            watch['label'] = watch_result(watch, data['decision'])
        followup = g.store._db.execute('SELECT 1 FROM manual_followups WHERE review_id=?', (sid,)).fetchone()
        preview = manual_preview(g.store._db, key)
        if preview and watch and preview['state'] in ('queued', 'ready'):
            watch.update(label=preview_label(preview['state']), next_check_at=None)
        if preview and preview['album']:
            album = preview['album']
            result = compare(data['library'], album)
            preview['exception'] = manual_exception(album, result)
            preview['best'] = dict(_explain(data['library'], [album], {'results': [result]})[0], album=album)
        verifications = []
        if cfg and cfg.enabled:
            records = g.store._db.execute("""
                SELECT v.snapshot_id,v.verified_at,b.metadata,a.metadata,o.titles
                FROM upgrade_verifications v LEFT JOIN verification_omissions o ON o.snapshot_id=v.snapshot_id
                JOIN snapshots s ON s.id=v.snapshot_id JOIN albums a ON a.digest=s.library
                JOIN snapshots prior ON prior.id=v.previous_id JOIN albums b ON b.digest=prior.library
                WHERE s.album_id=? AND s.territory=? ORDER BY v.verified_at DESC""", key)
            verifications = [dict(sid=result, at=at, previous=quality(json.loads(before)),
                                  current=quality(json.loads(after)), omitted=json.loads(titles or '[]'))
                             for result, at, before, after, titles in records]
        saved = comparison(data) if not state['rejected'] else None
        return render_template('offline.html', view='album', verifications=verifications,
                               saved=saved, preview=preview, manual_review=bool(followup),
                               data=data, best=best, kept=state['kept'],
                               state=state, coverage=progress(g.store, cfg),
                               lidarr_link=url_for('lidarr_album', sid=sid) if cfg and cfg.enabled
                               and 'lidarr_album' in app.view_functions and data['library'].get('available') is not False else None,
                               search_link=handoff(data['library'], None),
                               link=handoff(data['library'], best and best['tidal_id']),
                               watch=watch, history=g.watch.history(*key))

    @app.post('/manual/<sid>')
    def manual(sid):
        action = request.form.get('action')
        try:
            current = manual_choice(g.store, sid, action, request.form.get('token', ''),
                                    request.form.get('album', ''), g.now,
                                    recheck_interval(),
                                    getattr(app.config.get('SYNC_CONFIG'), 'tidarr_url', None))
        except KeyError:
            return redirect(url_for('detail', sid=sid, changed=1), 303)
        except ValueError:
            return redirect(url_for('detail', sid=sid, invalid=1), 303)
        if action in ('confirmed', 'use', 'absent', 'automatic'):
            g.watch.refresh()
        return redirect(url_for('detail', sid=current, manual=action), 303)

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
