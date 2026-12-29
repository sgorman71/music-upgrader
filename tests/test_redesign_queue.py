"""Read-only queue, addressable detail, selection scope and presentation safeguards."""
import json
import unittest
from unittest.mock import Mock

from test_backlog import BacklogFixture
from music_upgrader.upgrade_queue import queue_view
from music_upgrader.web import create_app
from music_upgrader.workflow import now


class QueueTests(BacklogFixture, unittest.TestCase):
    auth = {'Authorization': 'Bearer fixture-cli'}
    base = '/candidates/backlog-scan'

    def setUp(self):
        super().setUp()
        self.client = create_app(self.service, 'fixture', 'fixture-hash', 'fixture-cli',
                                 self.metadata, automation=self.auto).test_client()

    def queue(self, page=1):
        return queue_view(self.service, self.auto.latest_scan(), 'US', True, page)

    def test_owner_decisions_only_once_and_no_catalog_access(self):
        self.seed(1, 'choice')
        self.seed(2, 'incomplete')
        self.seed(3, 'no_match')
        self.seed(4, 'no_proven')
        self.seed(5, 'no_proven')
        self.resolve([5])
        self.metadata.album_summary = self.metadata.tidal_snapshot = Mock(side_effect=AssertionError)
        self.auto.tick = Mock(side_effect=AssertionError)
        self.assertEqual(self.client.get('/upgrades').location, '/login')
        self.assertEqual(self.client.get('/', headers=self.auth).location, '/upgrades')
        html = self.client.get('/upgrades', headers=self.auth).text
        self.assertEqual(html.count(self.base + '/albums/1'), 1)
        for aid in (2, 3, 4, 5):
            self.assertNotIn(self.base + '/albums/' + str(aid), html)
        queue = self.queue()
        self.assertEqual((queue['total'], queue['waiting'], queue['recommendations'], queue['resolved']),
                         (1, 1, 2, 1))
        self.assertEqual(queue['rows'], [])
        self.metadata.album_summary.assert_not_called()
        self.auto.tick.assert_not_called()

    def test_quiet_queue_and_paging(self):
        deadline = now() + 100000
        with self.service.connect() as db:
            db.execute('INSERT OR REPLACE INTO discovery_schedule VALUES(1,?)', (deadline,))
        self.assertEqual(self.queue()['next_check_at'], deadline)
        self.assertEqual(self.queue()['total'], 0)
        for aid in range(1, 15):
            self.seed(aid, 'choice')
        first, last = self.queue(), self.queue(2)
        self.assertEqual(len(first['rows']), 11)
        self.assertIsNone(last['featured'])
        self.assertEqual(len(last['rows']), 2)
        self.assertEqual({i['album_id'] for i in [first['featured']] + first['rows'] + last['rows']},
                         set(range(1, 15)))
        self.assertIn('?page=2', last['rows'][0]['href'])

    def seed_job(self):
        plan = self.planning.create_plan([10])
        preview = self.planning.preview_edition(plan['id'], 10, 11)
        self.planning.confirm_edition(plan['id'], 10, preview['snapshot_id'], preview['revision'], 'same_edition')
        confirmation = self.planning.plan(plan['id'])['albums'][0]['confirmation']
        manifest = self.service.artifact_root / 'fixture'
        manifest.mkdir()
        (manifest / 'manifest.json').write_text('{"version":1}')
        report = {'artifact_id': 'fixture', 'outcome': 'eligible',
                  'tracks': [{'delivered': {'codec': 'flac', 'bits': 24, 'sample_rate_hz': 96000}}]}
        with self.service.connect() as db:
            db.execute("INSERT INTO download_authorizations VALUES('auth',?,NULL,'{}','complete',1)", (plan['id'],))
            db.execute("""INSERT INTO download_jobs(id,authorization_id,run_id,album_id,confirmation_id,state,evidence_json)
                          VALUES('job','auth',?,10,?,'complete',?)""",
                       (plan['id'], confirmation['id'], json.dumps(report)))

    def test_finished_transfer_is_not_proof_of_verification(self):
        self.seed_job()
        self.seed(2, 'choice')
        row = self.queue()['featured']
        self.assertEqual(row['state'], 'verified')
        self.assertIn('24-bit / 96 kHz', row['target'])
        self.assertEqual(queue_view(self.service, None, 'US', False)['featured']['state'], 'held')
        with self.service.connect() as db:
            db.execute("""UPDATE download_jobs SET evidence_json=json_set(evidence_json,'$.outcome','review_required')""")
        self.assertEqual(self.queue()['featured']['state'], 'held')
        with self.service.connect() as db:
            db.execute("""UPDATE download_jobs SET evidence_json=json_set(evidence_json,
                       '$.tracks[0].relative_path','track.flac','$.tracks[0].outcome','eligible')""")
        self.assertEqual(self.queue()['featured']['state'], 'partial')
        with self.service.connect() as db:
            db.execute("""UPDATE download_jobs SET evidence_json=json_set(evidence_json,'$.alignment.alternate',1)""")
        self.assertEqual(self.queue()['featured']['state'], 'held')

    def test_job_conflicts_supersede_import_and_preserve_other_links(self):
        self.seed_job()
        with self.service.connect() as db:
            db.execute("""INSERT INTO download_jobs(id,authorization_id,run_id,album_id,confirmation_id,state)
                          SELECT 'job2',authorization_id,run_id,album_id,confirmation_id,'held' FROM download_jobs""")
        row = self.queue()['featured']
        self.assertEqual(row['state'], 'verified')
        self.assertIn('#job-job2', row['related'][0]['href'])
        with self.service.connect() as db:
            db.execute("UPDATE download_jobs SET state='needs_reconciliation' WHERE id='job2'")
        self.assertEqual(self.queue()['featured']['state'], 'reconcile')
        with self.service.connect() as db:
            db.execute("""INSERT INTO import_decisions(job_id,decision,decided_at,state)
                          VALUES('job','accepted',1000,'unknown')""")
        self.assertEqual(self.queue()['featured']['state'], 'uncertain')
        self.assertEqual(self.queue()['total'], 1)
        with self.service.connect() as db:
            db.execute("UPDATE download_jobs SET state='downloading' WHERE id='job2'")
            db.execute("UPDATE import_decisions SET state='importing'")
        self.assertEqual(self.queue()['total'], 0)
        self.assertEqual(self.queue()['active'], 1)

    def test_detail_uses_saved_tracks_and_safe_return_link(self):
        self.seed(1, 'choice')
        library = self.metadata.library_snapshot(1)
        tidal = self.metadata.tidal_snapshot(11)
        tidal['tracks'][0]['title'] = '<unmatched>'
        self.update(1, lambda d: d.update(library_evidence=library, catalog_evidence=tidal))
        self.metadata.unavailable = True
        path = self.base + '/albums/1'
        self.assertEqual(self.client.get(path).location, '/login')
        html = self.client.get(path + '?from=find&q=one%26two&page=3', headers=self.auth).text
        self.assertIn('/find?q=one%26two&amp;page=3', html)
        self.assertIn('0 of 1 originals aligned', html)
        self.assertIn('&lt;unmatched&gt;', html)
        self.assertIn('Create plan', html)
        self.assertNotIn('/data/Music', html)
        self.assertEqual(self.client.get(path + '2', headers=self.auth).status_code, 404)

    def test_selection_rechecks_all_membership_and_keeps_actions_separate(self):
        self.seed(1, 'choice')
        self.seed(2, 'choice')
        self.seed(3, 'incomplete')
        path = self.base + '/selection'
        data = {'album_ids': ['1', '2']}
        self.assertEqual(self.client.post(path, data=data).location, '/login')
        response = self.client.post(path + '?query=Artist+1', data=data, headers=self.auth)
        self.assertEqual(response.status_code, 200)
        for label in ('Artist 1', 'Artist 2', 'Create plan', 'without a plan'):
            self.assertIn(label, response.text)
        self.assertNotIn('Artist 3', response.text)
        preview = self.backlog.preview(self.scan_id, album_ids=[2])
        self.backlog.resolve(self.scan_id, preview['token'], [2], 'keep_current')
        for endpoint in (path, self.base + '/plans'):
            for ids, code in ((['1', '2'], 409), (['1', '1'], 400), (['3'], 409), (['4'], 409), ([], 400)):
                with self.subTest(endpoint=endpoint, ids=ids):
                    result = self.client.post(endpoint, data={'album_ids': ids}, headers=self.auth)
                    self.assertEqual(result.status_code, code)
        with self.service.connect() as db:
            for table in ('runs', 'download_jobs', 'import_decisions'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)
        result = self.client.post(self.base + '/plans', data={'album_ids': ['1']}, headers=self.auth)
        self.assertEqual(result.status_code, 302)
        self.assertEqual(self.item(1)['state'], 'planned')

    def test_skipped_lossy_album_selectable_for_review_but_never_a_plan(self):
        self.seed(1, 'lossy_catalog')
        self.update(1, lambda data: data['matching_diagnostics'].update(identity='matched'))
        self.seed(2, 'choice')
        table = self.client.get('/candidates?show=backlog', headers=self.auth).text
        self.assertIn('name="album_ids" value="1"', table)
        self.assertIn('Review only', table)
        detail = self.client.get(self.base + '/albums/1', headers=self.auth).text
        self.assertIn('No lossless upgrade', detail)
        self.assertIn('Review without a plan', detail)
        self.assertNotIn(self.base + '/plans', detail)
        for ids in (['1'], ['1', '2']):
            with self.subTest(ids=ids):
                data = {'album_ids': ids}
                response = self.client.post(self.base + '/selection', data=data, headers=self.auth)
                self.assertEqual(response.status_code, 200)
                self.assertIn('Review selected without a plan', response.text)
                self.assertEqual('Create plan from selected albums' in response.text, len(ids) == 2)
                self.assertIn('data-review-only', response.text)
                plan = self.client.post(self.base + '/plans', data=data, headers=self.auth)
                self.assertEqual(plan.status_code, 409)
                preview = self.client.post(self.base + '/backlog/preview', data=data, headers=self.auth)
                self.assertEqual(preview.status_code, 200)
                self.assertIn('selected albums only', preview.text)
                self.assertIn('Artist 1', preview.text)
                self.assertEqual('Artist 2' in preview.text, len(ids) == 2)
        with self.service.connect() as db:
            for table in ('runs', 'download_jobs', 'backlog_resolutions'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)
