"""HR business-notice author mapping: explicit priority, exact domain match,
persistent reuse/conflict guards, bounded retry/recovery, concurrency and dedup.

Everything runs offline: GitLab is a plain dict reader, Mattermost is a small
in-memory double, and the real Store/deliver_pending code is exercised directly.
"""
import copy
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import unquote

from router import cli
from router.bug_clients import RemoteError
from router.store import Store

SHA = 'dddddddddddddddddddddddddddddddddddddddd'
BASE = 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
TITLE = 'hr/hr_interview_schedule: 示例表格对齐'
URL = 'http://gitlab.example.invalid/example/demo-apps/-/merge_requests/959'
TEAM = 'demo-team'
TEAM_ID = 'b97fbcb34e473deb95274a2fc1'
CHANNEL = 'demo-review-progress'
CHANNEL_ID = '132fba778a49b66686bad62e8a'
AUTHOR = 'demo_user'
AUTHOR_ID = 328
MM_ID = '0f2586294f815660bffe48cf9a'
MM_EMAIL = 'demo_user@example.invalid'
KEY = 'report-mm:2080:959:dddddddddddd'
TEXT = ('🛑 MR !959「' + TITLE + '」评审未通过，未合并\n'
        '被审 head：' + SHA + '\n'
        '结论：BLOCKED（评审未通过，未合并）\n'
        '问题 0 项：\n未列出可归属事项（详见完整报告）\n'
        '完整报告（本 MR 评论）：' + URL + '#note_12345\n'
        '评论作者：user001｜task 11111111111111111111111111111111｜attempt 1')
OLD_BLOCK = 'Author mapping missing; maintenance alert registered, business notice suppressed'


def config(notice_authors=None):
    return {
        'gitlab_ops': {'enabled': True, 'gitlab_url': 'https://gitlab.example.invalid'},
        'project_registry': {'projects': {'hr': {
            'notice': {'team': TEAM, 'team_id': TEAM_ID, 'channel': CHANNEL,
                       'channel_id': CHANNEL_ID, 'channel_display': '示例项目进展',
                       'authors': notice_authors if notice_authors is not None else {
                           'user001': {'user_id': '55de4c4070d52884fa85c0e7d1',
                                       'username': 'user001'}}}}}},
    }


def mm_user(user_id=MM_ID, username=AUTHOR, email=MM_EMAIL, **over):
    value = {'id': user_id, 'username': username, 'email': email,
             'delete_at': 0, 'roles': 'system_user'}
    value.update(over)
    return value


def live_mr(author=AUTHOR, author_id=AUTHOR_ID, state='active', project_id=2080,
            iid=959, **over):
    value = {'project_id': project_id, 'iid': iid, 'state': 'opened', 'sha': SHA,
             'web_url': URL,
             'author': {'id': author_id, 'username': author, 'name': author,
                        'state': state}}
    value.update(over)
    return value


class FakeMm:
    """Mattermost double for exact username lookup, member check and send markers."""

    def __init__(self, users=None, members=None, posts=None, lose_response=0,
                 delay=0.0):
        users = users if users is not None else [mm_user()]
        self.by_name = {u['username']: dict(u) for u in users}
        self.by_id = {u['id']: dict(u) for u in users}
        self.members = members if members is not None else {
            (CHANNEL_ID, MM_ID): {'channel_id': CHANNEL_ID, 'user_id': MM_ID,
                                  'roles': 'channel_user'}}
        self.posts = posts if posts is not None else {}
        self.calls = []
        self.lose_response = lose_response
        self.delay = delay
        self.fail_username = None
        self.fail_member = None

    def get(self, path):
        if path.startswith('/users/username/'):
            name = unquote(path.split('/users/username/', 1)[1])
            if self.fail_username:
                raise RuntimeError('ai-crew failure {"http": %d}' % self.fail_username)
            user = self.by_name.get(name)
            if user is None:
                raise RuntimeError('ai-crew failure {"http": 404, "data": {"message": "missing"}}')
            return dict(user)
        if path.startswith('/users/'):
            user_id = unquote(path.split('/users/', 1)[1])
            user = self.by_id.get(user_id)
            if user is None:
                raise RuntimeError('ai-crew failure {"http": 404, "data": {"message": "missing"}}')
            return dict(user)
        if path.startswith('/channels/') and '/members/' in path:
            parts = path.split('/')
            channel_id, user_id = parts[2], parts[4]
            if self.fail_member:
                raise RuntimeError('ai-crew failure {"http": %d}' % self.fail_member)
            member = self.members.get((channel_id, user_id))
            if member is None:
                raise RuntimeError('ai-crew failure {"http": 404, "data": {"message": "No channel member"}}')
            return dict(member)
        if path.startswith('/channels/'):
            channel_id = path.split('/')[2]
            return {'id': channel_id, 'name': CHANNEL, 'type': 'O'}
        raise RuntimeError('unexpected GET ' + path)

    def send(self, route, text, key):
        self.calls.append({'route': dict(route), 'text': text, 'key': key})
        if self.delay:
            time.sleep(self.delay)
        marker = '[router-delivery:%s]' % key
        root = str(route.get('root_id') or '')
        for post in self.posts.values():
            same = (post.get('root_id', '') == root) if root else not post.get('root_id')
            if (post.get('channel_id') == route.get('channel_id') and same
                    and post.get('message', '').endswith(marker)):
                return dict(post)
        pid = 'p%d' % (len(self.posts) + 1)
        body = text + '\n\n' + marker
        if route.get('mention_id'):
            body = '@' + str(route.get('mention_username') or '') + ' ' + body
        self.posts[pid] = {'id': pid, 'user_id': 'bot', 'channel_id': route.get('channel_id'),
                           'root_id': root, 'create_at': 1_700_000_000_000,
                           'message': body, 'delete_at': 0}
        if self.lose_response:
            self.lose_response -= 1
            raise RuntimeError('Delivery could not be verified')
        return dict(self.posts[pid])


class GitLabReader:
    def __init__(self, mr=None, error=None):
        self.value = mr if mr is not None else live_mr()
        self.error = error
        self.calls = []

    def __call__(self, iid):
        self.calls.append(int(iid))
        if self.error:
            raise self.error
        return copy.deepcopy(self.value)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'router.sqlite3')
        self.addCleanup(self.store.close)
        self.store.set_meta('harness.state_version', 1)
        self._seq = 0

    def task(self, *, author=AUTHOR, iid=959, mapping='missing', route_flags=True,
             explicit_authors=None, snapshot_authors=None, empty_recipient=False):
        self._seq += 1
        grant = {'version': 1, 'project_id': 2080, 'iid': iid, 'target': 'dev',
                 'head': SHA, 'author': author, 'actions': ['merge_mr', 'notify'],
                 'notify': {'dm_user': author, 'user_id': '', 'channel_id': CHANNEL_ID,
                            'root_id': ''},
                 'basis': 'derived: registered business channel + approved standing policy'}
        if mapping:
            grant['mapping'] = mapping
        route = {'channel_id': CHANNEL_ID, 'team': TEAM, 'mr_iid': iid,
                 'final_only': True, 'allow_questions': True}
        if route_flags:
            route.update(unmapped_author=True, unmapped_author_name=author)
        notice = {'team': TEAM, 'team_id': TEAM_ID, 'channel': CHANNEL,
                  'channel_id': CHANNEL_ID, 'channel_display': '示例项目进展',
                  'authors': snapshot_authors if snapshot_authors is not None else {
                      'user001': {'user_id': '55de4c4070d52884fa85c0e7d1',
                                  'username': 'user001'}}}
        snapshot = {
            'id': 'hr', 'path': str(self.root),
            'policy': {'version': 1, 'actions': ['merge_mr', 'notify'], 'paused': False},
            'mr_review': {'project_id': 2080, 'iid': iid, 'head': SHA, 'base': BASE,
                          'target': 'dev', 'mr_title': TITLE, 'web_url': URL},
            'business_authorization': grant,
            'business_notice': notice if explicit_authors is None else dict(
                notice, authors=explicit_authors),
            'mr_route': dict(route),
        }
        return self.store.submit_snapshot(
            'hr', 'review', snapshot,
            source_key='gitlab-mr:h:2080:%s:%s:%s' % (iid, SHA, self._seq),
            reply_to=route)

    def notice(self, task, key=KEY):
        return self.store.enqueue_notice(task['reply_to'], TEXT, key, task['id'])

    def reset_store(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'router.sqlite3')
        self.addCleanup(self.store.close)
        self.store.set_meta('harness.state_version', 1)
        self._seq = 0

    def deliver(self, mm, reader=None, now=None, config_value=None):
        self.store.author_gitlab_reader = reader or GitLabReader()
        return cli.deliver_pending(self.store, mm, threading.Event(),
                                   config=config_value if config_value is not None else config(),
                                   now=now)

    def mapping(self, instance='gitlab.example.invalid', project_id=2080, author_id=AUTHOR_ID):
        return self.store.meta('notice.author_map:%s:%s:%s' % (instance, project_id, author_id))

    def alerts(self):
        return self.store.admin_alerts()


class FirstIdentificationTests(Base):
    def test_first_identification_registers_instance_project_author_and_mentions_author(self):
        task = self.task()
        row_id = self.notice(task)
        self.store.set_meta('outbox_blocked:%d' % row_id, OLD_BLOCK)
        mm = FakeMm()
        failures = self.deliver(mm)
        self.assertEqual([], failures)
        self.assertEqual(1, len(mm.posts))
        call = mm.calls[0]
        route = call['route']
        self.assertEqual(CHANNEL_ID, route['channel_id'])
        self.assertEqual(TEAM, route['team'])
        self.assertEqual(MM_ID, route['mention_id'])
        self.assertEqual(AUTHOR, route['mention_username'])
        self.assertNotIn('unmapped_author', route)
        self.assertNotIn('root_id', route)
        self.assertNotEqual('55de4c4070d52884fa85c0e7d1', route['mention_id'])
        text = list(mm.posts.values())[0]['message']
        self.assertTrue(text.startswith('@' + AUTHOR + ' '))
        self.assertIn(TITLE, text)
        self.assertIn(SHA, text)
        self.assertIn('#note_12345', text)
        self.assertIn('[router-delivery:%s]' % KEY, text)
        self.assertEqual(1, self.store.outbox_by_key(KEY)['sent'])
        self.assertIsNone(self.store.meta('outbox_blocked:%d' % row_id))
        record = self.mapping()
        self.assertEqual('auto:gitlab-username-exact', record['source'])
        self.assertEqual(AUTHOR_ID, record['author_id'])
        self.assertEqual(AUTHOR, record['gitlab_username'])
        self.assertEqual(MM_ID, record['mm_user_id'])
        self.assertEqual(MM_EMAIL, record['mm_email'])
        self.assertEqual(CHANNEL_ID, record['channel_id'])
        self.assertEqual(1, record['verified_count'])
        resolution = self.store.meta('notice.author_resolution:%d' % row_id)
        self.assertEqual('auto:gitlab-username-exact', resolution['source'])
        self.assertEqual(MM_ID, resolution['mm_user_id'])
        self.assertEqual(0, len(self.alerts()))

    def test_old_snapshot_with_empty_recipient_is_resolved_without_unmapped_flags(self):
        task = self.task(mapping=None, route_flags=False)
        self.notice(task)
        mm = FakeMm()
        self.assertEqual([], self.deliver(mm))
        self.assertEqual(1, len(mm.posts))
        self.assertEqual(MM_ID, mm.calls[0]['route']['mention_id'])

    def test_explicit_registration_wins_and_is_never_overwritten(self):
        explicit_user = '9976d549a25115dab4e36d0c1f'
        task = self.task(explicit_authors={AUTHOR: {'user_id': explicit_user,
                                                    'username': AUTHOR}})
        self.notice(task)
        mm = FakeMm(users=[mm_user(user_id=explicit_user)])
        mm.members[(CHANNEL_ID, explicit_user)] = {
            'channel_id': CHANNEL_ID, 'user_id': explicit_user, 'roles': 'channel_user'}
        reader = GitLabReader(error=RuntimeError('GitLab must not be read for explicit mapping'))
        failures = self.deliver(mm, reader=reader, config_value=config({
            AUTHOR: {'user_id': explicit_user, 'username': AUTHOR}}))
        self.assertEqual([], failures)
        self.assertEqual([], reader.calls)
        self.assertEqual(1, len(mm.posts))
        self.assertEqual(explicit_user, mm.calls[0]['route']['mention_id'])
        self.assertIsNone(self.mapping())
        resolution = self.store.meta('notice.author_resolution:1')
        self.assertEqual('explicit:registered_notice', resolution['source'])

    def test_legacy_old_block_without_retry_metadata_resumes_once(self):
        task = self.task()
        row_id = self.notice(task)
        self.store.set_meta('outbox_blocked:%d' % row_id, OLD_BLOCK)
        mm = FakeMm()
        self.deliver(mm, now=1000)
        self.assertEqual(1, len(mm.posts))
        self.assertEqual(1, self.store.outbox_by_key(KEY)['sent'])
        self.deliver(mm, now=1000)
        self.assertEqual(1, len(mm.posts))


class ReuseAndGuardTests(Base):
    def test_persistent_mapping_is_reused_and_revalidated_on_later_notice(self):
        first = self.task()
        self.notice(first, key='report-mm:2080:959:first')
        mm = FakeMm()
        self.deliver(mm, now=1000)
        self.assertEqual(1, len(mm.posts))
        second = self.task()
        self.notice(second, key='report-mm:2080:959:second')
        self.deliver(mm, now=1010)
        self.assertEqual(2, len(mm.posts))
        self.assertEqual(1, len(self.store.meta_prefix('notice.author_map:')))
        record = self.mapping()
        self.assertEqual(2, record['verified_count'])
        self.assertEqual(1000, record['registered_at'])
        self.assertEqual(1010, record['verified_at'])

    def test_gitlab_rename_is_a_conflict_and_never_posts(self):
        task = self.task()
        self.notice(task)
        mm = FakeMm()
        self.deliver(mm, now=1000)
        record_before = self.mapping()
        second = self.task(author=AUTHOR, iid=960)
        # Same stable author id but GitLab now reports another username; the task
        # grant still authorises the old username, so this is a conflict.
        self.notice(second, key='report-mm:2080:960:renamed')
        reader = GitLabReader(mr=live_mr(author='gw_renamed', author_id=AUTHOR_ID, iid=960))
        failures = self.deliver(mm, reader=reader, now=2000)
        self.assertEqual([], failures)
        self.assertEqual(1, len(mm.posts))
        block = self.store.meta('outbox_blocked:2')
        self.assertTrue(block.startswith('Author mapping conflict'))
        self.assertIn('differs from authorized author', block)
        self.assertEqual(record_before, self.mapping())
        alert = self.alerts()[0]
        self.assertEqual('no_author_mapping', alert['problem'])

    def test_mm_deactivated_or_bot_or_email_mismatch_is_refused(self):
        for over, fragment in (
                ({'delete_at': 99}, 'deactivated'),
                ({'is_bot': True}, 'bot'),
                ({'email': 'someoneelse@example.invalid'}, 'domain account'),
                ({'roles': 'system_bot'}, 'bot role')):
            with self.subTest(over=over):
                self.reset_store()
                task = self.task()
                self.notice(task)
                mm = FakeMm(users=[mm_user(**over)])
                self.deliver(mm, now=1000)
                self.assertEqual(0, len(mm.posts))
                block = self.store.meta('outbox_blocked:1')
                self.assertTrue(block.startswith('Author mapping invalid'), block)
                self.assertIn(fragment, block)
                self.assertIsNone(self.mapping())
                self.assertEqual(1, len(self.alerts()))
                self.assertEqual('no_author_mapping', self.alerts()[0]['problem'])

    def test_non_member_is_refused_and_resumes_after_joining_channel(self):
        task = self.task()
        row_id = self.notice(task)
        mm = FakeMm(members={})
        self.deliver(mm, now=1000)
        self.assertEqual(0, len(mm.posts))
        block = self.store.meta('outbox_blocked:%d' % row_id)
        self.assertIn('not a member of channel', block)
        self.assertTrue(block.startswith('Author mapping invalid'))
        self.assertEqual(1, len(self.alerts()))
        # Still blocked before next_at; no extra membership read.
        reads = len(mm.calls)
        self.deliver(mm, now=1001)
        self.assertEqual(reads, len(mm.calls))
        # Joining the channel makes the next scheduled retry deliver once.
        mm.members[(CHANNEL_ID, MM_ID)] = {
            'channel_id': CHANNEL_ID, 'user_id': MM_ID, 'roles': 'channel_user'}
        self.deliver(mm, now=1060)
        self.assertEqual(1, len(mm.posts))
        self.assertEqual(1, self.store.outbox_by_key(KEY)['sent'])
        self.assertEqual(1, len(self.alerts()))

    def test_conflict_with_another_explicit_or_auto_binding_is_refused(self):
        task = self.task()
        self.notice(task, key='report-mm:2080:959:explicit-conflict')
        # Another author is explicitly bound to the same Mattermost identity.
        cfg = config({'other': {'user_id': MM_ID, 'username': AUTHOR}})
        mm = FakeMm()
        self.deliver(mm, reader=GitLabReader(), config_value=cfg, now=1000)
        self.assertEqual(0, len(mm.posts))
        block = self.store.meta('outbox_blocked:1')
        self.assertTrue(block.startswith('Author mapping conflict'), block)
        self.assertIn('explicitly bound to author other', block)
        # Another author id already auto-mapped to the same MM identity.
        self.store.set_meta('notice.author_map:gitlab.example.invalid:2080:999', {
            'version': 1, 'instance': 'gitlab.example.invalid', 'project_id': 2080,
            'author_id': 999, 'gitlab_username': 'old_author',
            'mm_user_id': MM_ID, 'mm_username': AUTHOR, 'channel_id': CHANNEL_ID,
            'source': 'auto:gitlab-username-exact'})
        self.store.set_meta('outbox_blocked:1', None)
        self.store.set_meta('notice.author_retry:1', None)
        self.deliver(mm, reader=GitLabReader(), config_value=config(), now=2000)
        self.assertEqual(0, len(mm.posts))
        block = self.store.meta('outbox_blocked:1')
        self.assertIn('already mapped to author old_author', block)

    def test_explicit_mapping_is_never_overwritten_by_auto_record(self):
        task = self.task()
        row_id = self.notice(task)
        self.deliver(FakeMm(), now=1000)
        self.assertEqual(AUTHOR_ID, self.mapping()['author_id'])
        # Manual registration added later with a different verified MM id wins,
        # while the auto record is left untouched.
        explicit_user = 'c9ca6164dd79234f6dd1807520'
        cfg = config({AUTHOR: {'user_id': explicit_user, 'username': AUTHOR}})
        mm = FakeMm(users=[mm_user(user_id=explicit_user)])
        mm.members[(CHANNEL_ID, explicit_user)] = {
            'channel_id': CHANNEL_ID, 'user_id': explicit_user, 'roles': 'channel_user'}
        self.store.set_meta('outbox_blocked:%d' % row_id, None)
        self.store.outbox_sent(row_id)  # already delivered row; nothing to resend
        second = self.task()
        self.notice(second, key='report-mm:2080:959:explicit-later')
        self.deliver(mm, config_value=cfg, now=2000)
        self.assertEqual(1, len(mm.posts))
        self.assertEqual(explicit_user, mm.calls[0]['route']['mention_id'])
        self.assertEqual(MM_ID, self.mapping()['mm_user_id'])
        self.assertEqual('explicit:registered_notice',
                         self.store.meta('notice.author_resolution:2')['source'])

    def test_explicit_conflict_with_auto_record_is_refused_without_modification(self):
        self.store.set_meta('notice.author_map:gitlab.example.invalid:2080:999', {
            'version': 1, 'instance': 'gitlab.example.invalid', 'project_id': 2080,
            'author_id': 999, 'gitlab_username': 'other_author',
            'mm_user_id': MM_ID, 'mm_username': AUTHOR, 'channel_id': CHANNEL_ID,
            'source': 'auto:gitlab-username-exact'})
        before = self.mapping(author_id=999)
        task = self.task(explicit_authors={AUTHOR: {'user_id': MM_ID, 'username': AUTHOR}})
        self.notice(task)
        mm = FakeMm()
        self.deliver(mm, config_value=config({AUTHOR: {'user_id': MM_ID,
                                                       'username': AUTHOR}}), now=1000)
        self.assertEqual(0, len(mm.posts))
        block = self.store.meta('outbox_blocked:1')
        self.assertTrue(block.startswith('Author mapping conflict'), block)
        self.assertEqual(before, self.mapping(author_id=999))


class RetryAndRecoveryTests(Base):
    def test_transient_lookup_failure_backs_off_and_recovers_after_threshold_alert(self):
        task = self.task()
        row_id = self.notice(task)
        reader = GitLabReader(error=RemoteError(502))
        mm = FakeMm()
        self.store.author_gitlab_reader = reader
        # attempt 1 at 1000: transient, no alert yet, next_at=1020
        cli.deliver_pending(self.store, mm, threading.Event(), config=config(), now=1000)
        self.assertEqual(0, len(mm.posts))
        block = self.store.meta('outbox_blocked:%d' % row_id)
        self.assertTrue(block.startswith('Author mapping failed'), block)
        retry = self.store.meta('notice.author_retry:%d' % row_id)
        self.assertEqual(1, retry['attempts'])
        self.assertEqual(1020, retry['next_at'])
        self.assertEqual(1, len(reader.calls))
        self.assertEqual(0, len(self.alerts()))
        # before next_at: skipped without a new GitLab read
        cli.deliver_pending(self.store, mm, threading.Event(), config=config(), now=1005)
        self.assertEqual(1, len(reader.calls))
        # attempts 2 and 3 fail; the third enqueues one deduplicated alert
        cli.deliver_pending(self.store, mm, threading.Event(), config=config(), now=1020)
        self.assertEqual(2, self.store.meta('notice.author_retry:%d' % row_id)['attempts'])
        self.assertEqual(0, len(self.alerts()))
        cli.deliver_pending(self.store, mm, threading.Event(), config=config(), now=1060)
        self.assertEqual(3, self.store.meta('notice.author_retry:%d' % row_id)['attempts'])
        alerts = self.alerts()
        self.assertEqual(1, len(alerts))
        self.assertEqual('no_author_mapping', alerts[0]['problem'])
        self.assertTrue(alerts[0]['last_error'].startswith('Author mapping failed'))
        # recovery at the next scheduled time delivers exactly once and clears state
        self.store.author_gitlab_reader = GitLabReader()
        cli.deliver_pending(self.store, mm, threading.Event(), config=config(), now=1140)
        self.assertEqual(1, len(mm.posts))
        self.assertEqual(1, self.store.outbox_by_key(KEY)['sent'])
        self.assertIsNone(self.store.meta('outbox_blocked:%d' % row_id))
        self.assertIsNone(self.store.meta('notice.author_retry:%d' % row_id))
        self.assertEqual(1, len(self.alerts()))

    def test_transient_mm_error_is_retried_without_posting(self):
        task = self.task()
        self.notice(task)
        mm = FakeMm()
        mm.fail_username = 500
        self.deliver(mm, now=1000)
        self.assertEqual(0, len(mm.posts))
        block = self.store.meta('outbox_blocked:1')
        self.assertTrue(block.startswith('Author mapping failed'), block)
        mm.fail_username = None
        self.deliver(mm, now=1060)
        self.assertEqual(1, len(mm.posts))

    def test_explicit_registration_repair_resumes_without_waiting_for_auto_match(self):
        task = self.task()
        row_id = self.notice(task)
        mm = FakeMm(members={})              # auto match refuses: not a member
        self.deliver(mm, now=1000)
        self.assertEqual(0, len(mm.posts))
        self.assertEqual(1, len(self.alerts()))
        # Operator registers an explicit verified identity; the next attempt uses it.
        explicit_user = '5c637d48cd349889246bc9f73f'
        mm2 = FakeMm(users=[mm_user(user_id=explicit_user)])
        mm2.members[(CHANNEL_ID, explicit_user)] = {
            'channel_id': CHANNEL_ID, 'user_id': explicit_user, 'roles': 'channel_user'}
        cfg = config({AUTHOR: {'user_id': explicit_user, 'username': AUTHOR}})
        reader = GitLabReader(error=RuntimeError('must not be needed for explicit mapping'))
        self.deliver(mm2, reader=reader, config_value=cfg, now=1060)
        self.assertEqual(1, len(mm2.posts))
        self.assertEqual([], reader.calls)
        self.assertEqual(explicit_user, mm2.calls[0]['route']['mention_id'])
        self.assertEqual(1, self.store.outbox_by_key(KEY)['sent'])
        self.assertIsNone(self.store.meta('outbox_blocked:%d' % row_id))


class ConcurrencyAndDedupTests(Base):
    def test_concurrent_delivery_and_registration_posts_once_and_verifies_once(self):
        task = self.task()
        self.notice(task)
        mm = FakeMm(delay=0.2)
        self.store.author_gitlab_reader = GitLabReader()
        barrier = threading.Barrier(2)
        results, errors = [], []

        def run():
            try:
                barrier.wait(timeout=5)
                results.append(cli.deliver_pending(self.store, mm, threading.Event(),
                                                   config=config(), now=1000))
            except Exception as exc:              # noqa: BLE001 - reported below
                errors.append(exc)

        workers = [threading.Thread(target=run) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
        self.assertEqual([], errors)
        self.assertEqual(1, len(mm.posts))
        record = self.mapping()
        self.assertEqual(1, record['verified_count'])
        self.assertEqual(1, self.store.outbox_by_key(KEY)['sent'])

    def test_lost_send_response_is_read_back_and_restart_does_not_repost(self):
        task = self.task()
        self.notice(task)
        mm = FakeMm(lose_response=1)
        failures = self.deliver(mm, now=1000)
        self.assertEqual(1, len(failures))
        self.assertEqual(1, len(mm.posts))
        self.assertEqual(0, self.store.outbox_by_key(KEY)['sent'])
        # Restart: a fresh Store over the same database and a fresh transport that
        # sees the post already carrying the delivery marker.
        db = self.store.db
        path = self.root / 'router.sqlite3'
        self.store.close()
        self.store = Store(path)
        self.store.set_meta('harness.state_version', 1)
        mm2 = FakeMm(posts=mm.posts)
        reader = GitLabReader()
        self.store.author_gitlab_reader = reader
        cli.deliver_pending(self.store, mm2, threading.Event(), config=config(), now=1010)
        self.assertEqual(1, len(mm2.posts))                  # no second post
        self.assertEqual(1, self.store.outbox_by_key(KEY)['sent'])
        self.assertEqual(2, self.mapping()['verified_count'])
        # A later cycle does nothing because the row is already sent.
        cli.deliver_pending(self.store, mm2, threading.Event(), config=config(), now=1020)
        self.assertEqual(1, len(mm2.posts))
        self.assertEqual(1, len(mm2.calls))
        _ = db

    def test_non_mapping_block_and_other_rows_are_not_replayed(self):
        task = self.task()
        row_id = self.notice(task)
        other_text = 'held at phase 6 load: pre-repair notice, not delivered'
        self.store.set_meta('outbox_blocked:%d' % row_id, other_text)
        mm = FakeMm()
        reader = GitLabReader()
        self.deliver(mm, reader=reader)
        self.assertEqual(0, len(mm.posts))
        self.assertEqual([], reader.calls)
        self.assertEqual(other_text, self.store.meta('outbox_blocked:%d' % row_id))
        self.assertIsNone(self.mapping())

    def test_task_without_business_grant_keeps_legacy_block_and_never_auto_maps(self):
        task = self.task()
        # Remove the task-scoped grant the way a pre-business/legacy snapshot has none.
        with self.store.transaction():
            snapshot = dict(self.store.get(task['id'])['project'])
            snapshot.pop('business_authorization', None)
            self.store.db.execute('UPDATE tasks SET project=? WHERE id=?',
                                  (__import__('json').dumps(snapshot), task['id']))
            self.store.db.execute('UPDATE outbox SET sent=1')
        row_id = self.store.enqueue_notice(task['reply_to'], TEXT,
                                           'task:legacy:attempt:1', task['id'])
        self.store.set_meta('outbox_blocked:%d' % row_id, OLD_BLOCK)
        mm = FakeMm()
        reader = GitLabReader()
        self.store.author_gitlab_reader = reader
        cli.deliver_pending(self.store, mm, threading.Event(), config=config())
        self.assertEqual(0, len(mm.posts))
        self.assertEqual([], reader.calls)
        self.assertEqual(OLD_BLOCK, self.store.meta('outbox_blocked:%d' % row_id))


if __name__ == '__main__':
    unittest.main()
