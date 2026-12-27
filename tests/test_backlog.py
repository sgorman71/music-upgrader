"""Saved backlog resolutions are reversible decisions, never lookup exclusions."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from m4_fixtures import MetadataFixture
from music_upgrader.backlog import BacklogService
from music_upgrader.discovery import AutomationService
from music_upgrader.planning import PlanningError, PlanningService
from music_upgrader.workflow import Service


class BacklogFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.service = Service(Path(temporary.name) / 'state.sqlite')
        self.metadata = MetadataFixture()
        self.planning = PlanningService(self.service, self.metadata)
        self.auto = AutomationService(self.planning)
        self.backlog = BacklogService(self.service, 'US')
        self.scan_id = 'backlog-scan'
        with self.service.connect() as db:
            db.execute("INSERT INTO discovery_scans(id,state,created_at,expanded) VALUES(?,'complete',1000,1)", (self.scan_id,))

    def seed(self, aid, kind='no_proven'):
        library = {'id': aid, 'artist': f'Artist {aid}', 'title': f'Album {aid}',
                   'files': [{'id': aid*100, 'codec': 'FLAC', 'bits': 16,
                              'sample_rate_hz': 44100, 'channels': 2}]}
        edition = {'id': 1000+aid, 'artist': library['artist'], 'title': library['title'],
                   'catalog_quality': 'LOSSLESS', 'upgrade_potential': 'unknown'}
        details = {'artist': library['artist'], 'title': library['title'], 'library': library,
                   'check_status': 'checked', 'last_checked_at': 1000, 'last_success_at': 1000,
                   'upgrade_potential': 'unknown', 'state': 'needs_review',
                   'reason': 'Upgrade potential unknown; catalog quality does not establish an improvement over the library.',
                   'matching_diagnostics': {'search_complete': True, 'search_total': 1, 'search_pages': 1,
                                            'upgrade_potential': 'unknown', 'quality_evidence': [edition], 'candidates': []}}
        state = 'needs_review'
        if kind == 'no_match':
            details['reason'] = 'No edition passed matching: No matching artist and album labels found.'
            details['matching_diagnostics'].update(quality_evidence=[], search_total=0)
        elif kind == 'incomplete':
            details['reason'] = 'Search incomplete; review remaining Tidal results.'
            details['matching_diagnostics']['search_complete'] = False
        elif kind == 'failed':
            details.update(reason='Metadata unavailable; retry discovery or choose an edition manually.', check_status='failed')
        elif kind == 'choice':
            details.update(reason='No edition passed matching: Library and Tidal release/version labels differ.', upgrade_potential='potential')
            details['matching_diagnostics'].update(upgrade_potential='potential', candidates=[dict(edition, reasons=['Library and Tidal release/version labels differ.'])])
            details['matching_diagnostics']['quality_evidence'][0].update(catalog_quality='HI_RES_LOSSLESS', upgrade_potential='potential')
        elif kind == 'lossy_catalog':
            details.update(reason='No potential upgrade among plausible Tidal editions.', upgrade_potential='none')
            details['matching_diagnostics'].update(upgrade_potential='none')
            details['matching_diagnostics']['quality_evidence'][0].update(catalog_quality='HIGH', upgrade_potential='none')
            state = 'skipped'
        with self.service.connect() as db:
            db.execute('INSERT INTO discovery_items(scan_id,album_id,state,result_json) VALUES(?,?,?,?)',
                       (self.scan_id, aid, state, json.dumps(details)))
        return details

    def update(self, aid, change):
        with self.service.connect() as db:
            row = db.execute('SELECT result_json FROM discovery_items WHERE scan_id=? AND album_id=?', (self.scan_id, aid)).fetchone()
            details = json.loads(row[0])
            change(details)
            db.execute('UPDATE discovery_items SET result_json=? WHERE scan_id=? AND album_id=?',
                       (json.dumps(details), self.scan_id, aid))

    def item(self, aid, service=None):
        scan = (service or self.backlog).project(self.auto.scan(self.scan_id))
        return next(item for item in scan['items'] if item['album_id'] == aid)

    def resolve(self, aids):
        preview = self.backlog.preview(self.scan_id, album_ids=aids)
        return self.backlog.resolve(self.scan_id, preview['token'], aids)


class BacklogTests(BacklogFixture, unittest.TestCase):
    def test_groups_distinguish_unknown_upgrade_no_match_and_system_work(self):
        for aid, kind in enumerate(('no_proven', 'no_match', 'incomplete', 'failed', 'choice'), 1):
            self.seed(aid, kind)
        self.assertEqual([self.item(aid)['triage_bucket'] for aid in range(1, 6)],
                         ['no_proven_upgrade', 'no_match', 'waiting', 'waiting', 'needs_choice'])
        self.assertNotIn('lossless version', self.item(1)['triage_label'].lower())
        preview = self.backlog.preview(self.scan_id)
        self.assertTrue(preview['token'])
        self.assertEqual(preview['scan_id'], self.scan_id)
        with self.service.connect() as db:
            for table in ('runs', 'download_jobs', 'import_decisions'):
                self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0], 0)

    def test_no_proven_improvement_is_not_confused_with_only_lossy_catalog_editions(self):
        self.seed(1);self.seed(2,'lossy_catalog')
        # Legacy needs-review rows can retain a completed search with only lossy hits.
        with self.service.connect() as db:
            db.execute("UPDATE discovery_items SET state='needs_review' WHERE scan_id=? AND album_id=2",(self.scan_id,))
        preview=self.backlog.preview(self.scan_id,album_ids=[1,2])
        recommendations={item['album_id']:item['recommendation'] for item in preview['items']}
        self.assertEqual(recommendations,{1:'keep_current',2:'no_lossless'})
        self.assertIn('No Tidal lossless version found',self.item(2)['triage_label'])
        self.assertNotIn('No Tidal lossless version found',self.item(1)['triage_label'])

    def test_selected_exceptions_are_not_resolved_and_decision_survives_restart(self):
        self.seed(1);self.seed(2)
        preview = self.backlog.preview(self.scan_id, album_ids=[1, 2])
        result = self.backlog.resolve(self.scan_id, preview['token'], [1])
        self.assertEqual(result['resolved_count'], 1)
        self.assertEqual(self.item(1, BacklogService(self.service, 'US'))['triage_bucket'], 'resolved')
        self.assertEqual(self.item(2)['triage_bucket'], 'no_proven_upgrade')
        with self.service.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM discovery_items WHERE scan_id=? AND album_id=1', (self.scan_id,)).fetchone()[0], 'needs_review')
            self.assertEqual(db.execute('SELECT count(*) FROM runs').fetchone()[0], 0)

    def test_resolved_album_remains_eligible_for_the_real_scheduler(self):
        self.seed(1);self.resolve([1])
        with self.service.connect() as db:
            db.execute('INSERT OR REPLACE INTO discovery_schedule VALUES(1,0)')
        selected = self.auto.scheduler.select_item(self.auto)
        self.assertIsNotNone(selected)
        self.assertEqual(selected['album_id'], 1)
        self.assertEqual(self.item(1)['triage_bucket'], 'resolved')

    def test_unchanged_recheck_timestamps_and_transient_failures_stay_resolved(self):
        self.seed(1);self.resolve([1])
        def routine(data):
            data.update(last_checked_at=5000, last_success_at=5000, observed_at=5000,
                        reason='Same outcome with different wording')
            data['library']['observed_at'] = 5000
            data['matching_diagnostics']['search_pages'] = 2
            data['matching_diagnostics']['quality_evidence'][0]['observed_at'] = 5000
        self.update(1, routine)
        self.assertEqual(self.item(1)['triage_bucket'], 'resolved')
        self.update(1, lambda d: d.update(check_status='failed', reason='Metadata unavailable; retry later.'))
        self.assertEqual(self.item(1)['triage_bucket'], 'resolved')

    def test_meaningful_catalog_and_baseline_changes_reopen(self):
        for change in ('quality', 'new_edition', 'baseline', 'file_identity', 'file_count'):
            with self.subTest(change=change):
                aid = {'quality': 1, 'new_edition': 2, 'baseline': 3, 'file_identity': 4, 'file_count': 5}[change]
                self.seed(aid);self.resolve([aid])
                def update(data):
                    if change == 'quality':
                        data['matching_diagnostics']['quality_evidence'][0]['catalog_quality'] = 'HI_RES_LOSSLESS'
                    elif change == 'new_edition':
                        edition = copy.deepcopy(data['matching_diagnostics']['quality_evidence'][0])
                        edition['id'] += 100
                        data['matching_diagnostics']['quality_evidence'].append(edition)
                    elif change == 'baseline':
                        data['library']['files'][0]['bits'] = 24
                    elif change == 'file_identity':
                        data['library']['files'][0]['id'] += 1
                    else:
                        data['library']['files'].append(copy.deepcopy(data['library']['files'][0]))
                self.update(aid, update)
                self.assertNotEqual(self.item(aid)['triage_bucket'], 'resolved')

    def test_projection_is_idempotent_and_evidence_order_is_not_a_new_finding(self):
        self.seed(1)
        def add(data):
            data['library']['files'].append(dict(data['library']['files'][0], id=101))
            data['matching_diagnostics']['quality_evidence'].append(dict(data['matching_diagnostics']['quality_evidence'][0], id=2001))
        self.update(1, add)
        self.resolve([1])
        scan=self.auto.scan(self.scan_id)
        first=copy.deepcopy(self.backlog.project(scan))
        self.assertEqual(self.backlog.project(scan),first)
        def reorder(data):
            data['library']['files'].reverse()
            data['matching_diagnostics']['quality_evidence'].reverse()
        self.update(1,reorder)
        self.assertEqual(self.item(1)['triage_bucket'],'resolved')

    def test_expired_preview_is_rejected_without_resolution(self):
        self.seed(1)
        preview=self.backlog.preview(self.scan_id,album_ids=[1])
        with patch('music_upgrader.backlog.now',return_value=preview['expires_at']+1):
            with self.assertRaises(PlanningError):self.backlog.resolve(self.scan_id,preview['token'],[1])
        self.assertNotEqual(self.item(1)['triage_bucket'],'resolved')

    def test_consumed_preview_replay_after_undo_cannot_claim_a_resolution(self):
        self.seed(1)
        preview=self.backlog.preview(self.scan_id,album_ids=[1])
        batch=self.backlog.resolve(self.scan_id,preview['token'],[1])
        self.backlog.undo(self.scan_id,batch['batch_id'])
        with self.assertRaises(PlanningError):self.backlog.resolve(self.scan_id,preview['token'],[1])
        self.assertNotEqual(self.item(1)['triage_bucket'],'resolved')

    def test_skipped_undo_row_cannot_reactivate_when_old_evidence_returns(self):
        original=self.seed(1)
        batch=self.resolve([1])
        self.update(1,lambda d:d['library']['files'][0].update(bits=24))
        result=self.backlog.undo(self.scan_id,batch['batch_id'])
        self.assertEqual(result['skipped_count'],1)
        self.update(1,lambda d:d.update(copy.deepcopy(original)))
        self.assertNotEqual(self.item(1)['triage_bucket'],'resolved')

    def test_undo_of_old_batch_preserves_a_newer_separate_decision(self):
        self.seed(1)
        old=self.resolve([1])
        self.update(1,lambda d:d['library']['files'][0].update(bits=24))
        new=self.resolve([1])
        result=self.backlog.undo(self.scan_id,old['batch_id'])
        self.assertEqual(result['skipped_count'],1)
        self.assertEqual(self.item(1)['triage_bucket'],'resolved')
        self.assertEqual(self.item(1)['resolution']['batch_id'],new['batch_id'])

    def test_country_and_upgrade_policy_reopen_but_request_spacing_does_not(self):
        self.seed(1);self.resolve([1])
        self.assertNotEqual(self.item(1, BacklogService(self.service, 'GB'))['triage_bucket'], 'resolved')
        import music_upgrader.backlog as module
        with patch.object(module, 'POLICY_VERSION', str(module.POLICY_VERSION)+'-changed'):
            self.assertNotEqual(self.item(1)['triage_bucket'], 'resolved')
        from music_upgrader.settings import SettingsStore
        store = SettingsStore(self.service)
        settings = store.discovery()
        settings['request_spacing_seconds'] = settings['request_spacing_seconds'] + 1
        store.save_discovery(settings)
        self.assertEqual(self.item(1)['triage_bucket'], 'resolved')

    def test_stale_preview_and_out_of_scope_ids_fail_atomically(self):
        self.seed(1);self.seed(2)
        preview = self.backlog.preview(self.scan_id, album_ids=[1])
        with self.assertRaises(PlanningError):
            self.backlog.resolve(self.scan_id, preview['token'], [1, 2])
        self.assertNotEqual(self.item(1)['triage_bucket'], 'resolved')
        self.update(1, lambda d: d['library']['files'][0].update(bits=24))
        with self.assertRaises(PlanningError):
            self.backlog.resolve(self.scan_id, preview['token'], [1])
        self.assertNotEqual(self.item(1)['triage_bucket'], 'resolved')

    def test_cross_scan_and_duplicate_ids_are_rejected(self):
        self.seed(1)
        preview = self.backlog.preview(self.scan_id, album_ids=[1])
        with self.service.connect() as db:
            db.execute("INSERT INTO discovery_scans(id,state,created_at,expanded) VALUES('other','complete',2000,1)")
        with self.assertRaises(PlanningError):self.backlog.resolve('other', preview['token'], [1])
        with self.assertRaises(PlanningError):self.backlog.resolve(self.scan_id, preview['token'], [1, 1])

    def test_undo_is_scoped_and_does_not_clobber_changed_evidence(self):
        self.seed(1);self.seed(2)
        batch = self.resolve([1, 2])
        self.update(2, lambda d: d['library']['files'][0].update(bits=24))
        result = self.backlog.undo(self.scan_id, batch['batch_id'])
        self.assertEqual(result['undone_count'], 1)
        self.assertEqual(result['skipped_count'], 1)
        self.assertNotEqual(self.item(1)['triage_bucket'], 'resolved')
        self.assertNotEqual(self.item(2)['triage_bucket'], 'resolved')
        with self.assertRaises(PlanningError):self.backlog.undo('wrong-scan', batch['batch_id'])

    def test_incomplete_search_and_missing_metadata_cannot_claim_no_upgrade(self):
        self.seed(1, 'incomplete');self.seed(2, 'failed')
        preview = self.backlog.preview(self.scan_id, album_ids=[1, 2])
        for item in preview['items']:
            self.assertEqual(item['triage_bucket'], 'waiting')
            self.assertFalse(item.get('recommendation'))
        with self.assertRaises(PlanningError):self.backlog.resolve(self.scan_id, preview['token'], [1, 2])
