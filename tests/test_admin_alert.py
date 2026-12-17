"""Offline coverage for the minimal administrator alert chain (hr-admin-alert-20261210).

Every external edge is a deterministic double: the MM transport records what would be
posted, the GitLab side is never started. What is proved is the production chain:

* a business route that cannot be resolved *before* the task exists still leaves one
  administrator alert (no task_id required);
* a failed / unconfirmed business notice is recorded with its stage and remedy, and
  repeating the same failure only bumps a counter;
* the alert is delivered to the fixed maintenance thread and @mentions the operator,
  independent of the broken author mapping; an MM outage keeps it pending with
  backoff and a recovery delivers it exactly once;
* retrying notifications never re-enters review or merge;
* a merged result with no route is alerted instead of vanishing.
"""
import json
import shlex
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from router import admin_alert as aa
from router import business_grant as bg
from router import cli
from router import explicit_task as et
from router import gitlab_mr_merge as gm
from router import mm
from router import report_publish
from router.execution import PolicyError
from router.project_registry import ProjectRegistry
from router.store import Store

SHA = 'a' * 40
BASE = 'b' * 40
TITLE = 'hr/hr_interview_schedule: 示例表格样式变更'
URL = 'http://gitlab.example.invalid/example/demo-apps/-/merge_requests/875'
TEAM = 'demo-team'
CHANNEL = 'demo-review-progress'
CHANNEL_ID = '132fba778a49b66686bad62e8a'
OPERATOR_ID = '55de4c4070d52884fa85c0e7d1'      # user001
PEER_ID = '380ad79c9e65f1c2451dfd4cb6'          # ag_user001 (bot account)
PEER_NAME = 'ag_user001'
DM_CHANNEL_ID = '78a76938f5b3b34ec777c90f78'
ROOT_ID = '3de67711f4014b32e718751412'


def notice_block(authors=None):
    return {'team': TEAM, 'team_id': 'b97fbcb34e473deb95274a2fc1', 'channel': CHANNEL,
            'channel_id': CHANNEL_ID, 'channel_display': '示例项目进展',
            'authors': authors if authors is not None else {
                'user001': {'user_id': OPERATOR_ID, 'username': 'user001'}}}


def grant(author='user001'):
    return {'version': 1, 'project_id': 2080, 'iid': 875, 'target': 'dev', 'head': SHA,
            'author': author, 'actions': ['merge_mr', 'notify'],
            'notify': {'dm_user': author, 'user_id': OPERATOR_ID,
                       'channel_id': DM_CHANNEL_ID, 'root_id': ROOT_ID},
            'basis': 'operator dispatch'}


def binding(title=TITLE, web_url=URL):
    return {'project_id': 2080, 'iid': 875, 'head': SHA, 'base': BASE, 'target': 'dev',
            'title': title, 'web_url': web_url}


def registry(notice=None):
    entry = {'workflow': 'single', 'rules': 'HR resident read-only review',
             'mr_review': {'project_id': 2080, 'target': 'dev', 'merge_eligible': False},
             'policy': {'version': 1, 'actions': [], 'paused': False, 'require_tests': False,
                        'ci_required': False, 'ci_basis': 'no CI gate in the hr repository',
                        'allow_local_gate': False, 'required_checks': [], 'ci_jobs': []},
             'execution': {'backend': 'local-isolated', 'config_version': 'c1',
                           'skill_version': 's1', 'skills': '/tmp/skills',
                           'image': 'img@sha256:' + '0' * 64}}
    if notice is not None:
        entry['notice'] = notice
    return ProjectRegistry({'version': 1, 'runner_socket': '/tmp/runner.sock',
                            'common_rules': 'read the pinned diff',
                            'projects': {'hr': entry}})


class FakeMm(mm.AiCrew):
    """Deterministic MM transport: records the exact argv a real send would use."""

    def __init__(self, fail=None, lose_response=False):
        super().__init__('/bin/false')
        self._identity = OPERATOR_ID
        self.fail = list(fail or [])
        self.lose_response = lose_response
        self.users = {OPERATOR_ID: {'id': OPERATOR_ID, 'username': 'user001'},
                      PEER_ID: {'id': PEER_ID, 'username': PEER_NAME}}
        self.channels = {
            DM_CHANNEL_ID: {'id': DM_CHANNEL_ID, 'type': 'D',
                            'name': OPERATOR_ID + '__' + PEER_ID},
            CHANNEL_ID: {'id': CHANNEL_ID, 'type': 'O', 'name': CHANNEL}}
        self.name_to_id = {CHANNEL: CHANNEL_ID}
        self.posts = {}
        self.calls = []

    def get(self, path):
        if path == '/users/me':
            return {'id': self._identity}
        if path.startswith('/posts/'):
            return {'id': path.split('/')[-1], 'channel_id': DM_CHANNEL_ID,
                    'create_at': 1_700_000_000_000}
        if path.startswith('/channels/') and '/posts' in path:
            if 'before=' in path:
                return {'first_inaccessible_post_time': 0, 'order': [], 'posts': {}}
            channel_id = path.split('/')[2]
            ids = sorted(pid for pid, post in self.posts.items()
                         if post['channel_id'] == channel_id)
            return {'first_inaccessible_post_time': 0, 'order': ids,
                    'posts': {pid: dict(self.posts[pid]) for pid in ids}}
        if path.startswith('/channels/'):
            return dict(self.channels[path.split('/')[-1]])
        if path.startswith('/users/'):
            return dict(self.users[path.split('/')[-1]])
        raise RuntimeError('unexpected path ' + path)

    def call(self, *args):
        self.calls.append(list(args))
        if self.fail:
            raise self.fail.pop(0)
        if args and args[0] == 'say':
            if args[1] == '--dm':
                target, body = args[2], args[3]
                channel_id = DM_CHANNEL_ID if target == PEER_NAME else 'dm-' + target
            else:
                target, body = args[1], args[2]
                channel_id = self.name_to_id.get(target, target)
            root = args[args.index('--root') + 1] if '--root' in args else ''
            post_id = 'p%d' % (len(self.posts) + 1)
            self.posts[post_id] = {'id': post_id, 'user_id': self._identity,
                                   'channel_id': channel_id, 'root_id': root,
                                   'create_at': 1_700_000_000_000 + len(self.posts),
                                   'message': body, 'delete_at': 0}
            if self.lose_response:
                self.lose_response = False
                raise RuntimeError('ai-crew failure {"command":"say","output":"invalid-json"}')
            return {'ok': True, 'post_id': post_id}
        return {'ok': True}


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'router.sqlite3')
        self.addCleanup(self.store.close)
        self.store.set_meta('harness.state_version', 1)

    def submit(self, *, authors=None, notice=True):
        entry = dict(registry(notice=notice_block(authors) if notice else None).entry('hr'),
                     runner_socket='/tmp/runner.sock')
        with patch.object(et, 'stage', return_value={
                'path': '/tmp/tree', 'evidence': '/tmp/e.json',
                'changed_paths': ['hr/hr_interview_schedule/a.py']}):
            return et.submit(self.store, binding(), 'review', repo='/tmp/repo',
                             staging_root='/tmp/stage', entry=entry, authorization=grant())

    def notice_row(self, task, text='✅ MR !875「' + TITLE + '」已合并进 dev\n' + URL,
                   key='mr-merge:merged:hr-875'):
        self.store.enqueue_notice(task['reply_to'], text, key, task['id'])

    def alerts(self):
        return self.store.admin_alerts()


class RouteFailureTest(Base):
    """Failures before the task exists must still leave one administrator alert."""

    def test_missing_author_mapping_is_alerted_before_the_task_exists(self):
        with self.assertRaises(PolicyError):
            self.submit(authors={'someoneelse': {'user_id': 'q' * 26,
                                                 'username': 'someoneelse'}})
        self.assertEqual(0, len(list(self.store.db.execute('SELECT 1 FROM tasks'))))
        alerts = self.alerts()
        self.assertEqual(1, len(alerts))
        alert = alerts[0]
        self.assertEqual('task_not_created', alert['stage'])
        self.assertEqual('no_author_mapping', alert['problem'])
        self.assertIsNone(alert['task_id'])
        self.assertEqual(875, alert['mr_iid'])
        self.assertEqual(875, alert['payload']['iid'])
        self.assertEqual(SHA, alert['payload']['head'])
        self.assertEqual(URL, alert['payload']['web_url'])
        text = aa.render(alert, self.store)
        self.assertIn('MR !875', text)
        self.assertIn('未创建（失败发生在任务创建前）', text)
        self.assertIn('No verified MM identity', text)
        self.assertIn('python3 -m router.cli --config <config.json> --runtime <runtime> submit-mr', text)
        self.assertIn('--iid 875', text)
        self.assertIn('--head ' + SHA, text)
        self.assertNotIn('@all', text)
        self.assertNotIn('已合并进', text)
        self.assertIn('不代表 MR 已合并或未合并', text)

    def test_incomplete_notice_block_is_alerted_as_a_registration_issue(self):
        # The registry refuses an incomplete block at load; this proves the same
        # refusal at admission time is not silent either (defence in depth).
        entry = dict(registry().entry('hr'), runner_socket='/tmp/runner.sock',
                     notice={'team': TEAM, 'channel': CHANNEL, 'channel_id': CHANNEL_ID,
                             'authors': {'user001': {'user_id': 'short',
                                                     'username': 'user001'}}})
        with patch.object(et, 'stage', return_value={
                'path': '/tmp/tree', 'evidence': '/tmp/e.json',
                'changed_paths': ['hr/hr_interview_schedule/a.py']}):
            with self.assertRaises(PolicyError):
                et.submit(self.store, binding(), 'review', repo='/tmp/repo',
                          staging_root='/tmp/stage', entry=entry, authorization=grant())
        alert = self.alerts()[0]
        self.assertEqual('notice_invalid', alert['problem'])
        self.assertEqual('task_not_created', alert['stage'])

    def test_repeating_the_same_failure_keeps_one_alert(self):
        for _ in range(2):
            with self.assertRaises(PolicyError):
                self.submit(authors={'someoneelse': {'user_id': 'q' * 26,
                                                     'username': 'someoneelse'}})
        alerts = self.alerts()
        self.assertEqual(1, len(alerts))
        self.assertEqual(2, alerts[0]['occurrences'])


class NoticeDeliveryTest(Base):
    """A business notice that cannot be delivered is recorded with stage + remedy."""

    class Broken:
        def __init__(self, exc):
            self.exc = exc

        def send(self, route, text, key):
            raise self.exc

    def test_failed_notice_records_stage_task_and_retry_command(self):
        task = self.submit()
        self.notice_row(task)
        failures = cli.deliver_pending(self.store, self.Broken(RuntimeError('ai-crew failure {"http":502}')),
                                       threading.Event())
        self.assertEqual(1, len(failures))
        self.assertEqual(1, len(self.store.outbox_pending()))          # still pending
        alert = self.alerts()[0]
        self.assertEqual('business_notify', alert['stage'])
        self.assertEqual('delivery_failed', alert['problem'])
        self.assertEqual(task['id'], alert['task_id'])
        self.assertEqual(0, alert['payload']['attempt'])
        self.assertEqual('mr-merge:merged:hr-875', alert['payload']['outbox_key'])
        text = aa.render(alert, self.store)
        self.assertIn('task %s' % task['id'], text)
        self.assertIn('attempt 0', text)
        self.assertIn('--config <config.json> --runtime <runtime> notices-flush --key mr-merge:merged:hr-875', text)
        self.assertIn('审核已结束', text)

    def test_repeated_failure_does_not_repeat_the_alert(self):
        task = self.submit()
        self.notice_row(task)
        broken = self.Broken(RuntimeError('ai-crew failure {"http":502}'))
        cli.deliver_pending(self.store, broken, threading.Event())
        cli.deliver_pending(self.store, broken, threading.Event())
        alerts = self.alerts()
        self.assertEqual(1, len(alerts))
        self.assertEqual(2, alerts[0]['occurrences'])
        transport = FakeMm()
        cli.deliver_alerts(self.store, transport)
        self.assertEqual(1, len(transport.calls))                     # one page, not two
        self.assertEqual('sent', self.alerts()[0]['status'])

    def test_lost_response_is_reported_as_unconfirmed(self):
        task = self.submit()
        self.notice_row(task)
        cli.deliver_pending(self.store, self.Broken(RuntimeError('Delivery could not be verified')),
                            threading.Event())
        alert = self.alerts()[0]
        self.assertEqual('delivery_unconfirmed', alert['problem'])
        text = aa.render(alert, self.store)
        self.assertIn('回读', text)
        self.assertIn('[router-delivery:<key>]', text)

    def test_rows_without_a_business_task_never_raise_an_alert(self):
        self.store.enqueue_notice({'dm_user': 'user001'}, 'generic note', 'generic:1')
        cli.deliver_pending(self.store, self.Broken(RuntimeError('boom')), threading.Event())
        self.assertEqual([], self.alerts())


class AlertTransportTest(Base):
    """Alert delivery: fixed maintenance route, bounded backoff, no recursion."""

    def make_alert(self):
        with self.assertRaises(PolicyError):
            self.submit(authors={'someoneelse': {'user_id': 'q' * 26,
                                                 'username': 'someoneelse'}})
        return self.alerts()[0]

    def test_outage_keeps_the_alert_pending_and_recovery_delivers_once(self):
        self.make_alert()
        transport = FakeMm(fail=[RuntimeError('MM down')])
        self.assertEqual(1, len(aa.deliver(self.store, transport, now=1000)))
        row = self.alerts()[0]
        self.assertEqual('pending', row['status'])
        self.assertEqual(1, row['attempts'])
        self.assertEqual(1060, row['next_attempt_at'])
        aa.deliver(self.store, transport, now=1001)
        self.assertEqual(1, len(transport.calls))                     # not due yet
        aa.deliver(self.store, transport, now=1060)
        self.assertEqual('sent', self.alerts()[0]['status'])
        self.assertEqual(2, len(transport.calls))
        self.assertEqual(1, len(transport.posts))
        self.assertEqual(1, len(self.alerts()))                        # no new alert row
        aa.deliver(self.store, transport, now=99999)
        self.assertEqual(2, len(transport.calls))                     # sent rows never repeat

    def test_alert_send_failure_never_recurses(self):
        self.make_alert()
        transport = FakeMm(fail=[RuntimeError('MM down')] * 10)
        now = 5000
        for step in range(4):
            aa.deliver(self.store, transport, now=now)
            now = self.alerts()[0]['next_attempt_at'] or now + 60
        self.assertEqual(1, len(self.alerts()))
        self.assertEqual(4, self.alerts()[0]['attempts'])
        self.assertEqual([], self.store.outbox_pending())             # no alert-about-alert
        self.assertEqual(0, len(list(self.store.db.execute('SELECT 1 FROM tasks'))))

    def test_lost_response_on_the_alert_is_read_back_not_reposted(self):
        self.make_alert()
        transport = FakeMm(lose_response=True)
        aa.deliver(self.store, transport, now=1000)
        row = self.alerts()[0]
        self.assertEqual('pending', row['status'])
        self.assertEqual(1, len(transport.posts))                     # the first post landed
        aa.deliver(self.store, transport, now=row['next_attempt_at'])
        self.assertEqual(1, len(transport.posts))                     # read back, not reposted
        self.assertEqual('sent', self.alerts()[0]['status'])

    def test_alert_lands_in_the_maintenance_thread_and_mentions_the_operator(self):
        self.make_alert()
        transport = FakeMm()
        aa.deliver(self.store, transport, now=1000)
        self.assertEqual(1, len(transport.calls))
        args = transport.calls[0]
        self.assertEqual('say', args[0])
        self.assertEqual('--dm', args[1])
        self.assertEqual(PEER_NAME, args[2])                          # not a self-DM
        self.assertEqual('--root', args[4])
        self.assertEqual(ROOT_ID, args[5])
        body = args[3]
        self.assertTrue(body.startswith('@user001 '))
        self.assertNotIn('@all', body)
        self.assertIn('[router-delivery:' + self.alerts()[0]['dedup_key'] + ']', body)
        post = list(transport.posts.values())[0]
        self.assertEqual(DM_CHANNEL_ID, post['channel_id'])
        self.assertEqual(ROOT_ID, post['root_id'])


class NoSideEffectTest(Base):
    def test_retrying_notifications_never_reviewers_or_merges(self):
        task = self.submit()
        self.notice_row(task)
        broken = NoticeDeliveryTest.Broken(RuntimeError('ai-crew failure {"http":502}'))
        with patch.object(gm, 'advance') as advance, patch.object(gm, 'run_ops') as run_ops:
            cli.deliver_pending(self.store, broken, threading.Event())
            cli.deliver_pending(self.store, FakeMm(), threading.Event())
            cli.deliver_alerts(self.store, FakeMm())
        self.assertEqual(0, advance.call_count)
        self.assertEqual(0, run_ops.call_count)
        self.assertEqual('queued', self.store.get(task['id'])['status'])
        self.assertEqual(1, len(list(self.store.db.execute('SELECT 1 FROM tasks'))))
        self.assertIsNone(self.store.meta('mrmerge.intents:' + (task.get('source_key') or '')))


class TwoRouteTest(Base):
    def test_business_notice_and_admin_alert_keep_their_own_routes(self):
        task = self.submit()
        self.notice_row(task)
        cli.deliver_pending(self.store, NoticeDeliveryTest.Broken(RuntimeError('ai-crew failure')),
                            threading.Event())
        transport = FakeMm()
        cli.deliver_pending(self.store, transport, threading.Event())
        cli.deliver_alerts(self.store, transport)
        self.assertEqual(2, len(transport.calls))
        business, alert = transport.calls[0], transport.calls[1]
        self.assertEqual('say', business[0])
        self.assertEqual(CHANNEL, business[1])                        # business channel by name
        self.assertIn('--team', business)
        self.assertNotIn('--root', business)
        self.assertNotIn('--dm', business)
        self.assertTrue(business[2].startswith('@user001 '))
        self.assertIn('已合并进 dev', business[2])
        self.assertEqual(['say', '--dm', PEER_NAME], alert[:3])
        self.assertIn(ROOT_ID, alert)
        self.assertIn('[管理员告警]', alert[3])
        self.assertNotIn('已合并进', alert[3])


class MergeRouteMissingTest(Base):
    def intent(self, actions=('merge_mr', 'notify'), reply=None):
        return {'iid': 875, 'sha': SHA, 'target': 'dev', 'project_id': 2080,
                'mr_title': TITLE, 'web_url': URL, 'source_key': 'hr-875-x',
                'admission_version': 1, 'task_id': 'task-1', 'actions': list(actions),
                'reply': reply if reply is not None else {}}

    def test_merged_result_without_a_route_is_alerted(self):
        gm._notify(self.store, self.intent(), 'merged', '✅ MR !875 已合并进 dev')
        self.assertEqual([], self.store.outbox_pending())
        alert = self.alerts()[0]
        self.assertEqual('merge_notice', alert['stage'])
        self.assertEqual('route_missing', alert['problem'])
        text = aa.render(alert, self.store)
        self.assertIn('业务路由缺失', text)
        self.assertIn(URL, text)
        self.assertNotIn('已合并进', text)

    def test_read_only_intent_without_notify_is_not_alerted(self):
        gm._notify(self.store, self.intent(actions=('merge_mr',)), 'merged', 'no route')
        self.assertEqual([], self.alerts())


class RemedyCommandTest(Base):
    """The advice in an alert must match its stage and the rows that really exist.

    These cases read the command out of the *production* render, feed it to the
    *production* argparse, and only then execute it with a doubled transport.
    """

    def command_lines(self, text):
        return [line for line in text.splitlines()
                if line.startswith('python3 -m router.cli')]

    def only_command(self, text):
        lines = self.command_lines(text)
        self.assertEqual(1, len(lines), text)
        return lines[0]

    def argv_of(self, command):
        # Drop the interpreter prefix; everything after it is the real CLI contract.
        tokens = shlex.split(command)
        self.assertEqual(['python3', '-m', 'router.cli'], tokens[:3])
        return tokens[3:]

    def test_notice_failure_only_offers_the_exact_flush_and_never_a_resubmission(self):
        task = self.submit()
        self.notice_row(task)
        cli.deliver_pending(self.store, NoticeDeliveryTest.Broken(RuntimeError('ai-crew failure {"http":502}')),
                            threading.Event())
        text = aa.render(self.alerts()[0], self.store)
        command = self.only_command(text)
        self.assertNotIn('submit-mr', text)
        self.assertNotIn('--config <config.json> notices-flush', command)   # global flags first
        self.assertLess(command.index('--runtime <runtime>'), command.index('notices-flush'))
        self.assertIn('notices-flush --key mr-merge:merged:hr-875', command)
        self.assertIn('不重新审核、不重新合并', text)

    def test_rendered_flush_command_parses_and_touches_only_that_notice(self):
        task = self.submit()
        self.notice_row(task)
        self.store.enqueue_notice(task['reply_to'], '另一条其它任务的通知', 'mr-merge:merged:hr-9999',
                                  task['id'])
        self.store.enqueue_notice(task['reply_to'], '已发送过的通知', 'mr-merge:merged:hr-1000',
                                  task['id'])
        sent_row = [row for row in self.store.outbox_pending()
                    if row['dedup_key'] == 'mr-merge:merged:hr-1000'][0]
        self.store.outbox_sent(sent_row['id'])
        # Fail exactly the 875 row: one topic would otherwise have the later 9999
        # failure overwrite the key the single alert points at.
        row = [item for item in self.store.outbox_pending()
               if item['dedup_key'] == 'mr-merge:merged:hr-875'][0]
        aa.enqueue_notice_failure(self.store, dict(row, task_id=task['id']), task,
                                  RuntimeError('ai-crew failure {"http":502}'))
        alert = self.alerts()[0]
        self.assertEqual('mr-merge:merged:hr-875', alert['payload']['outbox_key'])
        command = self.only_command(aa.render(alert, self.store))

        parsed = cli.build_parser().parse_args(self.argv_of(command))
        self.assertEqual('notices-flush', parsed.action)
        self.assertEqual('mr-merge:merged:hr-875', parsed.key)          # exact target
        self.assertEqual('<config.json>', parsed.config)
        self.assertEqual('<runtime>', parsed.runtime)

        config = self.root / 'config.json'
        config.write_text('{}', encoding='utf-8')
        transport = FakeMm()
        with patch.object(cli, 'transport_client', lambda cfg: transport), \
                patch.object(gm, 'advance') as advance, patch.object(gm, 'run_ops') as run_ops, \
                patch.object(sys, 'argv', ['router', '--config', str(config),
                                           '--runtime', str(self.root), 'notices-flush',
                                           '--key', parsed.key]):
            cli.main()
        self.assertEqual(0, advance.call_count)
        self.assertEqual(0, run_ops.call_count)
        self.assertEqual(1, len(transport.calls))                        # exactly one send
        self.assertIn('[router-delivery:mr-merge:merged:hr-875]',
                      ' '.join(str(x) for x in transport.calls[0]))
        self.assertEqual(1, len(list(self.store.db.execute('SELECT 1 FROM tasks'))))
        pending = [row['dedup_key'] for row in self.store.outbox_pending()]
        self.assertEqual(['mr-merge:merged:hr-9999'], pending)           # others untouched
        self.assertIsNone(self.store.meta('mrmerge.intents:' + (task.get('source_key') or '')))
        self.assertEqual(1, len(self.alerts()))                          # no alert churn

    def test_flush_refuses_a_substring_or_missing_key(self):
        task = self.submit()
        self.notice_row(task)
        self.store.enqueue_notice(task['reply_to'], '另一条通知', 'mr-merge:merged:hr-9999', task['id'])
        config = self.root / 'config.json'
        config.write_text('{}', encoding='utf-8')
        transport = FakeMm()
        with patch.object(cli, 'transport_client', lambda cfg: transport):
            for argv in (['notices-flush'],
                         ['notices-flush', '--key', 'mr-merge:merged:hr-18']):   # substring of the real key
                with patch.object(sys, 'argv', ['router', '--config', str(config),
                                                '--runtime', str(self.root)] + argv):
                    with self.assertRaises((ValueError, SystemExit)):
                        cli.main()
        self.assertEqual([], transport.calls)
        self.assertEqual(2, len(self.store.outbox_pending()))

    def test_task_created_before_failure_only_resubmits(self):
        with self.assertRaises(PolicyError):
            self.submit(authors={'someoneelse': {'user_id': 'q' * 26,
                                                 'username': 'someoneelse'}})
        text = aa.render(self.alerts()[0], self.store)
        command = self.only_command(text)
        self.assertNotIn('notices-flush', text)
        parsed = cli.build_parser().parse_args(self.argv_of(command))
        self.assertEqual('submit-mr', parsed.action)
        self.assertEqual(875, parsed.iid)
        self.assertEqual(SHA, parsed.head)
        self.assertEqual(BASE, parsed.base)
        self.assertEqual(TITLE, parsed.title)
        self.assertEqual(URL, parsed.mr_url)
        self.assertEqual('<config.json>', parsed.config)
        self.assertEqual('<runtime>', parsed.runtime)

    def test_shell_metacharacters_in_the_title_are_quoted_not_stripped(self):
        hostile = "示例用户 ' ; rm -rf ~ # $HOME `id` $(whoami) | tee /tmp/x"
        with self.assertRaises(PolicyError):
            with patch.object(et, 'stage', return_value={
                    'path': '/tmp/tree', 'evidence': '/tmp/e.json',
                    'changed_paths': ['hr/hr_interview_schedule/a.py']}):
                et.submit(self.store, binding(title=hostile), 'review', repo='/tmp/repo',
                          staging_root='/tmp/stage',
                          entry=dict(registry(notice=notice_block(
                                  {'someoneelse': {'user_id': 'q' * 26,
                                                   'username': 'someoneelse'}})).entry('hr'),
                                     runner_socket='/tmp/runner.sock'),
                          authorization=grant())
        command = self.only_command(aa.render(self.alerts()[0], self.store))
        parsed = cli.build_parser().parse_args(self.argv_of(command))
        self.assertEqual(hostile, parsed.title)                          # verbatim, nothing removed
        self.assertNotIn(' ; rm', command.replace(shlex.quote(hostile), ''))  # stays inside quoting

    def test_route_missing_offers_no_invented_flush_key(self):
        gm._notify(self.store, MergeRouteMissingTest().intent(), 'merged',
                   '✅ MR !875 已合并进 dev')
        alert = self.alerts()[0]
        self.assertNotIn('outbox_key', alert['payload'])
        text = aa.render(alert, self.store)
        # The prose may name notices-flush to say it cannot be used; no executable
        # flush command may be produced (command_lines only lists runnable lines).
        self.assertEqual([], self.command_lines(text))
        self.assertNotIn('notices-flush --key', text)
        self.assertNotIn('mr-merge:blocked', text)
        self.assertIn('没有产生业务通知记录', text)
        self.assertIn('需人工处置', text)
        self.assertEqual([], self.store.outbox_pending())

    def test_already_sent_notice_is_read_back_not_resent(self):
        task = self.submit()
        self.notice_row(task)
        row = self.store.outbox_pending()[0]
        self.store.outbox_sent(row['id'])
        aa.enqueue_notice_failure(self.store, dict(row, task_id=task['id']), task,
                                  RuntimeError('late report'))
        text = aa.render(self.alerts()[-1], self.store)
        self.assertEqual([], self.command_lines(text))
        self.assertIn('已发送成功（sent=1），不要重发', text)

    def test_missing_outbox_row_is_reported_as_manual_not_flushed(self):
        task = self.submit()
        aa.enqueue_notice_failure(self.store,
                                  {'task_id': task['id'], 'dedup_key': 'mr-merge:merged:absent',
                                   'reply_to': task['reply_to']}, task, RuntimeError('boom'))
        text = aa.render(self.alerts()[-1], self.store)
        self.assertEqual([], self.command_lines(text))
        self.assertIn('outbox 中没有 key=', text)
        self.assertIn('需人工处置', text)

    def test_render_without_a_store_makes_no_claim_about_the_row(self):
        task = self.submit()
        self.notice_row(task)
        aa.enqueue_notice_failure(self.store, dict(self.store.outbox_pending()[0]), task,
                                  RuntimeError('boom'))
        text = aa.render(self.alerts()[-1])
        self.assertEqual([], self.command_lines(text))
        self.assertIn('未携带状态库', text)


class MergeUpdateAlertTest(Base):
    """r9: an edit whose post cannot be found is an edit failure, not a comment one."""

    KEY = 'report-mm:2080:916:%s' % ('d' * 12)
    ROUTE = {'channel_id': CHANNEL_ID, 'root_id': ROOT_ID}
    SHA = 'd' * 40

    def record(self):
        return {'key': self.KEY, 'text': '✅ MR !916「调整示例列」已合并进 dev',
                'route': dict(self.ROUTE), 'result': 'merged', 'task_id': None,
                'project': 2080, 'iid': 916, 'sha': self.SHA, 'post_id': None,
                'attempts': 0, 'state': 'pending', 'at': 1000}

    def queue(self, sent=True):
        row = self.store.enqueue_notice(self.ROUTE, 'verdict body', self.KEY)
        if sent:
            self.store.outbox_sent(row)
        return row

    def flush(self, now=1000, found=None, update=None):
        head = report_publish.merge_update_key(2080, 916, self.SHA)
        if self.store.meta(head) is None:
            self.store.set_meta(head, self.record())
        queue = [row for row in (self.store.meta(report_publish.MERGE_UPDATES) or [])
                 if row != head]
        queue.append(head)
        self.store.set_meta(report_publish.MERGE_UPDATES, queue)
        return report_publish.flush_merge_updates(
            self.store, update or (lambda *args, **kwargs: None),
            find=lambda route, key: found, now=now), head

    def test_the_alert_is_about_the_edit_and_never_a_comment_failure(self):
        self.queue()
        self.flush()
        alert = self.alerts()[0]
        text = aa.render(alert, self.store)
        self.assertEqual('merge_update', alert['stage'])
        self.assertEqual('merge update post not found', alert['problem'])
        self.assertIn('MM 原帖更新失败', text)
        self.assertNotIn('MR 评论发布', text)
        self.assertIn('已发送', text)                  # the outbox row proves delivery
        self.assertIn('本次原地编辑：待更新', text)
        self.assertIn(self.KEY, text)                  # 原键
        self.assertIn(CHANNEL_ID, text)                # 频道
        self.assertIn('root ' + ROOT_ID, text)         # 线程
        self.assertIn('post ID：未知', text)           # unknown is stated, not guessed
        self.assertIn('下次重试', text)
        self.assertIn('实际故障', text)
        self.assertNotIn('notices-flush', text)        # nothing to flush
        self.assertNotIn('补登记', text)               # not a registration problem
        self.assertNotIn('无 outbox key', text)        # the notice does have one
        self.assertIn('不需要重发结果帖', text)
        self.assertIn('不要新发第二条结果帖', text)

    def test_an_unsent_result_is_stated_as_not_yet_sent(self):
        self.queue(sent=False)
        self.flush()
        text = aa.render(self.alerts()[0], self.store)
        self.assertIn('尚未发送', text)
        self.assertIn('sent=0', text)
        self.assertNotIn('已发送（', text)

    def test_a_missing_outbox_row_is_not_read_as_never_sent(self):
        self.flush()
        text = aa.render(self.alerts()[0], self.store)
        self.assertIn('outbox 中查不到该键', text)
        self.assertIn('不代表要重发', text)

    def test_the_alert_reaches_the_maintenance_thread_once_and_mentions_the_operator(self):
        self.queue()
        self.flush()
        transport = FakeMm()
        aa.deliver(self.store, transport, now=2000)
        self.assertEqual(1, len(transport.calls))
        args = transport.calls[0]
        self.assertEqual(['say', '--dm', PEER_NAME], args[:3])
        self.assertEqual(ROOT_ID, args[args.index('--root') + 1])
        self.assertTrue(args[3].startswith('@user001 '))
        self.assertIn('[router-delivery:' + self.alerts()[0]['dedup_key'] + ']', args[3])
        self.assertIn('MM 原帖更新失败', args[3])
        post = list(transport.posts.values())[0]
        self.assertEqual(DM_CHANNEL_ID, post['channel_id'])
        self.assertEqual(ROOT_ID, post['root_id'])
        aa.deliver(self.store, transport, now=9999)
        self.assertEqual(1, len(transport.calls))      # a sent alert never repeats

    def test_repeats_keep_one_alert_and_the_edit_settles_on_the_same_post(self):
        self.queue()
        self.flush(now=1000)
        self.flush(now=1040)
        self.assertEqual(1, len(self.alerts()))
        self.assertEqual(2, self.alerts()[0]['occurrences'])
        applied = []

        def update(post_id, text, key, route=None):
            applied.append((post_id, key))
            return {'id': post_id, 'message': text}

        head = report_publish.merge_update_key(2080, 916, self.SHA)
        record = self.store.meta(head)
        self.flush(now=int(record['next_at']) + 1,
                   found={'id': 'p9', 'channel_id': CHANNEL_ID, 'root_id': ROOT_ID},
                   update=update)
        record = self.store.meta(head)
        self.assertEqual('updated', record['state'])
        self.assertEqual('p9', str(record['post_id']))
        self.assertEqual([('p9', self.KEY)], applied)
        self.assertEqual([], self.store.meta(report_publish.MERGE_UPDATES))
        self.assertEqual(1, len(self.alerts()))

if __name__ == '__main__':
    unittest.main()
