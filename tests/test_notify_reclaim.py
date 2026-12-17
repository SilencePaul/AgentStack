"""Notification tiering (superseded-silent / operator DM) and workspace reclaim."""
import json
import tempfile
import unittest
from pathlib import Path

from router.mm import AiCrew, Poller, ensure_ops_dm_profile
from router.store import Store

SHA_A = 'a' * 40
SHA_B = 'b' * 40
ENV_SUMMARY = 'Workspace preparation failed: MR 已有新提交，本次事件的 SHA 已过期。'


def mr_key(sha):
    return 'gitlab-mr:AgentStack:2080:dev:1411:' + sha


class NotifyTierTests(unittest.TestCase):
    def _store(self, root):
        s = Store(root / 'db.sqlite3')
        (root / 'repo').mkdir()
        s.add_project('d365-nano', root / 'repo')
        return s

    def test_env_failure_is_silent_when_a_newer_head_landed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = self._store(root)
            old = s.submit('d365-nano', '评审', source_key=mr_key(SHA_A),
                           reply_to={'channel_id': 'c', 'root_id': 'r'})
            s.submit('d365-nano', '评审', source_key=mr_key(SHA_B),
                     reply_to={'channel_id': 'c', 'root_id': 'r'})
            s.finish(old['id'], 'failed', ENV_SUMMARY, [])
            self.assertEqual(0, s.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0])
            kinds = [r['kind'] for r in s.db.execute(
                'SELECT kind FROM events WHERE task_id=?', (old['id'],))]
            self.assertIn('superseded', kinds)
            s.close()

    def test_env_failure_alerts_mr_channel_and_keeps_operator_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = self._store(root)
            s.ops_dm = 'user001'
            task = s.submit('d365-nano', '评审', source_key=mr_key(SHA_A),
                            reply_to={'channel_id': 'c', 'root_id': 'r'})
            s.finish(task['id'], 'failed', ENV_SUMMARY, [])
            pending = [dict(x) for x in s.outbox_pending()]
            self.assertEqual(2, len(pending))
            channel = [x for x in pending if x['reply_to'].get('channel_id')]
            dm = [x for x in pending if x['reply_to'].get('dm_user')]
            # A real Router-side block is a business fact: it reaches the MR channel
            # on the main timeline, and the operator keeps the diagnostic copy.
            self.assertEqual({'channel_id': 'c'}, channel[0]['reply_to'])
            self.assertIn('Router 侧环境异常', channel[0]['text'])
            self.assertEqual({'dm_user': 'user001'}, dm[0]['reply_to'])
            self.assertTrue(dm[0]['dedup_key'].endswith(':ops'))
            s.close()

    def test_env_failure_for_other_app_stays_operator_dm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = self._store(root)
            (root / 'repo2').mkdir()
            s.add_project('hr-interview-schedule', root / 'repo2')
            s.ops_dm = 'user001'
            task = s.submit('hr-interview-schedule', '评审', source_key=mr_key(SHA_A),
                            reply_to={'channel_id': 'c', 'root_id': 'r'})
            s.finish(task['id'], 'failed', ENV_SUMMARY, [])
            pending = [dict(x) for x in s.outbox_pending()]
            self.assertEqual(1, len(pending))
            self.assertEqual({'dm_user': 'user001'}, pending[0]['reply_to'])
            s.close()

    def test_real_review_verdict_still_broadcasts_to_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = self._store(root)
            s.ops_dm = 'user001'
            task = s.submit('d365-nano', '评审', source_key=mr_key(SHA_A),
                            reply_to={'channel_id': 'c', 'root_id': 'r', 'mr_iid': 1411})
            with s.transaction():
                proj = dict(s.get(task['id'])['project'])
                proj['mr_review'] = dict(iid=1411, head=SHA_A, target='dev', apps={})
                s.db.execute('UPDATE tasks SET project=? WHERE id=?', (json.dumps(proj), task['id']))
            s.finish(task['id'], 'failed', 'reviewer 评审阻塞 ROUTER_REVIEW: BLOCKED', [])
            pending = s.outbox_pending()
            self.assertEqual(1, len(pending))
            self.assertEqual('c', pending[0]['reply_to'].get('channel_id'))
            s.close()


class WorkspaceReclaimTests(unittest.TestCase):
    def _store_with_workspace(self, root, review=True):
        s = Store(root / 'db.sqlite3')
        repo = root / 'repo'
        repo.mkdir(exist_ok=True)
        s.add_project('d365-nano', repo)
        task = s.submit('d365-nano', 'goal')
        ws = root / 'workspaces' / task['id']
        ws.mkdir(parents=True)
        (ws / 'file.txt').write_text('x')
        with s.transaction():
            proj = dict(s.get(task['id'])['project'])
            proj.update(workspace_mode='git', path=str(ws),
                        source_path=str(repo), checkout_root=str(ws))
            if review:
                proj.update(review_only=True, mr_review=dict(iid=1, head='c' * 40, target='dev'))
            s.db.execute('UPDATE tasks SET project=? WHERE id=?', (json.dumps(proj), task['id']))
        return s, task['id'], ws

    def test_review_finish_reclaims_copy_and_resets_snapshot_for_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s, task_id, ws = self._store_with_workspace(root)
            s.finish(task_id, 'failed', 'boom', [])
            self.assertFalse(ws.exists())
            proj = s.get(task_id)['project']
            self.assertNotIn('checkout_root', proj)
            self.assertNotIn('source_path', proj)
            # A retry rebuilds from the original source instead of raising.
            self.assertEqual(str(root / 'repo'), proj['path'])
            s.close()

    def test_review_failure_without_recorded_checkout_root_still_reclaims(self):
        # Preparation died inside prepare_review, before checkout_root was
        # written, yet the convention dir <runtime>/workspaces/<task_id> was
        # already created by git init/fetch. That copy must not leak.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s, task_id, ws = self._store_with_workspace(root)
            with s.transaction():
                proj = dict(s.get(task_id)['project'])
                proj.pop('checkout_root', None)
                proj['path'] = str(ws)
                s.db.execute('UPDATE tasks SET project=? WHERE id=?',
                             (json.dumps(proj), task_id))
            s.workspace_root = str(root / 'workspaces')
            s.finish(task_id, 'failed', ENV_SUMMARY, [])
            self.assertFalse(ws.exists())
            # Sweep covers the same shape when serve restarts on leftovers.
            ws.mkdir(parents=True)
            self.assertGreaterEqual(s.sweep_workspaces(root), 1)
            self.assertFalse(ws.exists())
            s.close()

    def test_development_workspace_survives_recent_failure(self):
        import os
        import time
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s, task_id, ws = self._store_with_workspace(root, review=False)
            s.finish(task_id, 'failed', 'boom', [])
            self.assertTrue(ws.exists())  # bug-loop/retry still owns it
            s.close()

    def test_aged_development_failure_reclaims(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s, task_id, ws = self._store_with_workspace(root, review=False)
            old = (365 * 86400)  # far beyond the 7-day retention
            stamp = ws.stat().st_mtime - old
            os.utime(ws, (stamp, stamp))
            s.finish(task_id, 'failed', 'boom', [])
            # A freshly failed dev task whose files have been untouched for
            # over a week is stale enough to sweep even inline.
            self.assertFalse(ws.exists())
            self.assertNotIn('checkout_root', s.get(task_id)['project'])
            s.close()

    def test_reclaim_refuses_unexpected_path_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s, task_id, _ = self._store_with_workspace(root)
            elsewhere = root / 'somewhere' / task_id
            elsewhere.mkdir(parents=True)
            with s.transaction():
                proj = dict(s.get(task_id)['project'])
                proj['checkout_root'] = str(elsewhere)
                s.db.execute('UPDATE tasks SET project=? WHERE id=?', (json.dumps(proj), task_id))
            s.reclaim_workspace(task_id, 'failed')
            self.assertTrue(elsewhere.exists())  # never touched
            s.close()

    def test_sweep_removes_orphans_keeps_active_and_succeeded_dev(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = Store(root / 'db.sqlite3')
            repo = root / 'repo'
            repo.mkdir()
            s.add_project('d365-nano', repo)
            failed_review = s.submit('d365-nano', 'review')
            active = s.submit('d365-nano', 'active')
            done_dev = s.submit('d365-nano', 'dev done')
            wsroot = root / 'workspaces'
            for task in (failed_review, active, done_dev):
                (wsroot / task['id']).mkdir(parents=True)
            orphan = wsroot / 'ffffffffffffffffffffffffffffffff'
            orphan.mkdir(parents=True)
            s.finish(failed_review['id'], 'failed', 'boom', [])  # inline review reclaim
            (wsroot / failed_review['id']).mkdir(exist_ok=True)  # simulate leftover
            with s.transaction():  # leftover is still a review snapshot
                proj = dict(s.get(failed_review['id'])['project'])
                proj.update(review_only=True, checkout_root=str(wsroot / failed_review['id']))
                s.db.execute('UPDATE tasks SET project=? WHERE id=?', (json.dumps(proj), failed_review['id']))
            s.db.execute("UPDATE tasks SET status='waiting_input' WHERE id=?", (active['id'],))
            s.finish(done_dev['id'], 'succeeded', 'ok', [])
            removed = s.sweep_workspaces(root)
            self.assertFalse(orphan.exists())
            self.assertFalse((wsroot / failed_review['id']).exists())
            self.assertTrue((wsroot / active['id']).is_dir())
            self.assertTrue((wsroot / done_dev['id']).is_dir())  # awaiting_merge needs it
            self.assertGreaterEqual(removed, 2)
            s.close()


class DmDeliveryTests(unittest.TestCase):
    def test_dm_route_without_thread_sends_plain_direct_message(self):
        calls = []
        client = AiCrew('script')
        client.call = lambda *a: calls.append(a) or {'ok': True}
        delivered = client._send_one({'dm_user': 'user001'}, 'alert text', 'task:abc')
        self.assertEqual({'dm': 'user001'}, delivered)
        self.assertEqual(('say', '--dm', 'user001'), calls[0][:3])
        self.assertIn('[router-delivery:task:abc]', calls[0][3])

    def test_dm_route_still_needs_valid_username_and_key(self):
        client = AiCrew('script')
        client.call = lambda *a: {'ok': True}
        with self.assertRaises(ValueError):
            client._send_one({'dm_user': 'bad name'}, 't', 'task:x')
        with self.assertRaises(ValueError):
            client._send_one({'dm_user': 'ok'}, 't', 'bad key!')

    def test_threaded_route_keeps_channel_contract(self):
        client = AiCrew('script')
        client.call = lambda *a: {'ok': True}
        with self.assertRaises(ValueError):
            # dm_user plus root_id means the legacy thread contract still applies
            client._send_one({'dm_user': 'user001', 'root_id': 'r'}, 't', 'task:x')


class OpsDmQuestionTests(unittest.TestCase):
    PROFILE = {'username': 'user001', 'user_id': 'U-ops', 'channel_id': 'DM-1'}
    CHECKPOINT = {'question_id': 'q1', 'question': '补齐工件还是放行合并？', 'index': 1, 'answers': []}

    def _waiting(self, root):
        s = Store(root / 'db.sqlite3')
        (root / 'repo').mkdir()
        s.add_project('d365-nano', root / 'repo')
        task = s.submit('d365-nano', '评审',
                        reply_to={'channel_id': 'c', 'root_id': 'r', 'source_user_id': 'author'})
        s.db.execute("UPDATE tasks SET status='running' WHERE id=?", (task['id'],))
        s.ops_dm_profile = dict(self.PROFILE)
        s.wait_input(task['id'], dict(self.CHECKPOINT), [])
        return s, task['id']

    def test_question_routes_to_operator_dm_not_the_mr_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            s, task_id = self._waiting(Path(tmp))
            pending = s.outbox_pending()
            self.assertEqual(1, len(pending))
            self.assertEqual(self.PROFILE['username'], pending[0]['reply_to']['dm_user'])
            self.assertEqual('DM-1', pending[0]['reply_to']['channel_id'])
            self.assertIn('在本私信回复', pending[0]['text'])
            s.close()

    def test_answer_from_dm_needs_no_thread_root_and_right_person(self):
        import time
        with tempfile.TemporaryDirectory() as tmp:
            s, task_id = self._waiting(Path(tmp))
            reply = {'channel_id': 'DM-1', 'source_user_id': 'U-ops', 'root_id': 'post-1',
                     'post_create_at': int(time.time() * 1000) + 5000}
            s.answer(task_id, 'q1', '放行合并', reply)
            self.assertEqual('queued', s.get(task_id)['status'])
            # Wrong respondent in the same DM channel stays rejected.
            s.db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
            s.wait_input(task_id, dict(self.CHECKPOINT, question_id='q2'), [])
            with self.assertRaises(ValueError):
                s.answer(task_id, 'q2', 'no', {**reply, 'source_user_id': 'someone-else'})
            s.close()

    def test_plain_dm_reply_answers_the_single_open_question(self):
        import time
        with tempfile.TemporaryDirectory() as tmp:
            s, task_id = self._waiting(Path(tmp))
            poller = Poller(None, s, None, [], [], 'bot')
            route = {'dm_user': 'user001', 'channel_id': 'DM-1'}
            post = {'user_id': 'U-ops', 'id': 'p1', 'root_id': None,
                    'create_at': int(time.time() * 1000) + 5000}
            self.assertTrue(poller._dm_reply(post, '放行合并', route))
            self.assertEqual('queued', s.get(task_id)['status'])
            s.close()

    def test_question_without_profile_keeps_legacy_thread_routing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = Store(root / 'db.sqlite3')
            (root / 'repo').mkdir()
            s.add_project('d365-nano', root / 'repo')
            task = s.submit('d365-nano', '评审',
                            reply_to={'channel_id': 'c', 'root_id': 'r', 'source_user_id': 'author'})
            s.db.execute("UPDATE tasks SET status='running' WHERE id=?", (task['id'],))
            s.wait_input(task['id'], dict(OpsDmQuestionTests.CHECKPOINT), [])
            pending = s.outbox_pending()
            self.assertEqual('c', pending[0]['reply_to']['channel_id'])
            self.assertEqual('r', pending[0]['reply_to']['root_id'])
            s.close()


class EnsureOpsDmTests(unittest.TestCase):
    class Client:
        def __init__(self):
            self.said = []
            self.rows = []
        def get(self, path):
            return {'id': 'U-ops'} if path.startswith('/users/username/') else {}
        def call(self, *args):
            if args[0] == 'channels':
                return {'ok': True, 'channels': self.rows}
            if args[0] == 'say':
                self.said.append(args)
                self.rows.append({'name': 'U-ops__bot', 'id': 'DM-1', 'type': 'D',
                                  'display_name': ''})
            return {'ok': True}

    def test_creates_channel_once_then_reuses(self):
        client = self.Client()
        client.rows = [{'name': 'U-ops__bot', 'id': 'DM-1', 'type': 'D'}]
        got = ensure_ops_dm_profile(client, 'user001', 'bot')
        self.assertEqual({'username': 'user001', 'user_id': 'U-ops', 'channel_id': 'DM-1'}, got)
        self.assertFalse(client.said)  # existing channel: no welcome spam
        fresh = self.Client()
        got = ensure_ops_dm_profile(fresh, 'user001', 'bot')
        self.assertEqual('DM-1', got['channel_id'])
        self.assertEqual(1, len(fresh.said))  # created once, with the notice

    def test_bad_username_or_lookup_failure_is_fail_soft(self):
        self.assertIsNone(ensure_ops_dm_profile(self.Client(), 'Bad Name', 'bot'))
        class Dead(EnsureOpsDmTests.Client):
            def get(self, path):
                raise RuntimeError('transport down')
        self.assertIsNone(ensure_ops_dm_profile(Dead(), 'user001', 'bot'))


if __name__ == '__main__':
    unittest.main()
