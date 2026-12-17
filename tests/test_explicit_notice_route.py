"""Offline doubles for the business-notice path (scope hr-channel-scope-update-20261210).

Every network edge is a stand-in: the GitLab client, the MM transport and the
reviewer are never started. What is proved here is the shape of the production
chain: an explicit entry carries the real title and link, the registry rebuild
cannot drop them, the merge intent keeps them, the notice renders them, and the
registered business channel - not the maintenance DM - receives the result
addressed to that MR's author, exactly once.
"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from router import business_grant as bg
from router import cli
from router import explicit_task as et
from router import gitlab_mr_merge as gm
from router import mm
from router.bug_clients import RemoteError
from router.execution import PolicyError
from router.project_registry import ProjectRegistry
from router.store import Store

SHA = 'a' * 40
BASE = 'b' * 40
TITLE = 'hr/hr_interview_schedule: 示例表格样式变更，去掉底部横向滚动轴'
URL = 'http://gitlab.example.invalid/example/demo-apps/-/merge_requests/875'
TEAM = 'demo-team'
TEAM_ID = 'b97fbcb34e473deb95274a2fc1'
CHANNEL = 'demo-review-progress'
CHANNEL_ID = '132fba778a49b66686bad62e8a'
AUTHOR_MM = '55de4c4070d52884fa85c0e7d1'


def notice_block(authors=None):
    return {'team': TEAM, 'team_id': TEAM_ID, 'channel': CHANNEL, 'channel_id': CHANNEL_ID,
            'channel_display': '示例项目进展',
            'authors': authors if authors is not None else {
                'user001': {'user_id': AUTHOR_MM, 'username': 'user001'}}}


def grant(author='user001', iid=875):
    return {'version': 1, 'project_id': 2080, 'iid': iid, 'target': 'dev', 'head': SHA,
            'author': author, 'actions': ['merge_mr', 'notify'],
            'notify': {'dm_user': author, 'user_id': AUTHOR_MM,
                       'channel_id': '78a76938f5b3b34ec777c90f78',
                       'root_id': '3de67711f4014b32e718751412'},
            'basis': 'operator dispatch'}


def binding(title=TITLE, web_url=URL, iid=875):
    return {'project_id': 2080, 'iid': iid, 'head': SHA, 'base': BASE, 'target': 'dev',
            'title': title, 'web_url': web_url}


class FakeStore:
    """Just the two Store methods explicit_task.submit touches."""

    def __init__(self):
        from types import SimpleNamespace
        self.project_registry = SimpleNamespace(data={'runner_socket': '/tmp/runner.sock'})
        self.tasks = {}

    def submit_snapshot(self, project_id, goal, snapshot, source_key=None, reply_to=None):
        task = {'id': 'task-1', 'project_id': project_id, 'goal': goal, 'project': snapshot,
                'reply_to': reply_to, 'source_key': source_key, 'status': 'queued', 'attempt': 0}
        self.tasks[task['id']] = task
        return task

    def event(self, *args, **kwargs):
        pass


class StubRegistry(ProjectRegistry):
    """The real registry with only the read-only GitLab read bound to one payload.

    A staged checkout is re-proved against the MR on every prepare, so the tests
    that reach ``prepare`` need that read; nothing else is doubled.
    """

    def __init__(self, data):
        super().__init__(data)
        self.mr_value = {}

    def _ops_router(self):
        return type('OpsRouter', (), {'client': self})()

    def mr(self, iid):
        return dict(self.mr_value, iid=iid)


def registry(notice=None, mr=None):
    entry = {'workflow': 'single',
             'rules': 'HR resident read-only review',
             'mr_review': {'project_id': 2080, 'target': 'dev', 'merge_eligible': False},
             'policy': {'version': 1, 'actions': [], 'paused': False, 'require_tests': False,
                        'ci_required': False, 'ci_basis': 'no CI gate in the hr repository',
                        'allow_local_gate': False, 'required_checks': [], 'ci_jobs': []},
             'execution': {'backend': 'local-isolated', 'config_version': 'c1', 'skill_version': 's1',
                           'skills': '/tmp/skills', 'image': 'img@sha256:' + '0' * 64}}
    if notice is not None:
        entry['notice'] = notice
    data = {'version': 1, 'runner_socket': '/tmp/runner.sock',
            'common_rules': 'read the pinned diff',
            'projects': {'hr': entry}}
    reg = StubRegistry(data) if mr is not None else ProjectRegistry(data)
    if mr is not None:
        reg.mr_value = mr
    return reg


class BindingTest(unittest.TestCase):
    def test_full_title_and_link_are_kept_verbatim(self):
        value = et.validate_binding(binding())
        self.assertEqual(TITLE, value['mr_title'])
        self.assertEqual(URL, value['web_url'])

    def test_long_title_is_not_truncated_and_two_hundred_is_the_cap(self):
        long_title = 'H' * 200
        self.assertEqual(long_title, et.validate_binding(binding(title=long_title))['mr_title'])
        with self.assertRaises(PolicyError):
            et.validate_binding(binding(title='H' * 201))

    def test_multiline_title_is_refused(self):
        with self.assertRaises(PolicyError):
            et.validate_binding(binding(title='line one\nline two'))

    def test_link_must_name_this_merge_request(self):
        with self.assertRaises(PolicyError):
            et.validate_binding(binding(web_url=URL.replace('875', '1876')))

    def test_title_and_link_are_optional(self):
        value = et.validate_binding(binding(title=None, web_url=None))
        self.assertEqual('', value['mr_title'])
        self.assertEqual('', value['web_url'])


class RegistryNoticeTest(unittest.TestCase):
    def test_notice_is_normalised_at_load(self):
        reg = registry(notice_block())
        self.assertEqual(CHANNEL_ID, reg.entry('hr')['notice']['channel_id'])
        self.assertEqual('user001', reg.entry('hr')['notice']['authors']['user001']['username'])

    def test_notice_without_author_mapping_is_refused(self):
        with self.assertRaises(PolicyError):
            registry(notice_block(authors={}))

    def test_notice_with_unverified_identity_is_refused(self):
        with self.assertRaises(PolicyError):
            registry(notice_block(authors={'user001': {'user_id': 'short', 'username': 'user001'}}))


class SubmitRouteTest(unittest.TestCase):
    def submit(self, auth=None, notice=None, spec=None):
        store, reg = FakeStore(), registry(notice=notice)
        with patch.object(et, 'stage', return_value={'path': '/tmp/tree', 'evidence': '/tmp/e.json',
                                                     'changed_paths': ['hr/hr_interview_schedule/a.py']}):
            task = et.submit(store, spec or binding(), 'review', repo='/tmp/repo', staging_root='/tmp/stage',
                             entry=dict(reg.entry('hr'), runner_socket='/tmp/runner.sock'),
                             authorization=auth)
        return task, store

    def test_registered_channel_replaces_the_maintenance_dm(self):
        task, _ = self.submit(auth=grant(), notice=notice_block())
        route = task['reply_to']
        self.assertEqual(CHANNEL_ID, route['channel_id'])
        self.assertEqual(TEAM, route['team'])
        self.assertEqual(AUTHOR_MM, route['mention_id'])
        self.assertEqual('user001', route['mention_username'])
        self.assertEqual(875, route['mr_iid'])
        # The maintenance thread must not travel with a business result.
        self.assertNotIn('root_id', route)
        self.assertNotIn('dm_user', route)
        self.assertEqual(CHANNEL_ID, task['project']['business_notice']['channel_id'])

    def test_unmapped_author_is_refused_instead_of_falling_back(self):
        with self.assertRaises(PolicyError) as caught:
            self.submit(auth=grant(), notice=notice_block(authors={
                'someoneelse': {'user_id': 'q' * 26, 'username': 'someoneelse'}}))
        self.assertIn('No verified MM identity', str(caught.exception))

    def test_read_only_submission_keeps_no_business_route(self):
        task, _ = self.submit(auth=None, notice=notice_block())
        self.assertIsNone(task['reply_to'])
        self.assertNotIn('business_notice', task['project'])

    def test_snapshot_carries_title_and_link(self):
        task, _ = self.submit(auth=grant(), notice=notice_block())
        spec = task['project']['mr_review']
        self.assertEqual(TITLE, spec['mr_title'])
        self.assertEqual(URL, spec['web_url'])


class RebuildTest(unittest.TestCase):
    """The registry rebuild must not drop per-task facts (the None bug's root).

    The rebuild also re-proves the staged tree against the MR readback, so this
    fixture is a real base..head repository and the GitLab read is bound to it.
    """

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tree = self.root / 'tree'
        self.tree.mkdir()
        self.base, self.head = self._build_tree()
        self.evidence = self.root / 'evidence.json'
        self.evidence.write_text(
            json.dumps({'version': 1, 'clean': True, 'head': self.head, 'base': self.base,
                        'path': str(self.tree),
                        'changed_paths': ['hr/hr_interview_schedule/a.py']}),
            encoding='utf-8')

    def _build_tree(self):
        def git(*args):
            return subprocess.run(['git', '-C', str(self.tree)] + list(args), check=True,
                                  capture_output=True, text=True).stdout
        git('init', '-q')
        git('config', 'user.email', 'test@example.invalid')
        git('config', 'user.name', 'test')
        (self.tree / 'hr' / 'hr_interview_schedule').mkdir(parents=True)
        target = self.tree / 'hr' / 'hr_interview_schedule' / 'a.py'
        target.write_text('one\n', encoding='utf-8')
        git('add', '-A')
        git('commit', '-qm', 'base')
        base = git('rev-parse', 'HEAD').strip()
        target.write_text('two\n', encoding='utf-8')
        git('commit', '-qam', 'head')
        return base, git('rev-parse', 'HEAD').strip()

    def mr(self):
        return {'project_id': 2080, 'iid': 875, 'state': 'opened', 'draft': False,
                'sha': self.head, 'target_branch': 'dev',
                'diff_refs': {'base_sha': self.base},
                'author': {'id': 299, 'username': 'user001'},
                'created_at': '2026-12-10T09:00:00Z',
                'title': TITLE, 'web_url': URL}

    def task(self):
        return {'id': 't1', 'project_id': 'hr', 'attempt': 1, 'project': {
            'path': str(self.tree), 'mr_review': {'project_id': 2080, 'iid': 875,
                                                  'head': self.head, 'base': self.base,
                                                  'target': 'dev',
                                                  'mr_title': TITLE, 'web_url': URL},
            'staged_checkout': {'path': str(self.tree), 'evidence': str(self.evidence)}}}

    def test_prepare_keeps_the_title_and_the_link(self):
        reg = registry(notice=notice_block(), mr=self.mr())
        project = reg.prepare(self.task())
        self.assertEqual(TITLE, project['mr_review']['mr_title'])
        self.assertEqual(URL, project['mr_review']['web_url'])

    def test_save_workspace_keeps_a_registry_shaped_spec(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        store = Store(root / 'router.sqlite3')
        self.addCleanup(store.close)
        work = root / 'work'
        work.mkdir()
        store.add_project('hr', work)
        task = store.submit('hr', 'review')
        snapshot = dict(task['project'], mr_review={'project_id': 2080, 'iid': 875, 'head': SHA,
                                                    'mr_title': TITLE, 'web_url': URL})
        store.db.execute('UPDATE tasks SET project=?,status=?,attempt=1 WHERE id=?',
                         (json.dumps(snapshot), 'running', task['id']))
        saved = store.save_workspace(task['id'], dict(snapshot, mr_review={'project_id': 2080,
                                                                          'iid': 875, 'head': SHA}))
        self.assertEqual(TITLE, saved['project']['mr_review']['mr_title'])
        self.assertEqual(URL, saved['project']['mr_review']['web_url'])

    def test_save_workspace_accepts_a_derived_route_without_an_initial_reply(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        store = Store(root / 'router.sqlite3')
        self.addCleanup(store.close)
        work = root / 'work'
        work.mkdir()
        store.add_project('hr', work)
        task = store.submit('hr', 'review')
        self.assertIsNone(task['reply_to'])
        route = {'channel_id': 'w' * 26, 'team': 'demo-team', 'mr_iid': 959,
                 'unmapped_author': True, 'unmapped_author_name': 'demo_user'}
        snapshot = dict(task['project'], mr_route=route,
                        mr_review={'project_id': 2080, 'iid': 959, 'head': SHA,
                                   'mr_title': TITLE, 'web_url': URL})
        store.db.execute('UPDATE tasks SET project=?,status=?,attempt=1 WHERE id=?',
                         (json.dumps(snapshot), 'running', task['id']))
        saved = store.save_workspace(task['id'], snapshot)
        self.assertEqual(route, saved['reply_to'])


class FakeGitLab:
    def __init__(self, mr=None, pipeline=None):
        self._mr = dict(mr or {})
        self._pipeline = pipeline
        self.merged = []
        self.notes = []

    def changes(self, iid):
        return ['hr/hr_interview_schedule/a.py']

    def mr(self, iid):
        return dict(self._mr)

    def pipeline(self, iid):
        return self._pipeline

    def note(self, iid, text, key):
        self.notes.append((iid, text, key))

    def merge(self, iid, sha):
        self.merged.append((iid, sha))
        return {'state': 'merged'}


def opened(sha=SHA, target='dev', state='opened', **over):
    value = {'state': state, 'target_branch': target, 'sha': sha,
             'merge_status': 'can_be_merged'}
    value.update(over)
    return value


class MergeNoticeTest(unittest.TestCase):
    """Intent -> notice, with the business route and no maintenance thread root."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'router.sqlite3')
        self.addCleanup(self.store.close)
        (self.root / 'clone').mkdir()
        (self.root / 'apps.tsv').write_text('d365\tsales/d365-nano\nhr\thr/hr_interview_schedule\n',
                                            encoding='utf-8')
        self.cfg = gm.OpsConfig({
            'enabled': True, 'baseline': 'dev', 'project_id': 2080,
            'gitlab_url': 'https://gitlab.invalid', 'project_path': 'example/demo-apps',
            'clone_ops': str(self.root / 'clone'), 'wt_root': str(self.root / 'wt'),
            'apps_tsv': str(self.root / 'apps.tsv'), 'app_column': 1, 'path_column': 2,
            'cooldown_s': 0, 'dev_pipeline_wait_s': 300,
            'app_teams': {'hr': {'team_id': 'team-hr', 'dir_prefix': 'hr/hr_interview_schedule',
                                 'test_command': ['python', '-c', 'pass']}},
        }, package_root=str(self.root))

    def seed(self, key, **over):
        from types import SimpleNamespace
        intent = {'iid': 875, 'sha': SHA, 'target': 'dev', 'project_id': 2080,
                  'team_id': 'team-hr', 'app_key': 'hr', 'stage': 'queued', 'source_key': key,
                  'mr_title': TITLE, 'web_url': URL,
                  'reply': {'channel_id': CHANNEL_ID, 'team': TEAM,
                            'mention_id': AUTHOR_MM, 'mention_username': 'user001',
                            'mr_iid': 875},
                  'admission_version': 1, 'actions': ['merge_mr', 'notify'],
                  'updated_at': 0, 'task_id': 'fixture-' + key}
        intent.update(over)
        self.store.set_meta(gm._intent_key(key), intent)
        return intent

    def drive(self, client, key):
        intent = self.store.meta(gm._intent_key(key)) or self.seed(key)
        for _ in range(8):
            intent = gm.advance(self.store, key, dict(intent), self.cfg, client)
            if intent['stage'] in ('done', 'blocked'):
                break
        return intent

    def merging_client(self, **mr_over):
        client = FakeGitLab(mr=opened(**mr_over), pipeline={'status': 'success', 'sha': SHA})
        original = client.merge

        def merge_after(iid, sha):
            result = original(iid, sha)
            client._mr['state'] = 'merged'
            return result

        client.merge = merge_after
        return client

    def test_merged_notice_has_full_title_link_and_business_route(self):
        intent = self.drive(self.merging_client(web_url=URL), 'sk-1')
        self.assertEqual('done', intent['stage'])
        pending = self.store.outbox_pending()
        self.assertEqual(1, len(pending))
        text = pending[0]['text']
        self.assertIn('\u300c' + TITLE + '\u300d', text)
        self.assertIn(URL, text)
        self.assertNotIn('None', text)
        route = json.loads(pending[0]['reply_to']) if isinstance(pending[0]['reply_to'], str) \
            else pending[0]['reply_to']
        self.assertEqual(CHANNEL_ID, route['channel_id'])
        self.assertNotIn('root_id', route)
        self.assertNotIn('dm_user', route)
        self.assertEqual(AUTHOR_MM, route['mention_id'])

    def test_duplicate_advance_delivers_once(self):
        intent = self.drive(self.merging_client(web_url=URL), 'sk-2')
        self.assertEqual('done', intent['stage'])
        gm.advance(self.store, 'sk-2', dict(intent), self.cfg, self.merging_client(web_url=URL))
        self.assertEqual(1, len(self.store.outbox_pending()))

    def test_link_is_backfilled_from_the_live_mr_when_the_intent_lacks_it(self):
        intent = self.drive(self.merging_client(web_url=URL), 'sk-3')
        self.assertEqual(URL, intent.get('web_url'))
        self.assertIn(URL, self.store.outbox_pending()[0]['text'])

    def test_foreign_link_is_never_adopted(self):
        self.seed('sk-4', web_url='')
        intent = self.drive(self.merging_client(web_url=URL.replace('875', '1')), 'sk-4')
        self.assertEqual('', intent.get('web_url', ''))
        self.assertNotIn('merge_requests/1', self.store.outbox_pending()[0]['text'])

    def test_lost_merge_response_reads_back_instead_of_reposting(self):
        client = FakeGitLab(mr=opened(), pipeline={'status': 'success', 'sha': SHA})
        calls = {'n': 0}

        def merge_lost(iid, sha):
            calls['n'] += 1
            client._mr['state'] = 'merged'          # the server did merge
            raise RemoteError(None)                 # but the answer was lost

        client.merge = merge_lost
        self.seed('sk-5')
        intent = self.drive(client, 'sk-5')
        self.assertEqual('done', intent['stage'])
        self.assertEqual(1, calls['n'])             # never a blind second write
        pending = self.store.outbox_pending()
        self.assertEqual(1, len(pending))
        self.assertIn('已合并进 dev', pending[0]['text'])


class FakeAiCrew(mm.AiCrew):
    def __init__(self, users=None):
        super().__init__('/bin/false')
        self._identity = 'bot000000000000000000000'
        self.users = users if users is not None else {
            AUTHOR_MM: {'id': AUTHOR_MM, 'username': 'user001'}}
        self.channels = {CHANNEL_ID: {'id': CHANNEL_ID, 'name': CHANNEL, 'type': 'O'}}
        self.name_to_id = {CHANNEL: CHANNEL_ID}
        self.posts = {}
        self.calls = []

    def get(self, path):
        if path.startswith('/users/'):
            value = self.users.get(path.split('/')[-1])
            if value is None:
                raise RuntimeError('unknown user')
            return dict(value)
        if path.startswith('/channels/') and '/posts' in path:
            if 'before=' in path:
                return {'first_inaccessible_post_time': 0, 'order': [], 'posts': {}}
            ids = sorted(self.posts)
            return {'first_inaccessible_post_time': 0, 'order': ids,
                    'posts': {i: dict(self.posts[i]) for i in ids}}
        if path.startswith('/channels/'):
            return dict(self.channels[path.split('/')[-1]])
        raise RuntimeError('unexpected path ' + path)

    def call(self, *args):
        self.calls.append(list(args))
        if args and args[0] == 'say':
            target = args[1]
            channel_id = self.name_to_id.get(target, target)
            post_id = 'p%d' % (len(self.posts) + 1)
            self.posts[post_id] = {'id': post_id, 'user_id': self._identity,
                                   'channel_id': channel_id, 'create_at': 1_700_000_000_000,
                                   'message': args[2], 'delete_at': 0}
            return {'ok': True, 'post_id': post_id}
        return {'ok': True}


class BusinessDeliveryTest(unittest.TestCase):
    route = {'channel_id': CHANNEL_ID, 'team': TEAM, 'mention_id': AUTHOR_MM,
             'mention_username': 'user001', 'mr_iid': 875}

    def test_delivery_lands_on_the_registered_channel_and_mentions_the_author(self):
        client = FakeAiCrew()
        client._send_one(dict(self.route), 'MR !875「' + TITLE + '」已合并进 dev\n' + URL, 'mr-merge:merged:sk')
        self.assertEqual(1, len(client.calls))
        args = client.calls[0]
        self.assertEqual('say', args[0])
        self.assertEqual(CHANNEL, args[1])
        self.assertIn('--team', args)
        self.assertEqual(TEAM, args[args.index('--team') + 1])
        self.assertNotIn('--root', args)
        self.assertNotIn('--dm', args)
        body = args[2]
        self.assertTrue(body.startswith('@user001 '))
        self.assertIn('[router-delivery:mr-merge:merged:sk]', body)
        self.assertNotIn('@all', body)

    def test_a_literal_at_sign_never_becomes_a_second_mention(self):
        client = FakeAiCrew()
        client._send_one(dict(self.route), 'MR !875 @all 已合并', 'k-1')
        body = client.calls[0][2]
        self.assertEqual(1, body.count('@'))
        self.assertIn('＠all', body)

    def test_repeating_the_same_key_does_not_post_twice(self):
        client = FakeAiCrew()
        client._send_one(dict(self.route), 'MR !875 已合并', 'k-2')
        client._send_one(dict(self.route), 'MR !875 已合并', 'k-2')
        self.assertEqual(1, len(client.calls))

    def test_username_drift_from_the_registration_is_refused(self):
        client = FakeAiCrew(users={AUTHOR_MM: {'id': AUTHOR_MM, 'username': 'someoneelse'}})
        with self.assertRaises(ValueError):
            client._send_one(dict(self.route), 'MR !875 已合并', 'k-3')
        self.assertEqual([], client.calls)


class RouteTest(unittest.TestCase):
    def test_registered_channel_route_has_no_thread_and_no_dm(self):
        route = bg.route(bg.validate(grant(), et.validate_binding(binding())),
                         bg.validate_notice(notice_block()))
        self.assertEqual(CHANNEL_ID, route['channel_id'])
        self.assertEqual(TEAM, route['team'])
        self.assertEqual(AUTHOR_MM, route['mention_id'])
        self.assertNotIn('root_id', route)
        self.assertNotIn('dm_user', route)

    def test_no_registered_channel_keeps_the_existing_dm_route(self):
        route = bg.route(bg.validate(grant(), et.validate_binding(binding())))
        self.assertEqual('3de67711f4014b32e718751412', route['root_id'])
        self.assertEqual('user001', route['dm_user'])


class HistoryNotReplayedTest(unittest.TestCase):
    def test_delivery_only_touches_unsent_rows(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        store = Store(root / 'router.sqlite3')
        self.addCleanup(store.close)
        store.enqueue_notice({'dm_user': 'user001', 'root_id': 'tu395'}, 'old one', 'old:1')
        store.enqueue_notice({'dm_user': 'user001', 'root_id': 'tu395'}, 'old two', 'old:2')
        for row in store.outbox_pending():
            store.outbox_sent(row['id'])
        store.enqueue_notice({'channel_id': CHANNEL_ID, 'team': TEAM}, 'MR !875 已合并\n' + URL,
                             'mr-merge:merged:hr-875')
        sent = []

        class Sender:
            def send(self, route, text, key):
                sent.append((route, text, key))

        import threading
        cli.deliver_pending(store, Sender(), threading.Event())
        self.assertEqual(1, len(sent))
        self.assertEqual('mr-merge:merged:hr-875', sent[0][2])
        self.assertEqual(CHANNEL_ID, sent[0][0]['channel_id'])
        self.assertEqual([], store.outbox_pending())
        texts = [row[0] for row in store.db.execute('SELECT text FROM outbox ORDER BY id')]
        self.assertEqual(['old one', 'old two', 'MR !875 已合并\n' + URL], texts)

    def test_old_history_rows_stay_sent(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        store = Store(root / 'router.sqlite3')
        self.addCleanup(store.close)
        store.enqueue_notice({'dm_user': 'user001'}, 'historic', 'historic:1')
        for row in store.outbox_pending():
            store.outbox_sent(row['id'])
        self.assertEqual([], store.outbox_pending())
        rows = [(r[0], r[1]) for r in store.db.execute('SELECT dedup_key,sent FROM outbox')]
        self.assertEqual([('historic:1', 1)], rows)


if __name__ == '__main__':
    unittest.main()
