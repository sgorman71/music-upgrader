"""Presentation only. Acquisition and import services still authorize every action."""
import json
from collections import defaultdict

from .track_review import importable_tracks


ACTIVE_DOWNLOADS = {'queued', 'submitting', 'downloading', 'verifying', 'needs_reconciliation'}
BUSY_IMPORTS = {'pending', 'importing', 'unknown'}
DECISIONS = {
    'imported': 'Imported', 'pending': 'Import submitted', 'importing': 'Importing…',
    'unknown': 'Check import status', 'failed': 'Import failed', 'rejected': 'Rejected',
}


def review_scope(job):
    """An eligible measurement is not sufficient on its own to offer an import."""
    report = job.get('report') or {}
    if (job.get('state') not in ('complete', 'held') or job.get('decision') or job.get('actions_blocked')
            or not job.get('imports_available', True) or not report.get('artifact_id')
            or report.get('simulation') or report.get('staged_evidence') in ('changed', 'unavailable')):
        return None
    if report.get('outcome') == 'eligible' and not job.get('retry_of'):
        return 'full'
    if not (report.get('alignment') or {}).get('alternate') and (
            report.get('importable_count') if 'importable_count' in report else importable_tracks(report)):
        return 'partial'
    return None


def job_label(job):
    if job.get('decision'):
        return DECISIONS.get(job['decision'].get('state'), 'Decision recorded')
    if job.get('scope') == 'full':
        return 'Ready for import review'
    if job.get('scope') == 'partial':
        return 'Partial upgrade available'
    if job['state'] == 'needs_reconciliation':
        return 'Check Tidarr state'
    if job['state'] == 'complete':
        if (job.get('report') or {}).get('outcome') == 'eligible':
            return 'Passed checks · review unavailable'
        return 'Verification needs review'
    return job['state'].replace('_', ' ').title()


def plan_display(plan, downloads):
    """Group attempts without obscuring actionable older jobs or double-counting albums."""
    jobs = downloads['jobs']
    busy = {job['album_id'] for job in jobs if job['state'] in ACTIVE_DOWNLOADS
            or (job.get('decision') or {}).get('state') in BUSY_IMPORTS}
    attempts = defaultdict(list)
    for job in jobs:
        decision = job.get('decision') or {}
        if decision.get('details_json'):
            details = json.loads(decision['details_json'])
            decision['cleanup'] = details.get('cleanup', {})
            decision['partial'] = details.get('partial', False)
        job['actions_blocked'] = job['album_id'] in busy
        job['scope'] = review_scope(job)
        job['label'] = job_label(job)
        attempts[job['album_id']].append(job)
    latest = [rows[-1] for rows in attempts.values()]
    unstarted = []
    for album in plan['albums']:
        album['attempts'] = attempts.get(album['album_id'], [])[::-1]
        if not album['attempts']:
            unstarted.append(album)
    summary = downloads.get('summary')
    if summary is None:
        # Integrations predating the batch summary still provide album and job states.
        summary = dict(total=len(plan['albums']), matching=0, no_upgrade=0, ready=0, needs_choice=0)
        for album in unstarted:
            match = (album.get('match') or {}).get('state')
            if not album.get('confirmation') and match in ('pending', 'no_upgrade'):
                summary['matching' if match == 'pending' else 'no_upgrade'] += 1
            elif (album['state'] == 'confirmed' and not album.get('confirmation_stale')
                  and album.get('lossless_availability') != 'unavailable'):
                summary['ready'] += 1
            else:
                summary['needs_choice'] += 1
    readiness = downloads['readiness']
    return dict(summary,
                downloaded=sum(job['state'] == 'complete' for job in latest),
                passed=sum(job['state'] == 'complete' and not job.get('retry_of')
                           and (job.get('report') or {}).get('outcome') == 'eligible' for job in latest),
                review=sum(job['scope'] == 'full' for job in jobs),
                partial=sum(job['scope'] == 'partial' for job in jobs),
                reconcile=downloads.get('state') == 'needs_reconciliation' or any(
                    job['state'] in ('needs_reconciliation', 'downloading') for job in jobs),
                single_only=readiness.get('single_album_only') and not (
                    plan.get('test_run') and len(plan['albums']) == 1))
