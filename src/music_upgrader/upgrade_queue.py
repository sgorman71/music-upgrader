"""Read-only projections for the owner's inbox. Never poll a provider or worker."""
from collections import Counter
import json
from urllib.parse import quote

from .capture import staged_evidence_status
from .policy import LOSSY
from .planning import PlanningError, lossless_availability
from .plan_display import ACTIVE_DOWNLOADS, BUSY_IMPORTS, review_scope
from .workflow import now

PAGE_SIZE = 12
PRIORITY = ('uncertain', 'reconcile', 'verified', 'partial', 'held', 'failed',
            'edition', 'ready', 'candidate')


def selectable(item, *, for_plan=False):
    # A skipped quality result can be acknowledged but cannot authorize a plan.
    backlog_only = (item['state'] == 'skipped'
                    and item.get('triage_bucket') in ('no_proven_upgrade', 'no_match'))
    return ((item['state'] in ('candidate', 'needs_review') or (backlog_only and not for_plan))
            and item.get('triage_bucket') not in ('waiting', 'resolved', 'other')
            and not item.get('error_active') and not item.get('tidal_request'))


def selected_items(scan, values, *, for_plan=False):
    """Recheck the whole selection, including rows outside the visible filters."""
    if not values or any(not value.isdecimal() or int(value) <= 0 for value in values):
        raise PlanningError('Select albums to review.')
    ids = [int(value) for value in values]
    if len(ids) != len(set(ids)):
        raise PlanningError('Select each album only once.')
    current = {item['album_id']: item for item in scan['items'] if selectable(item, for_plan=for_plan)}
    if not set(ids) <= current.keys():
        raise PlanningError('Selection changed. Return to the results and review your selection.', 409)
    return [current[aid] for aid in ids]


def quality(files):
    labels = set()
    for item in files:
        codec = str(item.get('codec') or 'Unknown').upper()
        bits, rate = item.get('bits'), item.get('sample_rate_hz')
        if codec.lower() not in LOSSY and bits and type(rate) in (int, float) and rate > 0:
            codec += f' · {bits}-bit / {rate / 1000:g} kHz'
        labels.add(codec)
    if not labels:
        return 'Not measured'
    return labels.pop() if len(labels) == 1 else 'Mixed qualities'


def estimate(tidal):
    return {'HIGH': 'Lossy', 'LOW': 'Lossy', 'LOSSLESS': 'Lossless',
            'HI_RES_LOSSLESS': 'Hi-res lossless'}.get(tidal.get('catalog_quality'), 'Unknown quality')


def _row(album, state, label, reason, action, href, tone='neutral',
         existing='', target='', tracks=0, extra=0):
    return dict(album_id=album['album_id'], artist=album.get('artist') or 'Unknown artist',
                title=album.get('title') or f"Album #{album['album_id']}",
                state=state, label=label, reason=reason, action=action, href=href,
                tone=tone, existing=existing, target=target, tracks=tracks, extra=extra)


def _discovery_item(scan_id, item):
    href = f"/candidates/{quote(scan_id, safe='')}/albums/{item['album_id']}"
    if item.get('held') and item.get('error_active') and item['state'] not in ('planned', 'unavailable'):
        return _row(item, 'failed', 'Checks paused', 'Automatic retries stopped after repeated failures.',
                    'Review issue', href, 'warning')
    if not selectable(item, for_plan=True):
        return None
    existing = quality((item.get('library') or {}).get('files', []))
    edition = item.get('catalog_evidence') or item.get('tidal') or {}
    target = estimate(edition) + ' estimate'
    if item.get('triage_bucket') == 'ready':
        return _row(item, 'candidate', 'Potential upgrade', f'{existing} → {target}', 'Compare',
                    href, 'success', existing, target)
    if item.get('triage_bucket') == 'needs_choice':
        candidates = (item.get('matching_diagnostics') or {}).get('candidates', [])
        if any(c.get('missing') for c in candidates if c.get('identity') == 'matched'):
            reason = 'Some originals have no unique track match.'
        elif sum(c.get('identity') == 'matched' for c in candidates) > 1:
            reason = 'Multiple editions match this album.'
        else:
            reason = item.get('reason') or 'Compare the saved catalog evidence.'
        return _row(item, 'edition', 'Review edition', reason, 'Compare', href,
                    'warning', existing, target)
    return None


# Fetch plan summaries and saved evidence in one query. A full acquisition.status()
# call per plan would probe the worker and repeatedly load historical snapshots.
_PLAN_ROWS = """
SELECT a.run_id, a.album_id, a.state, a.candidate_json, a.confirmation_id,
       m.state AS match_state, t.id AS request_id, w.outcome AS watch_state,
       j.id AS job_id, j.state AS job_state, j.reason, j.evidence_json,
       d.state AS decision, d.cleanup_state,
       json_extract(auth.payload_json, '$.retry_of') AS retry_of,
       lib.canonical_json AS library, cat.canonical_json AS tidal
FROM run_albums a
JOIN runs r ON r.id=a.run_id
LEFT JOIN edition_matches m ON m.run_id=a.run_id AND m.album_id=a.album_id
LEFT JOIN tidal_add_requests t ON t.run_id=a.run_id AND t.album_id=a.album_id AND t.resolved_at IS NULL
LEFT JOIN tidal_watch w ON w.request_id=t.id
LEFT JOIN download_jobs j ON j.run_id=a.run_id AND j.album_id=a.album_id
LEFT JOIN download_authorizations auth ON auth.id=j.authorization_id
LEFT JOIN import_decisions d ON d.job_id=j.id
LEFT JOIN edition_confirmations c ON c.id=coalesce(j.confirmation_id,a.confirmation_id)
LEFT JOIN review_snapshots lib ON lib.id=c.library_snapshot_id
LEFT JOIN review_snapshots cat ON cat.id=c.tidal_snapshot_id
WHERE r.mode='metadata_only' AND r.lifecycle='active' AND a.excluded=0
ORDER BY r.created_at DESC, j.rowid DESC
"""


def _plan_choice(row, country):
    if row['request_id'] and row['watch_state'] != 'review':
        return None
    album = dict(json.loads(row['candidate_json']), album_id=row['album_id'])
    href = f"/plans/{row['run_id']}#album-{row['album_id']}"
    if row['confirmation_id']:
        tidal = json.loads(row['tidal'])
        if (row['state'] == 'confirmed' and tidal.get('country') == country
                and lossless_availability(tidal) != 'unavailable'):
            return _row(album, 'ready', 'Edition confirmed', 'Review the plan before downloading.',
                        'Open plan', href, 'success')
    elif row['match_state'] in ('pending', 'no_upgrade') and not row['request_id']:
        return None
    return _row(album, 'edition', 'Choose an edition', 'This plan needs your decision.',
                'View plan', href, 'warning')


def _job_choice(row, service, imports_available):
    album = dict(json.loads(row['candidate_json']), album_id=row['album_id'])
    href = f"/plans/{row['run_id']}#job-{row['job_id']}"
    if row['decision'] == 'unknown':
        return _row(album, 'uncertain', 'Check import status', 'Lidarr has not confirmed the outcome.',
                    'Check status', href, 'warning')
    if row['job_state'] == 'needs_reconciliation':
        return _row(album, 'reconcile', 'Check Tidarr state', 'The transfer outcome is uncertain.',
                    'Review transfer', href, 'warning')
    if row['decision'] == 'failed' or row['cleanup_state'] == 'needs_attention':
        reason = 'Import failed.' if row['decision'] == 'failed' else 'Staging cleanup needs attention.'
        return _row(album, 'failed', 'Review attempt', reason, 'Open plan', href, 'warning')
    if row['decision'] or row['job_state'] not in ('complete', 'held'):
        return None
    report = json.loads(row['evidence_json'] or '{}')
    if report.get('kept_at'):
        return None
    if report.get('artifact_id'):
        path = service.artifact_root / report['artifact_id'] / 'manifest.json'
        try:
            report['staged_evidence'] = staged_evidence_status(json.loads(path.read_text()))
        except (OSError, KeyError, ValueError):
            report['staged_evidence'] = 'unavailable'
    scope = review_scope(dict(state=row['job_state'], report=report, retry_of=row['retry_of'],
                              imports_available=imports_available))
    if not scope:
        reason = row['reason'] or 'Inspect the saved verification and staging results.'
        return _row(album, 'held', 'Review download', reason, 'View results', href, 'warning')
    tracks = report.get('tracks', [])
    existing = quality(json.loads(row['library']).get('files', []))
    target = quality([track.get('delivered') or {} for track in tracks])
    if scope == 'partial':
        return _row(album, 'partial', 'Partial upgrade', 'Only some tracks passed the checks.',
                    'Review tracks', href, 'warning', existing, target)
    extra = sum(bool(track.get('bonus')) for track in tracks)
    reason = f'{len(tracks)} tracks passed verification'
    if extra:
        reason += f' · {extra} bonus tracks'
    return _row(album, 'verified', 'Ready for import review', reason, 'Review import',
                href, 'success', existing, target, len(tracks), extra)


def queue_view(service, scan, country, imports_available, page=1):
    """Prefer uncertain external work and saved decisions over discovery suggestions."""
    with service.connect() as db:
        plans = db.execute(_PLAN_ROWS).fetchall()
        schedule = db.execute('SELECT next_check_at FROM discovery_schedule WHERE id=1').fetchone()
    next_check = schedule[0] if schedule and schedule[0] > now() else None
    busy = {row['album_id'] for row in plans
            if row['decision'] in BUSY_IMPORTS or row['job_state'] in ACTIVE_DOWNLOADS}
    planned = {row['album_id'] for row in plans if row['decision'] not in ('imported', 'rejected')}
    decisions = {}

    def include(item):
        if not item:
            return
        decisions.setdefault(item['album_id'], []).append(item)

    for row in plans:
        if (row['album_id'] in busy and row['decision'] != 'unknown'
                and row['job_state'] != 'needs_reconciliation'):
            continue
        include(_job_choice(row, service, imports_available) if row['job_id'] else _plan_choice(row, country))
    for item in (scan or {}).get('items', []):
        if item['album_id'] not in planned:
            include(_discovery_item(scan['id'], item))
    rows = []
    for choices in decisions.values():
        choices.sort(key=lambda row: PRIORITY.index(row['state']))
        first = choices[0]
        first['related'] = [{'href': other['href'], 'label': other['label']} for other in choices[1:]]
        rows.append(first)
    rows.sort(key=lambda r: (PRIORITY.index(r['state']), r['artist'].casefold(),
                             r['title'].casefold(), r['album_id']))
    counts = Counter((scan or {}).get('triage_counts', {}))
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    start = (page - 1) * PAGE_SIZE
    visible = rows[start:start + PAGE_SIZE]
    if page > 1:
        for item in visible:
            if item['href'].startswith('/candidates/'):
                item['href'] += f'?page={page}'
    featured = visible.pop(0) if visible and page == 1 else None
    return dict(total=len(rows), featured=featured, rows=visible, more=max(0, len(rows) - start - PAGE_SIZE),
                page=page, pages=pages, scan_id=(scan or {}).get('id'), waiting=counts['waiting'],
                resolved=counts['resolved'], recommendations=counts['no_proven_upgrade'] + counts['no_match'],
                active=len(busy - decisions.keys()), next_check_at=next_check)
