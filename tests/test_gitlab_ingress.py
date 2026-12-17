import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from router.cli import deliver_pending, serve
from router.gitlab_ingress import Ingress, prepare_review
from router.mm import AiCrew
from router.store import Store
from router.team import TeamWorker
from router.workspaces import git


class Role:
    def __init__(self, command, task, directory, event):
        self.goal = task['goal']
        self.task = task
        self.directory = directory

    def start(self):
        self.directory.mkdir()

    def poll(self):
        reply = 'Read MR diff.'
        if 'ROLE: lead-plan' in self.goal:
            reply = 'Review plan\nROUTER_LEAD: PLAN'
        elif 'ROLE: reviewer' in self.goal:
            spec = self.task['project']['mr_review']
            handoff = {
                'version': 1, 'role': 'reviewer', 'task_id': self.task['id'],
                'attempt': self.task['attempt'],
                'mr': {'project_id': spec.get('project_id'), 'iid': spec['iid'],
                       'head_sha': spec['head'], 'target': spec['target']},
                'verdict': 'BLOCKED', 'author_items': ['app/file: validation missing'],
                'technical_blockers': [], 'manual_items': [],
                'checks': [{'name': 'app/file', 'applicable': True,
                            'command': 'test -f app/file', 'exit_code': 1,
                            'evidence': 'review.log', 'sha': spec['head']}],
                'ci': {'state': 'unknown', 'sha': spec['head'], 'pipeline_id': None,
                       'project_id': None, 'basis': 'pipeline not read for a BLOCKED verdict'}}
            reply = ('app/file: validation missing\nROUTER_REVIEW: BLOCKED\n'
                     '```router-handoff\n' + json.dumps(handoff, ensure_ascii=False) + '\n```')
        return {'status': 'reported_unverified', 'summary': reply, 'process_exit_code': 0}


class IngressTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root/'router.sqlite3')
        self.addCleanup(self.store.close)
        self.repo = self.root/'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'dev')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        git(self.repo, 'config', 'user.name', 'test')
        (self.repo/'.gitlab/ci').mkdir(parents=True)
        (self.repo/'.gitlab/ci/apps.tsv').write_text('outer\tsales\napp\tsales/app\n')
        self.target = self.commit('base')
        git(self.repo, 'checkout', '-qb', 'feature')
        git(self.repo, 'remote', 'add', 'origin', str(self.repo))
        self.store.add_project('team', self.repo)
        self.rule = {'project_id': 42, 'team': 'team', 'target_branch': 'dev',
                     'fallback': {'channel_id': 'triage', 'root_id': 'parent', 'owner_id': 'owner'},
                     'path_column': 2, 'app_routes': {'sales/app': {'channel_id': 'private', 'root_id': 'thread'}}}
        self.settings = {'listen_host': '127.0.0.1', 'port': 0, 'gitlab_author_mm_ids': {'7': 'mm7'},
                         'rules': {'pilot': self.rule}}
        self.secret = 's' * 32
        self.ingress = Ingress(self.store, self.settings, self.secret)

    def commit(self, value, path='sales/app/file'):
        file = self.repo/path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(value)
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', value)
        head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'update-ref', 'refs/merge-requests/1/head', head)
        return head

    def event(self, head):
        return {'object_kind': 'merge_request', 'project': {'id': 42}, 'object_attributes': {
            'iid': 1, 'author_id': 7, 'action': 'update', 'target_branch': 'dev', 'last_commit': {'id': head}}}

    def test_startup_http_scheduler_blocked_mention_and_next_sha(self):
        from router.webhooks import WebhookListener
        settings_path = self.root/'gitlab-webhook.local.json'
        settings_path.write_text(json.dumps(self.settings))
        head = self.commit('one')
        listener_ready = threading.Event()
        addresses = []
        original_start = WebhookListener.start

        def started(listener):
            result = original_start(listener)
            addresses.append(listener.address)
            listener_ready.set()
            return result

        def team(*args):
            return TeamWorker(*args, worker_factory=Role)

        def post(value, token):
            request = Request('http://%s:%d/hooks/gitlab/pilot' % addresses[0],
                              data=json.dumps(self.event(value)).encode(),
                              headers={'X-Gitlab-Token': token, 'X-Gitlab-Event': 'Merge Request Hook'})
            with urlopen(request, timeout=5) as response:
                return json.load(response)

        self.store.set_meta('harness.state_version',1)
        with patch('router.project_registry.ProjectRegistry') as registry, patch.dict(os.environ, AGENTSTACK_GITLAB_WEBHOOK_SECRET=self.secret), patch.object(
                WebhookListener, 'start', started), patch('router.service.Scheduler._start', autospec=True,
                side_effect=self.worker_starter(team)):
            registry.return_value.client.call.return_value={}
            registry.return_value.learning=None
            registry.return_value.current_policy.return_value={'version':1,'actions':['notify']}
            from router.workspaces import prepare
            registry.return_value.prepare.side_effect=lambda task:prepare(task,self.root)
            thread = threading.Thread(target=serve, args=(self.store, {'qoder_command': ['fake'],'harness_release_enabled':True}, self.root),
                                      kwargs={'config_path': self.root/'config.local.json'})
            thread.start()
            try:
                def head_ready(workspace):
                    # ``.git`` appears before HEAD is written; the assertion below needs
                    # the resolved ref, so poll for the same thing it will read.
                    try:
                        return bool(git(workspace, 'rev-parse', 'HEAD').strip())
                    except ValueError:
                        return False

                self.assertTrue(listener_ready.wait(5))
                with self.assertRaises(HTTPError) as ctx:
                    post(head, 'wrong')
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()
                tid = post(head, self.secret)['task_id']
                self.assertEqual(post(head, self.secret)['task_id'], tid)
                # Waiting on the outbox alone races the review sandbox: prepare_review
                # clones inside the serving thread, so an early read can see a missing or
                # half-built work tree ("not a git repository"). Wait for both signals.
                task = None
                for _ in range(200):
                    task = self.store.get(tid)
                    path = (task or {}).get('project', {}).get('path')
                    if self.store.outbox_pending() and path and head_ready(path):
                        break
                    time.sleep(.05)
                self.assertIsNotNone(task)
                self.assertEqual(task['project']['base_sha'], self.target)
                self.assertEqual(git(task['project']['path'], 'rev-parse', 'HEAD'), head)
                self.assertEqual(task['reply_to']['root_id'], 'thread')
                self.assertIn('validation missing', task['summary'])
                self.check_delivery()
                self.assertNotEqual(post(self.commit('two'), self.secret)['task_id'], tid)
                self.assertEqual(len(self.store.tasks()), 2)
            finally:
                self.store.set_meta('shutdown', '1')
                thread.join(10)
                self.assertFalse(thread.is_alive())

    @staticmethod
    def worker_starter(factory):
        from router.service import Scheduler
        start = Scheduler._start
        def run(scheduler, task):
            scheduler.factory = factory
            start(scheduler, task)
        return run

    def check_delivery(self):
        client = AiCrew('simulated')
        post = {'id': 'delivered', 'root_id': '', 'channel_id': 'private',
                'create_at': 10, 'user_id': 'bot'}
        state = {'sent': False}

        def get(path):
            # Dispatch on the requested path instead of a fixed positional list so
            # the assertion holds whether or not mm.py resolves a private channel
            # id to its name (an extra GET /channels/{id}) before delivering.
            if path.startswith('/posts/'):
                return {'channel_id': 'private', 'create_at': 1}
            if path.startswith('/users/me'):
                return {'id': 'bot'}
            if path.startswith('/users/'):
                return {'id': 'mm7', 'username': 'dev7'}
            if '/posts' in path:
                if 'before=' in path or not state['sent']:
                    return {'order': [], 'posts': {}}
                return {'order': ['delivered'], 'posts': {'delivered': post}}
            if path.startswith('/channels/'):
                return {'id': 'private', 'name': 'private'}
            raise AssertionError('unexpected GET ' + path)

        client.get = get

        def send(*args):
            self.assertEqual(args[:2], ('say', 'private'))
            # Verdict broadcasts land on the main timeline: no thread root.
            self.assertNotIn('--root', args)
            self.assertTrue(args[2].startswith('@dev7 '))
            self.assertIn('validation missing', args[2])
            post['message'] = args[2]
            state['sent'] = True
        client.call = send
        self.assertEqual(deliver_pending(self.store, client, threading.Event()), [])
        self.assertFalse(self.store.outbox_pending())

    def test_stale_or_cross_app_review_fails_before_worker(self):
        sha = self.commit('one')
        result = self.ingress.receive('pilot', self.secret, 'Merge Request Hook', self.event(sha))
        spec = self.store.get(result['task_id'])['project']['mr_review']
        new = self.commit('two', 'shared/file')
        with self.assertRaisesRegex(ValueError, '过期'):
            prepare_review(self.repo, self.root/'stale', spec)
        with self.assertRaisesRegex(ValueError, '多个 app'):
            prepare_review(self.repo, self.root/'cross', dict(spec, head=new))

    def test_review_sandbox_ships_origin_baseline_and_remote(self):
        # Audit tooling must never need authorization or a live fetch:
        # origin/<target> and the origin URL come with the sandbox.
        sha = self.commit('one')
        result = self.ingress.receive('pilot', self.secret, 'Merge Request Hook', self.event(sha))
        spec = self.store.get(result['task_id'])['project']['mr_review']
        sandbox = self.root/'sandbox'
        target, _ = prepare_review(self.repo, sandbox, spec)
        self.assertEqual(target, git(sandbox, 'rev-parse', 'refs/remotes/origin/dev'))
        self.assertEqual(str(self.repo), git(sandbox, 'remote', 'get-url', 'origin'))
        self.assertEqual(sha, git(sandbox, 'rev-parse', 'refs/review/head'))

    def test_unknown_author_can_replay_after_mapping(self):
        event = self.event(self.target)
        event['object_attributes']['author_id'] = 9
        for _ in range(2):
            self.assertTrue(self.ingress.receive('pilot', self.secret, 'Merge Request Hook', event)['needs_mapping'])
        self.assertEqual(len(self.store.outbox_pending()), 1)
        self.assertEqual(self.store.outbox_pending()[0]['reply_to']['mention_id'], 'owner')
        self.ingress.authors['9'] = 'new'
        self.assertIn('task_id', self.ingress.receive('pilot', self.secret, 'Merge Request Hook', event))

    def test_newer_head_quietly_supersedes_queued_old_sha_task(self):
        first = self.ingress.receive('pilot', self.secret, 'Merge Request Hook', self.event(self.target))
        sha = self.commit('moved')
        second = self.ingress.receive('pilot', self.secret, 'Merge Request Hook', self.event(sha))
        self.assertEqual('cancelled', self.store.get(first['task_id'])['status'])
        self.assertEqual('queued', self.store.get(second['task_id'])['status'])
        kinds = [r['kind'] for r in self.store.db.execute(
            'SELECT kind FROM events WHERE task_id=?', (first['task_id'],))]
        self.assertIn('superseded', kinds)
        # Quiet supersede: no notification noise for the replaced queue entry.
        self.assertEqual(0, len(self.store.outbox_pending()))
