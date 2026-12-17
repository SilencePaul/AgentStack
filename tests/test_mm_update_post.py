"""Adapter-level tests for editing the verdict post in place (r8 gaps 1 and 2).

These exercise ``AiCrew.update_post`` itself — the subprocess boundary, the
identity read, the per-post binding and the whole-body read-back — instead of a
test double that formats the body by hand.
"""
import json
import unittest
from subprocess import TimeoutExpired
from unittest import mock

from router.mm import AiCrew, UpdateUnconfirmed

SHA = 'd' * 40
KEY = 'report-mm:2080:916:dddddddddddd'
MARKER = '[router-delivery:%s]' % KEY
MERGED = 'MR !916「调整示例列」已合并进 dev'
ROUTE = {'channel_id': 'chan', 'root_id': '', 'mention_id': 'u299',
         'mention_username': 'user001', 'dm_user': 'user001'}


def post(body, pid='p1', channel='chan', root='', author='bot1'):
    return {'id': pid, 'message': body, 'channel_id': channel,
            'root_id': root, 'user_id': author, 'delete_at': 0}


class FakeTransport(AiCrew):
    """Reads come from a dict; the PUT is decided by ``apply`` per test."""

    def __init__(self, posts, users=None):
        AiCrew.__init__(self, '/tmp/ai_crew.py',
                        identity={'user_id': 'bot1', 'username': 'ag_user001'})
        self.posts, self.users, self.reads = posts, users or {'u299': {'id': 'u299', 'username': 'user001'}}, []

    def get(self, path):
        self.reads.append(path)
        if path == '/users/me':
            return {'id': 'bot1', 'username': 'ag_user001', 'is_bot': True}
        if path.startswith('/users/'):
            return dict(self.users.get(path.split('/', 2)[2]) or {})
        if path.startswith('/posts/'):
            found = self.posts.get(path.split('/', 2)[2])
            if found is None:
                raise RuntimeError('read failed')
            return dict(found)
        raise RuntimeError('unexpected path %s' % path)


def answer(http=200, exit_code=0):
    result = mock.Mock()
    result.returncode = exit_code
    result.stdout = json.dumps({'ok': http == 200, 'http': http}) if http else ''
    result.stderr = ''
    return result


class UpdatePostTests(unittest.TestCase):
    def run_update(self, transport, apply_body, text=MERGED, route=ROUTE, key=KEY,
                   http=200, exit_code=0):
        calls = []

        def fake_run(*args, **kwargs):
            calls.append(kwargs.get('input'))
            if apply_body:
                transport.posts['p1']['message'] = kwargs.get('input')
            return answer(http=http, exit_code=exit_code)

        with mock.patch('router.mm.subprocess.run', fake_run):
            result = transport.update_post('p1', text, key, route)
        return result, calls

    def test_the_trusted_author_is_reapplied_even_though_the_new_text_lacks_it(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})
        result, calls = self.run_update(transport, apply_body=True)
        self.assertEqual('@user001 ' + MERGED + '\n\n' + MARKER, transport.posts['p1']['message'])
        self.assertEqual(result['message'], transport.posts['p1']['message'])
        self.assertEqual(1, len(calls))

    def test_an_at_sign_inside_the_report_text_is_neutralised(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})
        self.run_update(transport, apply_body=True, text='MR !916 已合并，抄送 @devops 和 @everyone')
        body = transport.posts['p1']['message']
        self.assertTrue(body.startswith('@user001 '))
        self.assertEqual(1, body.count('@'))
        self.assertIn('＠devops', body)
        self.assertIn('＠everyone', body)

    def test_the_title_head_and_note_link_survive_the_edit(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})
        text = ('MR !916「调整示例列」已合并进 dev\n被审 head：' + SHA +
                '\n完整报告（本 MR 评论）：http://gitlab.invalid/mr/916#note_900')
        self.run_update(transport, apply_body=True, text=text)
        body = transport.posts['p1']['message']
        for part in ('「调整示例列」', SHA, '#note_900', '已合并进 dev'):
            self.assertIn(part, body)

    def test_http_200_without_the_edit_applied_is_not_success(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})
        with self.assertRaises(RuntimeError) as caught:
            self.run_update(transport, apply_body=False)
        self.assertIn('not applied', str(caught.exception))
        self.assertEqual('@user001 PASS\n\n' + MARKER, transport.posts['p1']['message'])

    def test_an_applied_edit_whose_response_was_lost_counts_as_applied(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})
        result, _ = self.run_update(transport, apply_body=True, http=0, exit_code=1)
        self.assertEqual('@user001 ' + MERGED + '\n\n' + MARKER, result['message'])

    def test_an_unreadable_read_back_is_never_written_as_updated(self):
        transport = FakeTransport({})
        with self.assertRaises(RuntimeError) as caught:
            self.run_update(transport, apply_body=False)
        self.assertIn('could not be read', str(caught.exception))

    def test_a_stale_read_back_after_a_lost_response_is_not_success(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})
        stale = transport.posts['p1']['message']

        def fake_run(*args, **kwargs):
            return answer(http=0, exit_code=1)           # nothing was applied

        with mock.patch('router.mm.subprocess.run', fake_run):
            with self.assertRaises(RuntimeError) as caught:
                transport.update_post('p1', MERGED, KEY, ROUTE)
        self.assertIn('MM update failed', str(caught.exception))
        self.assertEqual(stale, transport.posts['p1']['message'])

    def test_a_post_from_another_account_is_never_overwritten(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER, author='human')})
        with self.assertRaises(RuntimeError) as caught:
            self.run_update(transport, apply_body=True)
        self.assertIn('not written by this bot', str(caught.exception))

    def test_a_post_in_another_channel_is_never_overwritten(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER, channel='elsewhere')})
        with self.assertRaises(RuntimeError) as caught:
            self.run_update(transport, apply_body=True)
        self.assertIn('outside the delivery channel', str(caught.exception))

    def test_a_post_in_another_thread_is_never_overwritten(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER, root='other')})
        route = dict(ROUTE, root_id='thread-1')
        with self.assertRaises(RuntimeError) as caught:
            self.run_update(transport, apply_body=True, route=route)
        self.assertIn('outside the bound thread', str(caught.exception))

    def test_a_threaded_post_is_not_edited_by_a_main_line_broadcast(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER, root='thread-1')})
        with self.assertRaises(RuntimeError) as caught:
            self.run_update(transport, apply_body=True)
        self.assertIn('this delivery is a main-line post', str(caught.exception))

    def test_a_post_without_this_delivery_marker_is_never_overwritten(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n[router-delivery:other]')})
        with self.assertRaises(RuntimeError) as caught:
            self.run_update(transport, apply_body=True)
        self.assertIn('does not carry this delivery marker', str(caught.exception))

    def test_a_deleted_target_is_never_overwritten(self):
        target = post('@user001 PASS\n\n' + MARKER)
        target['delete_at'] = 123
        transport = FakeTransport({'p1': target})
        with self.assertRaises(RuntimeError) as caught:
            self.run_update(transport, apply_body=True)
        self.assertIn('was deleted', str(caught.exception))

    def test_an_unregistered_author_mapping_is_refused_before_any_write(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})
        route = dict(ROUTE, mention_username='someone-else')
        with self.assertRaises(ValueError) as caught:
            self.run_update(transport, apply_body=True, route=route)
        self.assertIn('drifted', str(caught.exception))

    def test_a_report_author_is_never_inferred_from_the_text(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})
        route = {k: v for k, v in ROUTE.items() if k != 'mention_id'}
        self.run_update(transport, apply_body=True, text='MR !916 @someone 已合并进 dev', route=route)
        body = transport.posts['p1']['message']
        self.assertFalse(body.startswith('@'))
        self.assertIn('＠someone', body)


    def test_a_body_already_in_place_is_reused_without_any_write(self):
        body = '@user001 ' + MERGED + '\n\n' + MARKER
        transport = FakeTransport({'p1': post(body)})
        result, calls = self.run_update(transport, apply_body=False)
        self.assertEqual([], calls)
        self.assertEqual(body, result['message'])

    def test_a_timeout_after_the_edit_landed_is_applied_with_one_write(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})
        writes = []

        def fake_run(*args, **kwargs):
            writes.append(kwargs['input'])
            transport.posts['p1']['message'] = kwargs['input']      # landed, then timed out
            raise TimeoutExpired(args[0], 30)

        with mock.patch('router.mm.subprocess.run', fake_run):
            result = transport.update_post('p1', MERGED, KEY, ROUTE)
        self.assertEqual(1, len(writes))
        self.assertEqual('@user001 ' + MERGED + '\n\n' + MARKER, result['message'])

    def test_an_applied_edit_costs_one_put_across_a_restart(self):
        posts = {'p1': post('@user001 PASS\n\n' + MARKER)}
        transport = FakeTransport(posts)
        writes = []

        def fake_run(*args, **kwargs):
            writes.append(kwargs['input'])
            posts['p1']['message'] = kwargs['input']
            raise TimeoutExpired(args[0], 30)

        with mock.patch('router.mm.subprocess.run', fake_run):
            transport.update_post('p1', MERGED, KEY, ROUTE)
        restarted = FakeTransport(posts)            # a new process over the same posts
        with mock.patch('router.mm.subprocess.run') as run:
            again = restarted.update_post('p1', MERGED, KEY, ROUTE)
        self.assertEqual(0, run.call_count)         # read first: the body already matches
        self.assertEqual(1, len(writes))
        self.assertEqual('@user001 ' + MERGED + '\n\n' + MARKER, again['message'])

    def test_a_timeout_that_did_not_land_stays_pending_and_reads_before_writing(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})

        def fake_run(*args, **kwargs):
            raise TimeoutExpired(args[0], 30)       # nothing was written

        with mock.patch('router.mm.subprocess.run', fake_run):
            with self.assertRaises(UpdateUnconfirmed) as caught:
                transport.update_post('p1', MERGED, KEY, ROUTE)
        self.assertIn('reads the post first', str(caught.exception))
        self.assertEqual('@user001 PASS\n\n' + MARKER, transport.posts['p1']['message'])
        result, calls = self.run_update(transport, apply_body=True)   # the next attempt
        self.assertEqual(1, len(calls))
        self.assertEqual('@user001 ' + MERGED + '\n\n' + MARKER, result['message'])

    def test_a_timeout_with_an_unreadable_target_is_never_called_applied(self):
        transport = FakeTransport({'p1': post('@user001 PASS\n\n' + MARKER)})

        def fake_run(*args, **kwargs):
            transport.posts.clear()                 # the read-back fails too
            raise TimeoutExpired(args[0], 30)

        with mock.patch('router.mm.subprocess.run', fake_run):
            with self.assertRaises(RuntimeError) as caught:
                transport.update_post('p1', MERGED, KEY, ROUTE)
        self.assertIn('timed out', str(caught.exception))
        self.assertNotIn('MM update failed', str(caught.exception))

if __name__ == '__main__':
    unittest.main()
