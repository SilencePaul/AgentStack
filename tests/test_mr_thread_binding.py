"""One MR, one root post: the thread is bound to (project, iid) and survives restarts.

The historical failure this pins down: every HR result for one MR was filed as a
reply under the app team's default thread - the close-out post of a different MR
(!1397) - because delivery inherited ``reply_to.root_id``. Here the first result
of an MR opens its own root post on the channel timeline, the binding is stored,
later results reply inside it, and neither a title, an author nor the channel's
default thread can move a result into another MR's conversation.
"""
import json
import tempfile
import threading
import unittest
from pathlib import Path

from router import cli
from router import mm
from router.store import Store

SHA_A = 'a' * 40
SHA_B = 'b' * 40
CHANNEL = '132fba778a49b66686bad62e8a'
LEGACY = '9006ddeb0c4fa30c57270bf7df'      # !1397's close-out root
AUTHOR = '55de4c4070d52884fa85c0e7d1'


class FakeMm:
    """Records deliveries and answers like the transport, marker search included."""

    def __init__(self, lose=0):
        self.calls = []
        self.posts = {}
        self.lose = lose

    def send(self, route, text, key):
        self.calls.append({'route': dict(route), 'text': text, 'key': key})
        marker = '[router-delivery:%s]' % key
        root = str(route.get('root_id') or '')
        for post in self.posts.values():
            same = (post['root_id'] == root or post['id'] == root) if root else not post['root_id']
            if same and post['message'].endswith(marker):
                return dict(post)
        pid = 'p%d' % (len(self.posts) + 1)
        self.posts[pid] = {'id': pid, 'root_id': root,
                           'message': str(text) + '\n\n' + marker}
        if self.lose:
            # The post was made; the answer was lost. The next attempt reads it
            # back instead of creating a second root.
            self.lose -= 1
            raise RuntimeError('Delivery could not be verified')
        return dict(self.posts[pid])


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'repo').mkdir()
        self.db = self.root / 'state.db'
        self.store = Store(self.db)
        self.addCleanup(self.store.close)
        self.store.add_project('hr', self.root / 'repo')

    def task(self, iid=936, head=SHA_A, project_id=2080, source=None, spec=True,
             root_id=LEGACY):
        reply = {'channel_id': CHANNEL, 'mr_iid': iid, 'mention_id': AUTHOR}
        if root_id:
            reply['root_id'] = root_id
        task = self.store.submit(
            'hr', 'review',
            source_key=source or 'gitlab-mr:h:%s:%s:%s' % (project_id, iid, head),
            reply_to=reply)
        if spec:
            with self.store.transaction():
                project = dict(self.store.get(task['id'])['project'])
                project.update(review_only=True,
                               mr_review=dict(iid=iid, head=head, target='dev',
                                              project_id=project_id,
                                              mr_title='hr/hr_interview_schedule: x'))
                self.store.db.execute('UPDATE tasks SET project=? WHERE id=?',
                                      (json.dumps(project), task['id']))
        return self.store.get(task['id'])

    def deliver(self, client):
        return cli.deliver_pending(self.store, client, threading.Event())

    def binding(self, iid=936, project_id=2080):
        return self.store.mr_thread(project_id, iid)


class RootPerMrTests(_Base):
    def test_the_first_result_opens_the_mrs_own_root(self):
        client = FakeMm()
        task = self.task()
        self.store.finish(task['id'], 'timed_out', 'team execution timeout', [])
        self.assertEqual([], self.deliver(client))
        route = client.calls[0]['route']
        self.assertEqual(CHANNEL, route['channel_id'])
        self.assertNotIn('root_id', route)
        self.assertEqual(AUTHOR, route['mention_id'])
        bound = self.binding()
        self.assertEqual('p1', bound['root_id'])
        self.assertEqual(CHANNEL, bound['channel_id'])
        self.assertNotEqual(LEGACY, bound['root_id'])

    def test_every_later_result_replies_inside_that_root(self):
        client = FakeMm()
        first = self.task(head=SHA_A)
        self.store.finish(first['id'], 'timed_out', 'team execution timeout', [])
        second = self.task(head=SHA_B, source='gitlab-mr:h:2080:936:' + SHA_B)
        self.store.finish(second['id'], 'timed_out', 'team execution timeout', [])
        self.assertEqual([], self.deliver(client))
        self.assertEqual(2, len(client.calls))
        self.assertNotIn('root_id', client.calls[0]['route'])
        self.assertEqual('p1', client.calls[1]['route']['root_id'])

    def test_a_second_mr_never_inherits_a_thread_or_the_default_root(self):
        client = FakeMm()
        for iid, head in ((936, SHA_A), (1937, SHA_B)):
            task = self.task(iid=iid, head=head,
                             source='gitlab-mr:h:2080:%d:%s' % (iid, head))
            self.store.finish(task['id'], 'timed_out', 'team execution timeout', [])
        self.assertEqual([], self.deliver(client))
        roots = [call['route'].get('root_id') for call in client.calls]
        self.assertEqual([None, None], roots)
        self.assertNotIn(LEGACY, roots)
        self.assertEqual('p1', self.binding(936)['root_id'])
        self.assertEqual('p2', self.binding(1937)['root_id'])

    def test_the_binding_is_scoped_to_the_gitlab_project(self):
        client = FakeMm()
        # Same iid in two GitLab projects, different heads so each result is its
        # own notice (the notice key pins iid+head, the binding pins project+iid).
        for project_id, head in ((2080, SHA_A), (2081, SHA_B)):
            task = self.task(project_id=project_id, head=head,
                             source='gitlab-mr:h:%d:936:%s' % (project_id, head))
            self.store.finish(task['id'], 'timed_out', 'team execution timeout', [])
        self.assertEqual([], self.deliver(client))
        self.assertEqual('p1', self.binding(936, 2080)['root_id'])
        self.assertEqual('p2', self.binding(936, 2081)['root_id'])

    def test_a_notice_without_a_pinned_mr_keeps_its_route(self):
        client = FakeMm()
        self.store.enqueue_notice({'channel_id': CHANNEL, 'root_id': 'tu395-ops'},
                                  '批次提示', 'gitlab-poll:batch:1')
        self.assertEqual([], self.deliver(client))
        self.assertEqual('tu395-ops', client.calls[0]['route']['root_id'])
        self.assertEqual([], [r for r in self.store.db.execute('SELECT * FROM mr_threads')])

    def test_a_task_without_a_project_id_cannot_own_a_thread(self):
        client = FakeMm()
        task = self.task(spec=False)
        self.store.enqueue_notice(dict(task['reply_to']), '提示', 'probe:1',
                                  task_id=task['id'])
        self.assertEqual([], self.deliver(client))
        self.assertEqual(LEGACY, client.calls[0]['route']['root_id'])
        self.assertIsNone(self.binding())


class RestartAndLostAnswerTests(_Base):
    def test_the_binding_survives_a_restart(self):
        client = FakeMm()
        first = self.task(head=SHA_A)
        self.store.finish(first['id'], 'timed_out', 'team execution timeout', [])
        second = self.task(head=SHA_B, source='gitlab-mr:h:2080:936:' + SHA_B)
        self.store.finish(second['id'], 'timed_out', 'team execution timeout', [])
        first_row = self.store.outbox_pending()[0]
        cli.deliver_pending(self.store, client, threading.Event(),
                            only=lambda item: item['id'] == first_row['id'])
        self.assertEqual('p1', self.binding()['root_id'])
        self.store.close()
        self.store = Store(self.db)
        self.addCleanup(self.store.close)
        restarted = FakeMm()
        restarted.posts = dict(client.posts)
        self.assertEqual([], self.deliver(restarted))
        self.assertEqual('p1', restarted.calls[0]['route']['root_id'])

    def test_a_lost_answer_adopts_the_post_it_already_made(self):
        client = FakeMm(lose=1)
        task = self.task()
        self.store.finish(task['id'], 'timed_out', 'team execution timeout', [])
        self.assertEqual(1, len(self.deliver(client)))
        self.assertIsNone(self.binding())
        self.assertEqual(1, len(self.store.outbox_pending()))
        self.assertEqual([], self.deliver(client))
        self.assertEqual(1, len(client.posts))
        self.assertEqual('p1', self.binding()['root_id'])
        self.assertEqual([], self.store.outbox_pending())


class _Mm(mm.AiCrew):
    """Minimal transport double for the marker-read-back contract."""

    def __init__(self, posts=None):
        super().__init__('/bin/false')
        self._identity = 'bot000000000000000000000'
        self.calls = []
        self.posts = dict(posts or {})

    def get(self, path):
        if '/posts' in path and path.startswith('/channels/'):
            if 'before=' in path:
                return {'first_inaccessible_post_time': 0, 'order': [], 'posts': {}}
            order = sorted(self.posts)
            return {'first_inaccessible_post_time': 0, 'order': order,
                    'posts': {pid: dict(self.posts[pid]) for pid in order}}
        if path.startswith('/posts/'):
            pid = path.split('/')[-1]
            if pid not in self.posts:
                raise RuntimeError('post missing')
            return dict(self.posts[pid])
        raise RuntimeError('unexpected path ' + path)

    def call(self, *args):
        self.calls.append(list(args))
        if args and args[0] == 'say':
            pid = 'q%d' % (len(self.posts) + 1)
            root = args[args.index('--root') + 1] if '--root' in args else ''
            self.posts[pid] = {'id': pid, 'user_id': self._identity, 'channel_id': 'c1',
                               'create_at': 1_700_000_000_000, 'message': args[2],
                               'root_id': root, 'delete_at': 0}
            return {'ok': True, 'post_id': pid}
        return {'ok': True}


class TransportRootReuseTests(unittest.TestCase):
    def test_a_thread_delivery_reads_back_its_own_root(self):
        root = {'id': 'r1', 'user_id': 'bot000000000000000000000', 'channel_id': 'c1',
                'create_at': 1_700_000_000_000, 'root_id': '',
                'message': 'MR !936 结果\n\n[router-delivery:notice:hr:936:aaaaaaaaaaaa:timed_out]',
                'delete_at': 0}
        client = _Mm(posts={'r1': root})
        post = client._send_one({'channel_id': 'c1', 'root_id': 'r1'},
                                'MR !936 结果', 'notice:hr:936:aaaaaaaaaaaa:timed_out')
        self.assertEqual('r1', post['id'])
        self.assertEqual([], client.calls)

    def test_a_different_key_still_replies_into_the_root(self):
        root = {'id': 'r1', 'user_id': 'bot000000000000000000000', 'channel_id': 'c1',
                'create_at': 1_700_000_000_000, 'root_id': '', 'message': 'old',
                'delete_at': 0}
        client = _Mm(posts={'r1': root})
        client._send_one({'channel_id': 'c1', 'root_id': 'r1'}, '新结果', 'k-new')
        self.assertEqual(1, len(client.calls))
        self.assertEqual('--root', client.calls[0][-2])
        self.assertEqual('r1', client.calls[0][-1])


if __name__ == '__main__':
    unittest.main()
