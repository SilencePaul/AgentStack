import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from router import gitlab_mr_merge as gm
from router.gitlab_ingress import Ingress
from router.store import Store


SHA = 'a' * 40
BASE = 'b' * 40


class FakeClient:
    """In-memory stand-in for GitLabOpsClient (never touches the network)."""

    def __init__(self, changes=None, mr=None, pipeline=None):
        self._changes = list(changes or [])
        self._mr = dict(mr or {})
        self._pipeline = pipeline
        self.merged = []
        self.notes = []

    def changes(self, iid):
        return list(self._changes)

    def mr(self, iid):
        return dict(self._mr)

    def pipeline(self, iid):
        return self._pipeline

    def note(self, iid, text, key):
        self.notes.append((iid, text, key))

    def merge(self, iid, sha):
        self.merged.append((iid, sha))
        return {'state': 'merged'}


def opened_mr(sha=SHA, target='dev', merge_status='can_be_merged', state='opened'):
    return {'state': state, 'target_branch': target, 'sha': sha, 'merge_status': merge_status}


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'router.sqlite3')
        self.addCleanup(self.store.close)
        (self.root / 'clone').mkdir()
        # apps.tsv: d365 + hr are whitelisted; 'other' is registered but not.
        (self.root / 'apps.tsv').write_text(
            'd365\tsales/d365-nano\nhr\thr/hr_interview_schedule\nother\totherapp\n',
            encoding='utf-8')
        self.cfg = gm.OpsConfig({
            'enabled': True, 'baseline': 'dev', 'project_id': 2080,
            'gitlab_url': 'https://gitlab.invalid', 'project_path': 'example/demo-apps',
            'clone_ops': str(self.root / 'clone'), 'wt_root': str(self.root / 'wt'),
            'apps_tsv': str(self.root / 'apps.tsv'), 'app_column': 1, 'path_column': 2,
            'cooldown_s': 0, 'dev_pipeline_wait_s': 300,
            'app_teams': {
                'd365': {'team_id': 'team-d365', 'dir_prefix': 'sales/d365-nano',
                         'test_command': ['python', '-c', 'pass']},
                'hr': {'team_id': 'team-hr', 'dir_prefix': 'hr/hr_interview_schedule',
                       'test_command': ['python', '-m', 'pytest', '-q']},
            },
        }, package_root=str(self.root))

    def seed(self, source_key, **over):
        intent = {'iid': 1, 'sha': SHA, 'target': 'dev', 'project_id': 2080,
                  'team_id': 'team-d365', 'app_key': 'd365', 'stage': 'queued',
                  'source_key': source_key,
                  'reply': {'channel_id': 'chan', 'root_id': 'root', 'team': 'team-d365'},
                  'updated_at': 0}
        intent.update(over)
        self.store.set_meta(gm._intent_key(source_key), intent)
        return intent


    def admit(self,key):
        intent=self.store.meta(gm._intent_key(key))
        project='fixture-'+key
        directory=self.root/project;directory.mkdir()
        self.store.add_project(project,directory)
        task=self.store.submit(project,'review')
        snapshot=task['project']
        snapshot.update(policy={'version':1,'actions':['merge_mr','notify']},
                        mr_review={'iid':intent['iid'],'project_id':2080,'target':'dev','head':SHA})
        self.store.db.execute('UPDATE tasks SET project=?,attempt=1 WHERE id=?',(__import__('json').dumps(snapshot),task['id']))
        self.store.set_meta('mr.review:'+task['id'],{'attempt':1,'verdict':'PASS','mr':{'iid':intent['iid'],'project_id':2080,'target':'dev','head_sha':SHA}})
        intent.update(task_id=task['id'],admission_version=1)
        self.store.set_meta(gm._intent_key(key),intent)


class ClassifyAppTest(Fixture):
    def test_single_whitelisted_app(self):
        app, reason = gm.classify_app(FakeClient(changes=['sales/d365-nano/a.py']), 1, self.cfg)
        self.assertEqual('d365', app)
        self.assertIsNone(reason)

    def test_multi_app_ignored(self):
        app, reason = gm.classify_app(
            FakeClient(changes=['sales/d365-nano/a.py', 'hr/hr_interview_schedule/b.py']), 1, self.cfg)
        self.assertIsNone(app)
        self.assertEqual('multi', reason)

    def test_non_whitelist_app_ignored(self):
        app, reason = gm.classify_app(FakeClient(changes=['otherapp/x.py']), 1, self.cfg)
        self.assertIsNone(app)
        self.assertEqual('non-whitelist', reason)

    def test_unbound_file_ignored(self):
        app, reason = gm.classify_app(FakeClient(changes=['README.md']), 1, self.cfg)
        self.assertIsNone(app)
        self.assertEqual('unbound', reason)


class GateStatusTest(Fixture):
    def gate(self, mr, pipeline):
        self.cfg._intent_head = SHA
        return gm._gate_status(FakeClient(mr=mr, pipeline=pipeline), 1, self.cfg)

    def test_pipeline_success_merges(self):
        action, _ = self.gate(opened_mr(), {'status': 'success', 'sha': SHA})
        self.assertEqual('merge', action)

    def test_running_pipeline_defers(self):
        action, _ = self.gate(opened_mr(), {'status': 'running', 'sha': SHA})
        self.assertEqual('defer', action)

    def test_failed_pipeline_blocks(self):
        action, _ = self.gate(opened_mr(), {'status': 'failed', 'sha': SHA})
        self.assertEqual('block', action)

    def test_missing_pipeline_blocks(self):
        action, detail = self.gate(opened_mr(), None)
        self.assertEqual('block', action)
        self.assertIn('pipeline', detail)
        self.assertIn('未取得同 SHA 本地完整等价证据', detail)
        self.assertIn('不视为通过', detail)

    def test_non_dev_target_never_merges(self):
        action, detail = self.gate(opened_mr(target='main'), {'status': 'success', 'sha': SHA})
        self.assertEqual('block', action)
        self.assertIn('永不自动合并', detail)

    def test_sha_drift_blocks(self):
        action, detail = self.gate(opened_mr(sha='c' * 40), {'status': 'success', 'sha': 'c' * 40})
        self.assertEqual('block', action)
        self.assertIn('漂移', detail)

    def test_conflict_blocks(self):
        action, detail = self.gate(opened_mr(merge_status='cannot_be_merged'),
                                   {'status': 'success', 'sha': SHA})
        self.assertEqual('block', action)
        self.assertIn('冲突', detail)

    def test_closed_mr_blocks(self):
        action, _ = self.gate(opened_mr(state='closed'), {'status': 'success', 'sha': SHA})
        self.assertEqual('block', action)

    def test_merged_to_main_is_not_claimed_already(self):
        # A merge into a non-baseline must never be reported as an auto-merge landing.
        action, _ = self.gate(opened_mr(state='merged', target='main'), {'status': 'success', 'sha': SHA})
        self.assertEqual('block', action)

    def test_merged_drifted_head_is_not_claimed_already(self):
        action, _ = self.gate(opened_mr(state='merged', sha='c' * 40), {'status': 'success', 'sha': 'c' * 40})
        self.assertEqual('block', action)

    def test_merged_mr_reports_already(self):
        # Crash after a successful merge must not be mis-blocked as "not opened".
        action, _ = self.gate(opened_mr(state='merged'), {'status': 'success', 'sha': SHA})
        self.assertEqual('already', action)


class LocalTestGateTest(Fixture):
    def test_no_new_red_passes(self):
        team = {'test_command': ['python', '-c', 'pass']}
        def run(base, head):
            return ['pre_existing_failure']  # identical on both sides
        ok, _ = gm.local_test_gate(team, SHA, BASE, self.cfg, run=run)
        self.assertTrue(ok)

    def test_new_red_blocks(self):
        team = {'test_command': ['python', '-c', 'pass']}
        def run(base, head):
            return ['merged_only_fail'] if head == SHA else []
        ok, detail = gm.local_test_gate(team, SHA, BASE, self.cfg, run=run)
        self.assertFalse(ok)
        self.assertIn('新增', detail)

    def test_unparseable_blocks(self):
        team = {'test_command': ['python', '-c', 'pass']}
        ok, detail = gm.local_test_gate(team, SHA, BASE, self.cfg, run=lambda b, h: None)
        self.assertFalse(ok)
        self.assertIn('可比较', detail)

    def test_missing_command_blocks(self):
        ok, _ = gm.local_test_gate({}, SHA, BASE, self.cfg, run=lambda b, h: [])
        self.assertFalse(ok)

    def test_missing_clone_blocks(self):
        cfg = gm.OpsConfig(dict(self.cfg.raw, clone_ops=str(self.root / 'nope')), package_root=str(self.root))
        team = {'test_command': ['python', '-c', 'pass']}
        ok, _ = gm.local_test_gate(team, SHA, BASE, cfg, run=lambda b, h: [])
        self.assertFalse(ok)

    def test_unresolvable_baseline_equal_to_head_blocks(self):
        # Empty (non-git) clone -> no dev tip; base falls back to == head -> never a
        # vacuous pass (this is the red line: untested must not be treated as green).
        team = {'test_command': ['python', '-c', 'pass']}
        ok, detail = gm.local_test_gate(team, SHA, SHA, self.cfg, run=lambda b, h: [])
        self.assertFalse(ok)
        self.assertIn('基线', detail)


class SubmitIntentTest(Fixture):
    def test_idempotent_by_source_key(self):
        first = gm.submit_intent(self.store, 'sk-1', {'iid': 5, 'sha': SHA, 'target': 'dev',
                                                      'project_id': 2080, 'team_id': 'team-d365',
                                                      'app_key': 'd365', 'reply': {}})
        second = gm.submit_intent(self.store, 'sk-1', {'iid': 5, 'sha': SHA, 'stage': 'mutated'})
        self.assertEqual('queued', first['stage'])
        self.assertEqual('queued', second['stage'])  # second returns the original
        self.assertEqual(1, len(list(gm.iter_intents(self.store))))


class AdvanceStateMachineTest(Fixture):
    def _drive(self, client, source_key, gate=None):
        intent = self.seed(source_key)
        stages = [intent['stage']]
        for _ in range(8):
            intent = gm.advance(self.store, source_key, dict(intent), self.cfg, client, gate=gate)
            stages.append(intent['stage'])
            if intent['stage'] in ('done', 'blocked'):
                break
        return intent, stages

    def test_happy_path_lands_and_notifies(self):
        client = FakeClient(mr=opened_mr(), pipeline={'status': 'success', 'sha': SHA})
        # Once merging issues PUT /merge, awaiting reads a merged MR.
        original_merge = client.merge
        def merge_after(iid, sha):
            result = original_merge(iid, sha)
            client._mr['state'] = 'merged'
            return result
        client.merge = merge_after
        intent, stages = self._drive(client, 'sk-ok')
        self.assertEqual('done', intent['stage'])
        self.assertIn('merging', stages)
        self.assertIn('awaiting_dev_pipeline', stages)
        self.assertIn('landed_verified', stages)
        self.assertEqual([(1, SHA)], client.merged)
        pending = self.store.outbox_pending()
        self.assertEqual(1, len(pending))
        self.assertIn('已合并', pending[0]['text'])

    def test_explicit_intent_adopts_live_title_before_merge(self):
        # Operator submits carry iid+head only: the merge path must read the live
        # title instead of printing the team_id fallback as 'None'.
        client = FakeClient(mr=dict(opened_mr(), title='fix: hr window'),
                            pipeline={'status': 'success', 'sha': SHA})
        original_merge = client.merge
        def merge_after(iid, sha):
            result = original_merge(iid, sha)
            client._mr['state'] = 'merged'
            return result
        client.merge = merge_after
        intent, stages = self._drive(client, 'sk-title')
        self.assertEqual('done', intent['stage'])
        self.assertEqual('fix: hr window', intent.get('mr_title'))
        pending = self.store.outbox_pending()
        self.assertEqual(1, len(pending))
        self.assertIn('\u300cfix: hr window\u300d', pending[0]['text'])
        self.assertNotIn('None', pending[0]['text'])

    def test_missing_title_and_team_never_renders_none(self):
        # An operator submit snapshot carries neither a title nor a team_id, which is
        # exactly the shape that printed the 'or team_id' fallback as 'None'.
        client = FakeClient(mr=opened_mr(target='main'), pipeline={'status': 'success', 'sha': SHA})
        intent = self.seed('sk-notitle', team_id=None)
        for _ in range(8):
            intent = gm.advance(self.store, 'sk-notitle', dict(intent), self.cfg, client)
            if intent['stage'] in ('done', 'blocked'):
                break
        self.assertEqual('blocked', intent['stage'])
        pending = self.store.outbox_pending()
        self.assertEqual(1, len(pending))
        self.assertNotIn('None', pending[0]['text'])
        self.assertIn('MR !1', pending[0]['text'])

    def test_blocked_notifies_and_never_merges(self):
        client = FakeClient(mr=opened_mr(target='main'), pipeline={'status': 'success', 'sha': SHA})
        intent, stages = self._drive(client, 'sk-main')
        self.assertEqual('blocked', intent['stage'])
        self.assertEqual([], client.merged)  # privileged write never happens
        pending = self.store.outbox_pending()
        self.assertEqual(1, len(pending))
        self.assertIn('未合并', pending[0]['text'])

    def test_local_gate_pass_is_blocked_by_l91(self):
        client = FakeClient(mr=opened_mr(), pipeline=None)  # missing pipeline -> no local fallback
        intent = self.seed('sk-local')
        advanced = gm.advance(self.store, 'sk-local', dict(intent), self.cfg, client,
                              gate=lambda team, head, base, cfg: (True, 'no new red'))
        self.assertEqual('blocked', advanced['stage'])
        self.assertEqual([], client.merged)

    def test_local_gate_fail_blocks(self):
        client = FakeClient(mr=opened_mr(), pipeline=None)
        intent = self.seed('sk-localfail')
        advanced = gm.advance(self.store, 'sk-localfail', dict(intent), self.cfg, client,
                              gate=lambda team, head, base, cfg: (False, '新增 2 个失败用例'))
        self.assertEqual('blocked', advanced['stage'])
        self.assertEqual([], client.merged)

    def test_crash_after_merge_is_idempotent(self):
        # Simulate the crash window: intent left in 'merging' but the MR already merged.
        # Re-advancing must recognize it landed and NEVER issue a second PUT /merge.
        client = FakeClient(mr=opened_mr(state='merged'), pipeline={'status': 'success', 'sha': SHA})
        intent = self.seed('sk-crash', stage='merging')
        advanced = gm.advance(self.store, 'sk-crash', dict(intent), self.cfg, client)
        self.assertEqual('awaiting_dev_pipeline', advanced['stage'])
        self.assertEqual([], client.merged)

    def test_queued_already_merged_skips_to_verify(self):
        client = FakeClient(mr=opened_mr(state='merged'), pipeline={'status': 'success', 'sha': SHA})
        intent = self.seed('sk-queued-merged')
        advanced = gm.advance(self.store, 'sk-queued-merged', dict(intent), self.cfg, client)
        self.assertEqual('awaiting_dev_pipeline', advanced['stage'])
        self.assertEqual([], client.merged)

    def test_local_gate_vacuous_baseline_blocks(self):
        # Real local_test_gate (no injected seam): no resolvable dev tip and
        # base==head -> the gate must fail closed and never issue a write.
        client = FakeClient(mr=opened_mr(), pipeline=None)
        intent = self.seed('sk-vac')  # no baseline_sha set
        advanced = gm.advance(self.store, 'sk-vac', dict(intent), self.cfg, client)
        self.assertEqual('blocked', advanced['stage'])
        self.assertEqual([], client.merged)

    def test_deferred_recovers_to_queued_after_backoff(self):
        intent = self.seed('sk-def', stage='deferred', deferred_at=int(time.time() * 1000) - 10_000_000)
        advanced = gm.advance(self.store, 'sk-def', dict(intent), self.cfg,
                              FakeClient(mr=opened_mr(), pipeline={'status': 'success', 'sha': SHA}))
        self.assertEqual('queued', advanced['stage'])

    def test_deferred_stays_within_backoff(self):
        intent = self.seed('sk-def2', stage='deferred', deferred_at=int(time.time() * 1000))
        advanced = gm.advance(self.store, 'sk-def2', dict(intent), self.cfg, FakeClient())
        self.assertEqual('deferred', advanced['stage'])

    def test_done_notify_flags_unsynced_defect(self):
        intent = self.seed('sk-defect', stage='defect_table_updated',
                           defect_status='failed', defect_detail='123（远端 403）')
        advanced = gm.advance(self.store, 'sk-defect', dict(intent), self.cfg, FakeClient())
        self.assertEqual('done', advanced['stage'])
        text = self.store.outbox_pending()[0]['text']
        self.assertIn('缺陷表未联动', text)
        self.assertNotIn('缺陷表已联动', text)

    def test_done_notify_broadcasts_on_main_timeline(self):
        # Merge verdicts drop the thread root so the notice is visible in the
        # channel main timeline (only question/answer traffic keeps threads).
        intent = self.seed('sk-defect2', stage='defect_table_updated',
                           defect_status='failed', defect_detail='123（远端 403）')
        self.assertIn('root_id', intent['reply'])
        gm.advance(self.store, 'sk-defect2', dict(intent), self.cfg, FakeClient())
        notice = self.store.outbox_pending()[-1]
        self.assertNotIn('root_id', notice['reply_to'])
        self.assertEqual('chan', notice['reply_to']['channel_id'])


class ScrubWriteTokenTest(unittest.TestCase):
    def test_removed_from_env(self):
        with patch.dict(os.environ, {'MR_OPS_WRITE_TOKEN': 'glpat-secret'}):
            gm.scrub_write_token('MR_OPS_WRITE_TOKEN')
            self.assertNotIn('MR_OPS_WRITE_TOKEN', os.environ)

    def test_absent_name_is_noop(self):
        gm.scrub_write_token(None)
        gm.scrub_write_token('')


class SerialLockTest(Fixture):
    def test_second_merge_defers_while_one_in_flight(self):
        self.seed('busy', stage='awaiting_dev_pipeline', sha=SHA)
        client = FakeClient(mr=opened_mr(), pipeline={'status': 'success', 'sha': SHA})
        intent = self.seed('waiting')
        advanced = gm.advance(self.store, 'waiting', dict(intent), self.cfg, client)
        self.assertEqual('deferred', advanced['stage'])
        self.assertEqual([], client.merged)  # no privileged write while another is merging

    def test_active_merge_owner_skips_self(self):
        self.seed('m', stage='merging')
        self.assertIsNone(gm._active_merge_owner(self.store, 'm'))
        self.assertEqual('m', gm._active_merge_owner(self.store, 'other'))

    def test_round_admits_only_one_merge_toward_flight(self):
        self.seed('sk-a')
        self.seed('sk-b')
        self.admit('sk-a');self.admit('sk-b')
        client = FakeClient(mr=opened_mr(), pipeline={'status': 'success', 'sha': SHA})
        progressed = gm._run_round(self.store, self.cfg, client, threading.Event())
        self.assertTrue(progressed)
        stages = {i['source_key']: i['stage'] for i in gm.iter_intents(self.store)}
        self.assertEqual(1, list(stages.values()).count('merging'))
        self.assertEqual(1, list(stages.values()).count('deferred'))
        # The privileged write happens in a later round; a single round never merges two.
        self.assertEqual([], client.merged)


class DefectSyncTest(Fixture):
    def test_inert_without_binding(self):
        status, _ = gm._sync_defect(self.store, {'app_key': 'd365'}, self.cfg, defect=None)
        self.assertEqual('skipped', status)

    def test_pending_when_binding_but_no_client(self):
        cfg = gm.OpsConfig(dict(self.cfg.raw, app_teams=dict(
            self.cfg.app_teams, d365={'team_id': 'team-d365', 'defect_binding': {'x': 1}})),
            package_root=str(self.root))
        status, _ = gm._sync_defect(self.store, {'app_key': 'd365'}, cfg, defect=None)
        self.assertEqual('pending', status)


class FakeTable:
    """Stand-in for bug_table.FeishuTable (offline; mirrors record/transition)."""
    def __init__(self, statuses):
        self.statuses = dict(statuses)
        self.transitions = []

    def record(self, issue, binding):
        return {'record_id': 'rec-' + issue['id'], 'status': self.statuses[issue['id']]}

    def transition(self, issue, binding, expected, target, expected_record_id=None):
        if self.statuses[issue['id']] != expected:
            raise ValueError('Unsupported defect transition')
        if expected_record_id != 'rec-' + issue['id']:
            raise ValueError('Table record identity changed')
        self.statuses[issue['id']] = target
        self.transitions.append((issue['id'], expected, target))
        return {'record_id': 'rec-' + issue['id'], 'status': target}


class DefectUpdaterTest(Fixture):
    BINDING = {'source': {'provider': 'local'}, 'defect_table': {'sync_owner': 'agentstack'}}

    def updater(self, table):
        return gm.make_defect_updater(self.cfg, table_factory=lambda team_cfg: table)

    def client(self, title, description=''):
        return FakeClient(mr={'state': 'merged', 'target_branch': 'dev',
                              'sha': SHA, 'merge_status': 'can_be_merged',
                              'title': title, 'description': description})

    def test_landed_defects_move_to_pending_retest(self):
        table = FakeTable({'123': '修复中', '456': '修复中'})
        status, detail = self.updater(table)(
            {'iid': 1, 'sha': SHA}, {'issue_regex': None}, self.BINDING, self.client('fix login #123', 'closes #456'))
        self.assertEqual('updated', status)
        self.assertEqual({'123': '待复测', '456': '待复测'}, table.statuses)
        self.assertEqual(2, len(table.transitions))

    def test_custom_issue_regex(self):
        table = FakeTable({'789': '修复中'})
        status, _ = self.updater(table)(
            {'iid': 1}, {'issue_regex': r'BUG-(\d+)'}, self.BINDING,
            self.client('resolve BUG-789 quickly'))
        self.assertEqual('updated', status)
        self.assertEqual(['789'], [t[0] for t in table.transitions])

    def test_already_pending_retest_is_idempotent(self):
        table = FakeTable({'123': '待复测'})
        status, _ = self.updater(table)(
            {'iid': 1}, {'issue_regex': None}, self.BINDING, self.client('fix #123'))
        self.assertEqual('already', status)
        self.assertEqual([], table.transitions)

    def test_wrong_current_status_is_not_touched(self):
        table = FakeTable({'123': '待修'})
        status, detail = self.updater(table)(
            {'iid': 1}, {'issue_regex': None}, self.BINDING, self.client('fix #123'))
        self.assertEqual('failed', status)
        self.assertEqual([], table.transitions)
        self.assertIn('待修', detail)

    def test_non_local_owner_never_written(self):
        table = FakeTable({'123': '修复中'})
        status, _ = self.updater(table)(
            {'iid': 1}, {'issue_regex': None},
            {'source': {'provider': 'zdsh'}, 'defect_table': {'sync_owner': 'agentstack'}},
            self.client('fix #123'))
        self.assertEqual('skipped', status)
        self.assertEqual([], table.transitions)

    def test_mr_without_issue_is_skipped(self):
        table = FakeTable({})
        status, _ = self.updater(table)(
            {'iid': 1}, {'issue_regex': None}, self.BINDING, self.client('chore: cleanup'))
        self.assertEqual('skipped', status)

    def test_missing_client_is_pending(self):
        table = FakeTable({})
        status, _ = self.updater(table)({'iid': 1}, {'issue_regex': None}, self.BINDING, None)
        self.assertEqual('pending', status)


class PerAppDefectTableTest(Fixture):
    """Spec item: each app keeps its OWN defect table (not a single shared one)."""

    def _binding(self, app_token, table_id):
        return {'source': {'provider': 'local'},
                'defect_table': {'sync_owner': 'agentstack', 'app_token': app_token, 'table_id': table_id}}

    def test_each_app_resolves_its_own_table(self):
        self.cfg.app_teams['d365']['defect_binding'] = self._binding('APP-D365', 'TBL-D365')
        self.cfg.app_teams['hr']['defect_binding'] = self._binding('APP-HR', 'TBL-HR')
        tables = {'d365': FakeTable({'123': '修复中'}), 'hr': FakeTable({'456': '修复中'})}
        used = []

        def factory(team_cfg):
            token = team_cfg['defect_binding']['defect_table']['app_token']
            used.append(token)
            return tables['d365'] if token == 'APP-D365' else tables['hr']

        defect = gm.make_defect_updater(self.cfg, table_factory=factory)
        d365_client = FakeClient(mr={'state': 'merged', 'title': 'fix d365 #123'})
        hr_client = FakeClient(mr={'state': 'merged', 'title': 'schedule #456'})
        s1, _ = gm._sync_defect(self.store, {'app_key': 'd365', 'iid': 1, 'sha': SHA}, self.cfg, defect, d365_client)
        s2, _ = gm._sync_defect(self.store, {'app_key': 'hr', 'iid': 2, 'sha': SHA}, self.cfg, defect, hr_client)
        self.assertEqual('updated', s1)
        self.assertEqual('updated', s2)
        # d365 touched only its own row/table; hr only its own -> no cross writes.
        self.assertEqual({'123': '待复测'}, tables['d365'].statuses)
        self.assertEqual({'456': '待复测'}, tables['hr'].statuses)
        self.assertEqual(['APP-D365', 'APP-HR'], used)

    def test_unbound_app_stays_inert(self):
        # No defect_binding for the app -> merge leg never writes any table.
        status, _ = gm._sync_defect(self.store, {'app_key': 'd365', 'iid': 1, 'sha': SHA},
                                    self.cfg, gm.make_defect_updater(self.cfg), FakeClient(mr={'title': '#1'}))
        self.assertEqual('skipped', status)


class ProjectRegistrationTest(Fixture):
    """The team-model re-registration the Spec §team-model requires, verified offline."""

    def _mono(self):
        root = self.root / 'mono'
        (root / 'sales' / 'd365-nano').mkdir(parents=True)
        (root / 'hr' / 'hr_interview_schedule').mkdir(parents=True)
        return root

    def test_umbrella_blocks_subdir_add(self):
        root = self._mono()
        self.store.add_project('synapse-apps-review', root)
        with self.assertRaises(ValueError):
            self.store.add_project('d365-nano', root / 'sales' / 'd365-nano')

    def test_remove_enables_per_app_teams_and_git_mode(self):
        root = self._mono()
        self.store.add_project('synapse-apps-review', root)
        self.store.remove_project('synapse-apps-review')
        self.store.add_project('d365-nano', root / 'sales' / 'd365-nano')
        self.store.add_project('hr-interview-schedule', root / 'hr' / 'hr_interview_schedule')
        cfg = self.store.update_project('d365-nano', workspace_mode='git')
        self.assertEqual('git', cfg['workspace_mode'])
        self.assertEqual({'d365-nano', 'hr-interview-schedule'}, {p['id'] for p in self.store.projects()})

    def test_remove_refuses_while_task_active(self):
        root = self._mono()
        self.store.add_project('d365-nano', root / 'sales' / 'd365-nano')
        self.store.submit('d365-nano', 'goal', 'k', {'channel_id': 'c', 'root_id': 'r'})
        with self.assertRaises(ValueError):
            self.store.remove_project('d365-nano')

    def test_remove_unknown_project_raises(self):
        with self.assertRaises(ValueError):
            self.store.remove_project('nope')

    def test_update_rejects_bad_workspace_mode(self):
        root = self._mono()
        self.store.add_project('d365-nano', root / 'sales' / 'd365-nano')
        with self.assertRaises(ValueError):
            self.store.update_project('d365-nano', workspace_mode='bogus')


class FakeOps:
    """Minimal OpsRouter facade for the ingress routing branch."""
    enabled = True
    project_id = 2080
    baseline = 'dev'

    def __init__(self, app_key, reason=None):
        self.result = (app_key, reason)
        self.cfg = SimpleNamespace(app_teams={'d365': {'team_id': 'team-d365'},
                                              'hr': {'team_id': 'team-hr'}},
                                   package_root=None)

    def classify(self, iid):
        return self.result

    def team_for(self, app_key):
        return {'team_id': 'team-' + app_key, 'channel_id': 'chan-' + app_key,
                'root_id': 'root-' + app_key, 'owner_id': 'own-' + app_key,
                'project_config_path': '.runtime/gitlab-ops/' + app_key + '.project.json'}


class IngressRoutingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'router.sqlite3')
        self.addCleanup(self.store.close)
        for team in ('team-d365', 'team-hr'):
            (self.root / team).mkdir()
            self.store.add_project(team, self.root / team)
        self.settings = {'gitlab_author_mm_ids': {'7': 'mm7'}, 'rules': {'pilot': {
            'project_id': 2080, 'team': 'team-d365', 'target_branch': 'dev',
            'fallback': {'channel_id': 'fb', 'root_id': 'fbr', 'owner_id': 'fbo'}}}}
        self.secret = 's' * 32

    def event(self):
        return {'object_kind': 'merge_request', 'project': {'id': 2080}, 'object_attributes': {
            'iid': 1403, 'author_id': 7, 'action': 'open', 'target_branch': 'dev',
            'last_commit': {'id': SHA}}}

    def test_whitelisted_app_routes_to_its_team(self):
        ingress = Ingress(self.store, self.settings, self.secret, ops=FakeOps('d365'))
        result = ingress.receive('pilot', self.secret, 'Merge Request Hook', self.event())
        task = self.store.get(result['task_id'])
        spec = task['project']['mr_review']
        self.assertTrue(spec['merge_eligible'])
        self.assertEqual('d365', spec['app_key'])
        self.assertEqual('team-d365', spec['team_id'])
        self.assertEqual(2080, spec['project_id'])
        self.assertEqual('chan-d365', task['reply_to']['channel_id'])
        # Merge-eligible review must instruct the read-only ai-native-mr-audit inventory.
        self.assertIn('ai-native-mr-audit', task['goal'])
        self.assertIn('mr_audit.py --project-config', task['goal'])

    def test_multi_app_is_ignored_without_task(self):
        ingress = Ingress(self.store, self.settings, self.secret, ops=FakeOps(None, reason='multi'))
        result = ingress.receive('pilot', self.secret, 'Merge Request Hook', self.event())
        self.assertEqual({'ignored': True, 'reason': 'multi'}, result)
        self.assertEqual([], self.store.tasks())

    def test_off_whitelist_ops_keeps_review_only_path(self):
        # ops disabled -> the original single-team review-only behavior is preserved.
        ops = FakeOps('d365')
        ops.enabled = False
        ingress = Ingress(self.store, self.settings, self.secret, ops=ops)
        result = ingress.receive('pilot', self.secret, 'Merge Request Hook', self.event())
        spec = self.store.get(result['task_id'])['project']['mr_review']
        self.assertNotIn('merge_eligible', spec)
        # ops off -> the generic review-only goal (no audit-skill instruction).
        self.assertNotIn('ai-native-mr-audit', self.store.get(result['task_id'])['goal'])


class InjectReadTokenTest(unittest.TestCase):
    """Reviewer workers may only ever see the least-privilege read ticket."""

    def _cfg(self, **over):
        block = {'enabled': True, 'gitlab_url': 'https://gitlab.invalid',
                 'project_path': 'example/demo-apps', 'read_token_env': 'MR_RO_TOKEN',
                 'write_token_env': 'MR_OPS_WRITE_TOKEN', 'app_teams': {'d365': {'team_id': 't'}}}
        block.update(over)
        return gm.OpsConfig(block, package_root=str(Path(tempfile.mkdtemp())))

    def test_read_file_populates_env_and_survives_clean(self):
        from router.worker import clean_environment
        root = Path(tempfile.mkdtemp())
        (root / 'ro.pat').write_text('glpat-readonly\n', encoding='utf-8')
        cfg = self._cfg(read_token_file='ro.pat')
        cfg.read_token_file = str(root / 'ro.pat')
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(gm.inject_read_token(cfg))
            self.assertEqual(os.environ['MR_RO_TOKEN'], 'glpat-readonly')
            # clean_environment must NOT strip it -> reviewer sees the read ticket.
            self.assertEqual(clean_environment().get('MR_RO_TOKEN'), 'glpat-readonly')
            # ...and the write ticket is never in the worker environment.
            self.assertNotIn('MR_OPS_WRITE_TOKEN', clean_environment())

    def test_existing_env_wins(self):
        cfg = self._cfg()
        with patch.dict(os.environ, {'MR_RO_TOKEN': 'operator-provided'}):
            self.assertTrue(gm.inject_read_token(cfg))
            self.assertEqual(os.environ['MR_RO_TOKEN'], 'operator-provided')

    def test_disabled_is_noop(self):
        cfg = self._cfg()
        cfg.enabled = False
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(gm.inject_read_token(cfg))
            self.assertNotIn('MR_RO_TOKEN', os.environ)

    def test_missing_file_is_noop(self):
        cfg = self._cfg()
        cfg.read_token_file = str(Path(tempfile.mkdtemp()) / 'absent.pat')
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(gm.inject_read_token(cfg))
            self.assertNotIn('MR_RO_TOKEN', os.environ)

    def test_exported_write_token_is_hidden_from_workers(self):
        # If an operator exports the Maintainer ticket to serve for the Router,
        # inject_read_token must move it out of the shared environment so worker
        # subprocesses never inherit it, while _load_token still resolves it.
        from router.worker import clean_environment
        cfg = self._cfg()
        with patch.dict(os.environ, {'MR_OPS_WRITE_TOKEN': 'glpat-maintainer'}, clear=True):
            gm.inject_read_token(cfg)
            self.assertNotIn('MR_OPS_WRITE_TOKEN', os.environ)
            self.assertNotIn('MR_OPS_WRITE_TOKEN', clean_environment())
            self.assertEqual(gm._load_token(cfg), 'glpat-maintainer')


class NoRedirectOpenerTest(unittest.TestCase):
    """The privileged writer must never forward PRIVATE-TOKEN on a 3xx redirect."""

    def test_request_uses_no_redirect_handler(self):
        from urllib.request import HTTPRedirectHandler
        captured = {}

        class FakeOpener:
            def open(self, request, timeout=None):
                captured['req'] = request

                class Resp:
                    def read(self_):
                        return b'{}'

                    def __enter__(self_):
                        return self_

                    def __exit__(self_, *exc):
                        return False
                return Resp()

        def fake_build_opener(*handlers):
            captured['handlers'] = handlers
            return FakeOpener()

        cfg = SimpleNamespace(gitlab_url='https://gitlab.invalid',
                              project_path='example/demo-apps')
        client = gm.GitLabOpsClient(cfg)
        with patch.object(gm, 'build_opener', fake_build_opener), \
                patch.object(gm, '_load_token', lambda c: 'glpat-secret'):
            client._request('/ping')
        handlers = captured['handlers']
        self.assertEqual(1, len(handlers))
        self.assertIsInstance(handlers[0], HTTPRedirectHandler)
        # A no-redirect handler refuses to follow a 3xx (returns None -> HTTPError).
        self.assertIsNone(handlers[0].redirect_request(None, None, 302, 'Found', None, 'https://evil/'))


class RoundIsolationTest(Fixture):
    """One poisoned intent must not starve the rest of the round (availability)."""

    def test_one_failing_intent_does_not_block_others(self):
        class BoomClient(FakeClient):
            def mr(self, iid):
                if iid == 1:
                    raise gm.RemoteError(500)
                return dict(self._mr)

        self.seed('sk-boom', iid=1)
        self.seed('sk-ok', iid=2)
        self.admit('sk-boom');self.admit('sk-ok')
        client = BoomClient(mr=opened_mr(), pipeline={'status': 'success', 'sha': SHA})
        progressed = gm._run_round(self.store, self.cfg, client, threading.Event())
        stages = {i['source_key']: i['stage'] for i in gm.iter_intents(self.store)}
        self.assertTrue(progressed)
        # The healthy MR still advanced even though the other one raised.
        self.assertEqual('merging', stages['sk-ok'])
        # The transient error is surfaced via health, without crashing the loop.
        self.assertTrue(str(self.store.meta('mrmerge_health')).startswith('error:'))


class IntentIidStashTest(Fixture):
    """advance must stash the iid the local fallback fetches the MR ref with."""

    def test_advance_stashes_iid_for_local_fallback(self):
        client = FakeClient(mr=opened_mr(), pipeline=None)  # missing pipeline -> local_gate
        intent = self.seed('sk-iid', iid=777)
        gm.advance(self.store, 'sk-iid', dict(intent), self.cfg, client,
                   gate=lambda team, head, base, cfg: (True, 'ok'))
        self.assertEqual(777, self.cfg._intent_iid)


class ReportFirstOrderTest(Fixture):
    """The comment is the artifact the final notice links to: merge never leads."""

    def test_merge_waits_until_the_report_comment_is_durable(self):
        from router import report_publish
        self.store.report_comment_projects = {2080}
        client = FakeClient(mr=opened_mr(), pipeline={'status': 'success', 'sha': SHA})
        intent = self.seed('sk-report-order')
        advanced = gm.advance(self.store, 'sk-report-order', dict(intent), self.cfg, client)
        self.assertEqual('deferred', advanced['stage'])
        self.assertIn('报告评论尚未发布', advanced['reason'])
        self.assertEqual([], client.merged)
        # The comment becoming durable releases the merge on the next round.
        self.store.set_meta(report_publish.note_key(2080, intent['iid'], SHA),
                            {'note_id': 7, 'url': 'http://gitlab.invalid/mr/1#note_7'})
        advanced = gm.advance(self.store, 'sk-report-order', dict(advanced), self.cfg, client)
        self.assertNotEqual('deferred', advanced['stage'])


if __name__ == '__main__':
    unittest.main()
