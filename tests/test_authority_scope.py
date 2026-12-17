"""The approved standing policy, not the task snapshot, decides what one MR may do.

Every case runs the real ``ProjectRegistry.prepare`` on an operator-shaped tree;
only the GitLab read is bound to an MR payload. The scope facts (author, T0,
project, target, changed-path prefix) live in the registration and are re-checked
for every task, and the author identity itself comes from the MR readback - a
binding written into the snapshot is overwritten, never trusted.
"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from router.execution import PolicyError
from router.project_registry import ProjectRegistry
from router.store import Store

TITLE = 'hr/hr_interview_schedule: 示例配置页删除无用的「操作」列'
URL = 'http://gitlab.example.invalid/example/demo-apps/-/merge_requests/916'
TEAM, TEAM_ID = 'demo-team', 'b97fbcb34e473deb95274a2fc1'
CHANNEL, CHANNEL_ID = 'demo-review-progress', '132fba778a49b66686bad62e8a'
AUTHOR_MM = '55de4c4070d52884fa85c0e7d1'
SCOPED = 'hr/hr_interview_schedule/sample_view.py'
SCOPE = {'project_id': 2080, 'authors': ['user001'], 'author_ids': [299],
         'created_after': '2026-12-10T07:00:00Z', 'target': 'dev',
         'path_prefix': 'hr/hr_interview_schedule/'}


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo)] + list(args), check=True,
                          capture_output=True, text=True).stdout


class _Ops:
    def __init__(self):
        self.mr_value = {}

    def mr(self, iid):
        return dict(self.mr_value, iid=iid)


class StubRegistry(ProjectRegistry):
    def __init__(self, data, store=None):
        super().__init__(data, store=store)
        self.ops = _Ops()

    def _ops_router(self):
        return type('OpsRouter', (), {'client': self.ops})()


def notice_block():
    return {'team': TEAM, 'team_id': TEAM_ID, 'channel': CHANNEL, 'channel_id': CHANNEL_ID,
            'channel_display': '示例项目进展',
            'authors': {'user001': {'user_id': AUTHOR_MM, 'username': 'user001'}}}


class AuthorityScopeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tree = self.root / 'tree'
        self.tree.mkdir()
        # A real base..head pair: the staged re-proof recomputes the change set from
        # the tree itself, so the fixture has to be a repository, not a bare dir.
        git(self.tree, 'init', '-q')
        git(self.tree, 'config', 'user.email', 'test@example.invalid')
        git(self.tree, 'config', 'user.name', 'test')
        (self.tree / 'hr' / 'hr_interview_schedule').mkdir(parents=True)
        target = self.tree / SCOPED
        target.write_text('one\n', encoding='utf-8')
        git(self.tree, 'add', '-A')
        git(self.tree, 'commit', '-qm', 'base')
        self.base = git(self.tree, 'rev-parse', 'HEAD').strip()
        target.write_text('two\n', encoding='utf-8')
        git(self.tree, 'commit', '-qam', 'head')
        self.head = git(self.tree, 'rev-parse', 'HEAD').strip()
        self.evidence = self.root / 'evidence.json'
        self.write_evidence()
        self.store = Store(self.root / 'state.db')
        self.addCleanup(self.store.close)

    def write_evidence(self, **overrides):
        value = {'version': 1, 'clean': True, 'head': self.head, 'base': self.base,
                 'path': str(self.tree), 'changed_paths': [SCOPED]}
        value.update(overrides)
        self.evidence.write_text(json.dumps(value), encoding='utf-8')

    def registry(self, actions=('merge_mr', 'notify'), scope=SCOPE, notice=True, mr=None):
        policy = {'version': 1, 'actions': list(actions), 'paused': False,
                  'require_tests': False, 'ci_required': False,
                  'ci_basis': 'no CI gate in the hr repository',
                  'allow_local_gate': False, 'required_checks': [], 'ci_jobs': []}
        if scope is not None:
            policy['scope'] = scope
        entry = {'workflow': 'single', 'rules': 'HR resident read-only review',
                 'mr_review': {'project_id': 2080, 'iid': 916, 'target': 'dev',
                               'merge_eligible': False},
                 'policy': policy,
                 'execution': {'backend': 'local-isolated', 'config_version': 'c1',
                               'skill_version': 's1', 'skills': '/tmp/skills',
                               'image': 'img@sha256:' + '0' * 64}}
        if notice:
            entry['notice'] = notice_block()
        reg = StubRegistry({'version': 1, 'runner_socket': '/tmp/runner.sock',
                            'common_rules': 'read the pinned diff',
                            'projects': {'hr': entry}}, store=self.store)
        reg.ops.mr_value = {'project_id': 2080, 'iid': 916, 'state': 'opened',
                            'draft': False, 'sha': self.head, 'target_branch': 'dev',
                            'diff_refs': {'base_sha': self.base},
                            'author': {'id': 299, 'username': 'user001'},
                            'created_at': '2026-12-10T09:00:00Z',
                            'title': TITLE, 'web_url': URL}
        reg.ops.mr_value.update(mr or {})
        return reg

    def task(self, spec=None, carried=None, binding=None):
        staged = {'path': str(self.tree), 'evidence': str(self.evidence)}
        if binding is not None:
            staged['binding'] = binding
        project = {'id': 'hr', 'path': str(self.tree),
                   'mr_review': {'project_id': 2080, 'iid': 916, 'head': self.head,
                                 'base': self.base, 'target': 'dev', 'mr_title': TITLE,
                                 'web_url': URL, **(spec or {})},
                   'staged_checkout': staged}
        if carried is not None:
            project['business_authorization'] = carried
        return {'id': 't1', 'project_id': 'hr', 'attempt': 1, 'continuation': None,
                'project': project}

    def prepare(self, reg, **kwargs):
        return reg.prepare(self.task(**kwargs))

    def alerts(self):
        return self.store.db.execute('SELECT COUNT(*) FROM admin_alerts').fetchone()[0]

    # -- granted ----------------------------------------------------------

    def test_authorised_task_derives_merge_and_notify(self):
        project = self.prepare(self.registry())
        spec = project['mr_review']
        self.assertIs(spec['merge_eligible'], True)
        self.assertEqual(['merge_mr', 'notify'], project['business_authorization']['actions'])
        self.assertEqual('user001', project['business_authorization']['author'])
        self.assertEqual(CHANNEL_ID, project['business_notice']['channel_id'])
        self.assertEqual(CHANNEL_ID, project['mr_route']['channel_id'])
        self.assertEqual(AUTHOR_MM, project['mr_route']['mention_id'])

    def test_read_only_policy_keeps_no_grant(self):
        project = self.prepare(self.registry(actions=()))
        self.assertIs(project['mr_review']['merge_eligible'], False)
        self.assertNotIn('business_authorization', project)
        self.assertEqual(0, self.alerts())

    # -- refused ----------------------------------------------------------

    def test_missing_scope_is_refused_and_reported(self):
        with self.assertRaises(PolicyError) as caught:
            self.prepare(self.registry(scope=None))
        self.assertIn('authority scope', str(caught.exception))
        self.assertEqual(1, self.alerts())

    def test_author_outside_scope_is_refused(self):
        with self.assertRaises(PolicyError) as caught:
            self.prepare(self.registry(mr={'author': {'id': 999, 'username': 'someoneelse'}}))
        self.assertIn('author scope', str(caught.exception))

    def test_author_id_outside_scope_is_refused(self):
        with self.assertRaises(PolicyError) as caught:
            self.prepare(self.registry(mr={'author': {'id': 999, 'username': 'user001'}}))
        self.assertIn('author id is outside', str(caught.exception))

    def test_changed_path_outside_scope_is_refused(self):
        # The evidence claims the same (out-of-scope) change set the tree carries,
        # so the refusal comes from the approved scope, not from the re-proof.
        self.write_evidence(changed_paths=['docs/unrelated.md'])
        with patch('router.explicit_task.changed_paths', return_value=['docs/unrelated.md']):
            with self.assertRaises(PolicyError) as caught:
                self.prepare(self.registry())
        self.assertIn('outside the approved scope', str(caught.exception))

    def test_mr_before_t0_is_refused(self):
        # The snapshot's own binding claims a recent MR; the readback says otherwise.
        with self.assertRaises(PolicyError) as caught:
            self.prepare(self.registry(mr={'created_at': '2026-12-09T00:00:00Z'}),
                         binding={'author': 'user001', 'author_id': 299,
                                  'created_at': '2026-12-10T09:00:00Z'})
        self.assertIn('predates the approved T0', str(caught.exception))

    def test_target_outside_scope_is_refused(self):
        with self.assertRaises(PolicyError) as caught:
            self.prepare(self.registry(), spec={'target': 'main'})
        self.assertIn('target branch', str(caught.exception))

    def test_withdrawn_policy_drops_a_carried_grant(self):
        carried = {'version': 1, 'project_id': 2080, 'iid': 916, 'target': 'dev',
                   'head': self.head, 'author': 'user001', 'actions': ['merge_mr', 'notify'],
                   'notify': {'dm_user': 'user001', 'user_id': AUTHOR_MM,
                              'channel_id': CHANNEL_ID, 'root_id': ''},
                   'basis': 'earlier approval'}
        project = self.prepare(self.registry(actions=()), carried=carried)
        self.assertIs(project['mr_review']['merge_eligible'], False)
        self.assertNotIn('business_authorization', project)

    # -- the MR readback is the only author source ------------------------

    def test_a_binding_written_into_the_snapshot_is_ignored(self):
        forged = {'author': 'someoneelse', 'author_id': 999,
                  'created_at': '2026-12-01T00:00:00Z'}
        project = self.prepare(self.registry(), binding=forged)
        self.assertEqual('user001', project['business_authorization']['author'])
        self.assertEqual(AUTHOR_MM, project['mr_route']['mention_id'])

    def test_a_forged_binding_cannot_authorise_an_out_of_scope_author(self):
        with self.assertRaises(PolicyError) as caught:
            self.prepare(self.registry(mr={'author': {'id': 998, 'username': 'mallory'}}),
                         binding={'author': 'user001', 'author_id': 299,
                                  'created_at': '2026-12-10T09:00:00Z'})
        self.assertIn('author scope', str(caught.exception))

    # -- a retry reuses the workspace and re-derives the grant ------------

    def test_prepare_then_failed_execution_retries_on_the_same_tree(self):
        reg = self.registry()
        task = self.store.submit_snapshot('hr', 'review !916', self.task()['project'],
                                          source_key='mr:2080:916:' + self.head[:8])
        self.store.db.execute("UPDATE tasks SET status='running', attempt=attempt+1 WHERE id=?",
                              (task['id'],))
        task = self.store.get(task['id'])
        first = reg.prepare(task)
        self.assertEqual(['merge_mr', 'notify'], first['business_authorization']['actions'])
        # The scheduler keeps the prepared project in the snapshot; the run then fails.
        self.store.db.execute('UPDATE tasks SET project=? WHERE id=?',
                              (json.dumps(first), task['id']))
        self.store.finish(task['id'], 'failed', 'sandbox exited non-zero after a prepare')
        self.assertEqual('failed', self.store.get(task['id'])['status'])
        self.store.db.execute("UPDATE tasks SET status='queued', attempt=attempt+1 WHERE id=?",
                              (task['id'],))
        retry = self.store.get(task['id'])
        self.assertEqual(2, retry['attempt'])
        second = reg.prepare(retry)
        self.assertEqual(first['path'], second['path'])
        self.assertEqual(first['staged_checkout'], second['staged_checkout'])
        self.assertEqual(['merge_mr', 'notify'], second['business_authorization']['actions'])
        self.assertEqual(AUTHOR_MM, second['mr_route']['mention_id'])

    def test_a_retry_refuses_when_the_mr_head_advanced(self):
        reg = self.registry()
        first = self.prepare(reg)
        reg.ops.mr_value['sha'] = 'e' * 40
        with self.assertRaises(PolicyError) as caught:
            reg.prepare({**self.task(), 'attempt': 2,
                         'project': {**first, 'mr_review': dict(first['mr_review'])}})
        self.assertIn('head advanced', str(caught.exception))

    def test_authorising_scope_never_voids_the_handoff(self):
        # The authorization scope lives in the registration. The snapshot carries
        # only the gate policy, because handoff.normalise_policy is strict: an
        # unknown key voids the whole block and every PASS would be dropped.
        from router.handoff import consume

        project = self.prepare(self.registry())
        self.assertIn('scope', self.registry().entry('hr')['policy'])
        snapshot_policy = project['policy']
        self.assertNotIn('scope', snapshot_policy)
        head = self.head
        task_id = 'f' * 32
        payload = {'version': 1, 'role': 'reviewer', 'task_id': task_id, 'attempt': 1,
                   'mr': {'project_id': 2080, 'iid': 916, 'head_sha': head, 'target': 'dev'},
                   'verdict': 'PASS', 'author_items': [], 'technical_blockers': [],
                   'manual_items': [],
                   'checks': [{'name': 'review diff', 'applicable': True,
                               'command': 'git diff --name-only', 'exit_code': 0,
                               'evidence': 'review.log', 'sha': head}],
                   'ci': {'state': 'success', 'sha': head, 'pipeline_id': 1,
                          'project_id': 2080}}
        text = 'ROUTER_REVIEW: PASS\n' + '```router-handoff\n' + json.dumps(payload) + '\n```'
        view = consume(text, task_id=task_id, attempt=1,
                       mr={'project_id': 2080, 'iid': 916, 'head': head, 'target': 'dev'},
                       required=True, local_gate_allowed=False, require_tests=False,
                       policy=snapshot_policy)
        self.assertTrue(view['valid'], view['errors'])
        self.assertEqual('PASS', view['verdict'], view['pass_errors'])


if __name__ == '__main__':
    unittest.main()
