"""Plan-scoped Tidal add requests. Only the coordinator's metadata worker runs checks."""
import json
import logging

from .adapters import AdapterError, MetadataBackgroundYield, MetadataRateLimited
from .edition_matching import match_editions
from .planning import PlanningError, content_hash
from .settings import SettingsStore
from .workflow import now
from .scheduling import WatchBudget, watch_steps

HOUR = 3600000
LABELS = {'waiting': 'Waiting for Tidal', 'available': 'Newly available', 'review': 'Needs edition review'}
ACTIVE = """
FROM tidal_add_requests t
JOIN runs r ON r.id=t.run_id
JOIN run_albums a ON a.run_id=t.run_id AND a.album_id=t.album_id
LEFT JOIN tidal_watch w ON w.request_id=t.id
WHERE r.lifecycle='active' AND a.excluded=0
AND NOT EXISTS (SELECT 1 FROM download_jobs j WHERE j.run_id=t.run_id
                AND j.album_id=t.album_id AND j.attempt_id IS NOT NULL)
"""


def current(db, request_id, run_id, aid):
    return db.execute("SELECT 1 " + ACTIVE + """
        AND t.id=? AND t.run_id=? AND t.album_id=? AND t.resolved_at IS NULL
        AND a.confirmation_id IS NULL AND a.state='awaiting_confirmation'
        AND w.queued_at IS NOT NULL""", (request_id, run_id, aid)).fetchone()


def entries(service):
    settings = SettingsStore(service).watch()
    with service.connect() as db:
        rows = db.execute("""SELECT t.id,t.run_id,t.album_id,t.requested_at,t.resolved_at,t.source_json,
            a.candidate_json,a.confirmation_id,a.state,w.queued_at,w.checked_at,w.outcome,w.reason
            """ + ACTIVE + """AND (t.resolved_at IS NULL OR
            (w.outcome='available' AND w.acknowledged_at IS NULL
             AND w.confirmation_id=a.confirmation_id AND a.state='confirmed'))
            ORDER BY t.requested_at,t.id""").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        album = json.loads(item.pop('candidate_json'))
        outcome = item['outcome']
        bucket = outcome if outcome in LABELS else 'waiting'
        due = None
        if not item['resolved_at'] and settings['enabled']:
            delay = settings['hours'] * HOUR
            if outcome == 'error':
                delay = min(delay, HOUR)
            due = (item['checked_at'] or item['requested_at']) + delay
        item.update(artist=album['artist'], title=album['title'], bucket=bucket,
                    due=item['queued_at'] or due)
        result.append(item)
    return result


def queue(service, request_id=None):
    with service.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""INSERT INTO tidal_watch(request_id,queued_at)
                   SELECT t.id,? """ + ACTIVE + """
                   AND t.resolved_at IS NULL AND (? IS NULL OR t.id=?)
                   ON CONFLICT(request_id) DO UPDATE SET queued_at=excluded.queued_at
                   WHERE tidal_watch.queued_at IS NULL""", (now(), request_id, request_id))


class Watchlist:
    def __init__(self, automation):
        self.auto = automation
        self.service = automation.service
        self.planning = automation.planning
        self.reset()

    def reset(self):
        self.key = None
        self.steps = {}
        self.preview = None

    def tick(self):
        instant = now()
        due = [r for r in entries(self.service) if r['due'] and r['due'] <= instant]
        if not due:
            self.reset()
            return False
        row = min(due, key=lambda r: (not r['queued_at'], r['due']))
        if not row['queued_at']:
            queue(self.service, row['id'])
        with self.service.connect() as db:
            if db.execute('SELECT next_request_at FROM catalog_control WHERE id=1').fetchone()[0] > instant:
                return True
        try:
            source = self.planning._source()
            key = (row['id'], id(source))
            if self.key != key:
                self.reset()
                self.key = key
                self.started = instant
            if instant - self.started > HOUR:
                raise TimeoutError
            with self.auto.policy.batch_context(None, row['album_id']):
                outcome, reason = self.check(row, source)
        except MetadataBackgroundYield:
            return True
        except MetadataRateLimited:
            self.reset()
            return True
        except PlanningError as error:
            outcome, reason = ('review', 'Plan or edition evidence changed. Review the plan.') if error.status_code == 409 else ('error', 'Metadata unavailable. Retry scheduled.')
        except WatchBudget:
            outcome, reason = 'review', 'Catalog request budget reached. Review the request limit or check manually.'
        except (AdapterError, OSError):
            outcome, reason = 'error', 'Metadata lookup failed. Retry scheduled.'
        except Exception:
            logging.error('Watchlist check failed for album %s', row['album_id'])
            outcome, reason = 'error', 'Check interrupted. Retry scheduled.'
        self.reset()
        if outcome != 'available':
            with self.service.connect() as db:
                db.execute("""UPDATE tidal_watch SET checked_at=?,queued_at=NULL,outcome=?,reason=?
                              WHERE request_id=? AND EXISTS (SELECT 1 FROM tidal_add_requests
                              WHERE id=? AND resolved_at IS NULL)""",
                           (now(), outcome, reason, row['id'], row['id']))
        return True

    def check(self, row, source):
        aid, run = row['album_id'], row['run_id']
        if self.preview is None:
            library = source.library_snapshot(aid, refresh=True)
            requested = json.loads(row['source_json']).get('musicbrainz_release_id')
            if requested and requested != (library.get('tracked_release') or {}).get('foreignReleaseId'):
                return 'review', 'The tracked Lidarr release changed or is unavailable.'
            if (library['artist'], library['title']) != (row['artist'], row['title']):
                return 'review', 'Library identity changed. Review the plan.'
            with watch_steps(self.steps, 'search'):
                result = match_editions(self.auto, source, library, fresh=True)
            diagnostics = result['matching_diagnostics']
            if not diagnostics['search_complete']:
                return 'review', 'Search incomplete. Review the catalog results.'
            if diagnostics.get('identity') == 'not_found':
                return 'waiting', 'No matching track list found.'
            if result['state'] != 'matched':
                return 'review', result['reason']
            tidal = result['tidal']
            comparison = self.planning.compare(library, tidal)
            if comparison['requires_review'] or comparison['warnings']:
                return 'review', 'Edition, availability or track details need review.'
            if row['confirmation_id'] or row['state'] != 'awaiting_confirmation':
                return 'review', 'Existing edition decision requires manual review.'
            with watch_steps(self.steps, 'search'):
                preview = self.planning.preview_edition(run, aid, tidal['id'], True, 'automatic_plan', watch_id=row['id'])
            if any(content_hash(preview[k]) != content_hash(result[k]) for k in ('library','tidal')):
                return 'review', 'Metadata changed during matching.'
            self.preview = preview
        with watch_steps(self.steps, 'confirm'):
            self.planning.confirm_edition(run, aid, self.preview['snapshot_id'], self.preview['revision'],
                                          'different_release' if self.preview['comparison']['alignment']['different_release'] else 'same_edition', reason='Tidal watchlist match', watch_id=row['id'])
        return 'available', ''
