"""Conservative plan summaries and explicit import previews on disposable fixtures."""
import re
import unittest

from werkzeug.security import generate_password_hash

from music_upgrader.acquisition import AcquisitionService
from music_upgrader.plan_display import plan_display, review_scope
from music_upgrader.web import create_app


class PlanDisplayTests(unittest.TestCase):
    def test_completed_transfers_are_distinct_from_verified_albums(self):
        jobs = [dict(album_id=i, state='complete', report={'artifact_id': str(i), 'outcome': outcome})
                for i, outcome in enumerate(('eligible', 'review_required', 'eligible'))]
        jobs[2]['decision'] = {'state': 'unknown'}
        plan = {'albums': [{'album_id': i} for i in range(3)]}
        downloads = {'jobs': jobs, 'readiness': {}, 'summary': {'verified': 3}}
        counts = plan_display(plan, downloads)
        self.assertEqual((counts['downloaded'], counts['passed'], counts['review']), (3, 2, 1))
        self.assertEqual(downloads['summary'], {'verified': 3})
        self.assertEqual(jobs[2]['label'], 'Check import status')
        self.assertIsNone(jobs[2]['scope'])

    def test_protected_and_partial_scopes(self):
        job = dict(state='held', report=dict(artifact_id='id', importable_count=1))
        self.assertEqual(review_scope(job), 'partial')
        for field in ({'simulation': True}, {'alignment': {'alternate': True}},
                      {'staged_evidence': 'unavailable'}, {'staged_evidence': 'changed'}):
            self.assertIsNone(review_scope(dict(job, report={**job['report'], **field})))
        for field in ({'actions_blocked': True}, {'imports_available': False}, {'decision': {'state': 'pending'}}):
            self.assertIsNone(review_scope(dict(job, **field)))
        job['report']['outcome'] = 'eligible'
        self.assertEqual(review_scope(dict(job, retry_of='parent')), 'partial')

    def test_active_retry_blocks_older_attempt_and_preserves_it(self):
        old = dict(album_id=1, state='complete', report=dict(artifact_id='id', outcome='eligible'))
        retry = dict(album_id=1, state='needs_reconciliation')
        plan = {'albums': [{'album_id': 1}]}
        counts = plan_display(plan, {'jobs': [old, retry], 'readiness': {}})
        self.assertEqual(plan['albums'][0]['attempts'], [retry, old])
        self.assertTrue(counts['reconcile'])
        self.assertIsNone(old['scope'])
        self.assertEqual(counts['review'], 0)


class ReviewPageTests(unittest.TestCase):
    def browser(self, fixture):
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        imports = fixture.imports
        service, planning = imports.service, imports.planning
        acquisition = AcquisitionService(service, planning)
        app = create_app(service, 'fixture', generate_password_hash('fixture'), 'token',
                         planning.metadata, acquisition, imports)
        return app.test_client()

    auth = {'Authorization': 'Bearer token'}

    def test_named_rejection_review_has_no_side_effects(self):
        from test_imports import WorkflowTests
        fixture = WorkflowTests()
        client = self.browser(fixture)
        path = '/plans/' + fixture.plan['id'] + '/downloads/' + fixture.job + '/reject-confirmation'
        self.assertEqual(client.get(path).status_code, 302)
        self.assertEqual(client.get(path.replace(fixture.plan['id'], 'wrong'), headers=self.auth).status_code, 404)
        response = client.get(path, headers=self.auth)
        self.assertEqual(response.status_code, 200)
        for text in ('Album 1', 'one.flac', 'type="checkbox" required', 'Cancel', 'name="csrf"'):
            self.assertIn(text, response.text)
        self.assertNotIn('one.flac.16-bit-preserved', response.text)
        self.assertIsNone(fixture.imports.status(fixture.job))
        self.assertTrue(fixture.audio.exists())

    def test_rejection_requires_csrf_and_current_confirmation(self):
        from test_imports import WorkflowTests
        fixture = WorkflowTests()
        client = self.browser(fixture)
        base = '/plans/' + fixture.plan['id']
        path = base + '/downloads/' + fixture.job + '/reject-confirmation'
        client.get('/login')
        client.post('/login', data={'password': 'fixture', 'csrf': client.get_cookie('mu_login').value})
        csrf = client.get('/api/v1/session').json['csrf']
        form = client.get(path).text
        value = re.search(r'name="confirm_rejection" value="([^"]+)"', form)[1]
        self.assertEqual(client.post(path, data={'confirm_rejection': value}).status_code, 403)
        for data in ({}, {'confirm_rejection': 'outdated'}, {'confirm_rejection': [value, value]}):
            self.assertEqual(client.post(path, data={'csrf': csrf, **data}).status_code, 409)
            self.assertTrue(fixture.audio.exists())
            self.assertIsNone(fixture.imports.status(fixture.job))
        response = client.post(path, data={'csrf': csrf, 'confirm_rejection': value, 'reason': 'Different master'})
        self.assertEqual(response.location, base + '#job-' + fixture.job)
        self.assertFalse(fixture.audio.exists())
        self.assertTrue(fixture.preserved.exists())
        self.assertEqual(fixture.imports.status(fixture.job)['reason'], 'Different master')
        page = client.get(base).text
        self.assertIn('Verification: <strong>eligible</strong>', page)
        self.assertIn('1 of 1 expected tracks verified', page)
        self.assertIn('Rejected', page)
        self.assertEqual(client.post(path, data={'csrf': csrf, 'confirm_rejection': value}).status_code, 409)

    def test_partial_preview_names_scope_and_preserves_unselected_tracks(self):
        from test_partial_upgrades import PartialUpgradeTests
        fixture = PartialUpgradeTests()
        client = self.browser(fixture)
        path = '/plans/' + fixture.plan['id'] + '/downloads/' + fixture.job + '/review-partial'
        page = client.get(path, headers=self.auth)
        self.assertEqual(page.status_code, 200)
        for label in ('Replace 1 library track', '2 library tracks remain unchanged', 'Decide later',
                      '/accept-reviewed-partial', 'name="review_token"', 'one.flac'):
            self.assertIn(label, page.text)
        plan = client.get('/plans/' + fixture.plan['id'], headers=self.auth).text
        self.assertIn('1 of 3 expected tracks verified', plan)
        self.assertIn('Verification: <strong>review required</strong>', plan)
        self.assertNotIn('bad.flac', page.text)
        self.assertEqual(fixture.client.calls, 0)

    def test_alternate_import_requires_entire_mapping(self):
        from test_track_matching import AlternateImportTests
        fixture = AlternateImportTests()
        client = self.browser(fixture)
        path = '/plans/' + fixture.job['run_id']
        plan = client.get(path, headers=self.auth)
        self.assertIn('Review track mapping', plan.text)
        self.assertIn('Mixed qualities', plan.text)
        self.assertNotIn('/accept"', plan.text)
        self.assertNotIn('/accept-partial"', plan.text)
        review = client.get(path + '/downloads/' + fixture.id + '/review', headers=self.auth)
        self.assertEqual(review.status_code, 200)
        self.assertIn('Replace 2 library tracks and add 1 bonus track', review.text)
        self.assertIn('Switch to Lidarr release 77', review.text)
        self.assertEqual(review.text.count('name="track_id"'), 3)
        self.assertEqual(fixture.submissions, [])
