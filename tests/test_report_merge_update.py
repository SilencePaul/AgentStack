"""A merge that lands after the verdict rewrites that one post (r7 item 3.2).

One reviewed head keeps one result post: the late merge outcome is applied as an
in-place edit of the post the report cycle already sent. A failed or lost update
is retried against the same post id, and a head whose post id cannot be found is
reported as unlocatable instead of being re-posted.
"""
import tempfile
import threading
import unittest
from pathlib import Path

from router import gitlab_mr_merge as merge
from router import report_publish
from router.cli import deliver_pending
from router.store import Store

from tests.test_report_comment import SETTINGS, SHA, FakeNotes, make_task

T = 1700000000
PASS_SUMMARY = 'ROUTER_REVIEW: PASS\n\n## 审核结论\n\n评审通过，无阻塞项。'
MERGED = '✅ MR !916「调整示例列」已合并进 dev'
REJECTED = '⛔ MR !916「调整示例列」合并被拒绝：目标分支冲突'
UNCERTAIN = '⚠️ MR !916「调整示例列」合并结果未确认（响应丢失，需人工核对）'


class FakeClient:
    """In-memory Mattermost: send creates one post, update rewrites it in place."""

    def __init__(self, fail_update=0, findable=True):
        self.posts, self.updates = {}, []
        self.fail_update, self.findable = fail_update, findable
        self.routes = []
        self.next_id = 1

    def send(self, route, text, key):
        post_id = 'p%d' % self.next_id
        self.next_id += 1
        self.posts[post_id] = {
            'id': post_id, 'message': text + '\n\n[router-delivery:%s]' % key,
            'channel_id': route.get('channel_id'), 'root_id': route.get('root_id') or ''}
        return dict(self.posts[post_id])

    def update_post(self, post_id, text, key, route=None):
        self.routes.append(route)
        if self.fail_update:
            self.fail_update -= 1
            raise RuntimeError('mm update response lost')
        body = text + '\n\n[router-delivery:%s]' % key
        self.posts[post_id]['message'] = body
        self.updates.append((post_id, body))
        return dict(self.posts[post_id])

    def find_post(self, route, key):
        if not self.findable:
            return None
        marker = '[router-delivery:%s]' % key
        for post in self.posts.values():
            if post['message'].endswith(marker):
                return dict(post)
        return None


class MergeUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.notes = FakeNotes()
        self.client = FakeClient()
        self.task = self.pass_task()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def pass_task(self):
        task = make_task(self.store, self.tmp.name, summary=PASS_SUMMARY,
                         status='reported_unverified')
        return self.store.get(task['id'])

    def intent(self):
        return {'task_id': self.task['id'], 'source_key': self.task['source_key'],
                'iid': 916, 'sha': SHA, 'project_id': 2080,
                'mr_title': '调整示例列',
                'reply': {'channel_id': 'c', 'root_id': 'r'}}

    def cycle(self, now=None):
        return report_publish.publish_pending(
            self.store, self.notes,
            lambda key: deliver_pending(self.store, self.client, threading.Event(),
                                        only=lambda item: item['dedup_key'] == key),
            settings_now=SETTINGS, now=now,
            update=self.client.update_post, find=self.client.find_post)

    def only_post(self):
        self.assertEqual(1, len(self.client.posts))     # one head, one result post
        return next(iter(self.client.posts))

    def head(self):
        return report_publish.merge_update_key(2080, 916, SHA)

    def test_the_merge_outcome_is_applied_to_the_post_already_sent(self):
        self.cycle()
        post_id = self.only_post()
        self.assertEqual('sent', self.store.meta(
            report_publish.summary_key(2080, 916, SHA))['state'])
        merge._notify(self.store, self.intent(), 'merged', MERGED)
        self.cycle()
        self.assertEqual(post_id, self.only_post())
        body = self.client.posts[post_id]['message']
        self.assertIn('已合并进 dev', body)
        self.assertIn('被审 head：' + SHA, body)
        self.assertIn('#note_900', body)
        self.assertIn('调整示例列', body)
        self.assertEqual(1, len(self.client.updates))
        self.assertEqual('updated', self.store.meta(self.head())['state'])

    def test_a_rejected_merge_is_stated_as_rejected(self):
        self.cycle()
        merge._notify(self.store, self.intent(), 'refused', REJECTED)
        self.cycle()
        body = self.client.posts[self.only_post()]['message']
        self.assertIn('合并被拒绝', body)
        self.assertNotIn('已合并进 dev', body)

    def test_an_unknown_outcome_is_never_written_as_merged(self):
        self.cycle()
        merge._notify(self.store, self.intent(), 'uncertain', UNCERTAIN)
        self.cycle()
        body = self.client.posts[self.only_post()]['message']
        self.assertIn('未确认', body)
        self.assertNotIn('已合并进 dev', body)

    def test_a_failed_update_is_retried_against_the_same_post(self):
        self.client.fail_update = 1
        self.cycle(now=T)
        post_id = self.only_post()
        merge._notify(self.store, self.intent(), 'merged', MERGED)
        self.cycle(now=T)                               # first attempt fails
        record = self.store.meta(self.head())
        self.assertEqual('pending', record['state'])
        self.assertEqual(1, record['attempts'])
        self.assertEqual([], self.client.updates)
        self.assertGreater(record['next_at'], T)
        self.cycle(now=T + 5)                           # still inside the backoff
        self.assertEqual([], self.client.updates)
        self.cycle(now=T + 40)                          # retry succeeds
        self.assertEqual(post_id, self.only_post())
        self.assertEqual(1, len(self.client.updates))
        self.assertEqual('updated', self.store.meta(self.head())['state'])

    def test_a_restart_retries_the_same_post_id(self):
        self.cycle()
        post_id = self.only_post()
        merge._notify(self.store, self.intent(), 'merged', MERGED)
        keep = self.store
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')   # process restarted
        self.store.report_comment_projects = {2080}
        try:
            self.cycle()
            self.assertEqual(post_id, self.only_post())
            self.assertEqual(1, len(self.client.updates))
        finally:
            self.store.close()
            self.store = keep

    def test_a_lost_post_id_is_recovered_by_the_delivery_marker(self):
        self.cycle()
        post_id = self.only_post()
        self.store.db.execute('DELETE FROM metadata WHERE key=?',
                              (report_publish.post_key(2080, 916, SHA),))
        self.store.db.commit()
        merge._notify(self.store, self.intent(), 'merged', MERGED)
        self.cycle()
        self.assertEqual(post_id, self.only_post())
        self.assertEqual(1, len(self.client.updates))
        self.assertEqual(post_id, self.store.meta(
            report_publish.post_key(2080, 916, SHA))['id'])

    def test_an_unlocatable_post_is_reported_and_never_re_posted(self):
        self.cycle()
        self.store.db.execute('DELETE FROM metadata WHERE key=?',
                              (report_publish.post_key(2080, 916, SHA),))
        self.store.db.commit()
        self.client.findable = False
        merge._notify(self.store, self.intent(), 'merged', MERGED)
        self.cycle()
        self.assertEqual(1, len(self.client.posts))     # still one post, none added
        self.assertEqual([], self.client.updates)
        record = self.store.meta(self.head())
        self.assertEqual('unlocatable', record['state'])
        self.assertIn('missing mm post id', record['problem'])

    def unlocatable(self, now=None):
        now = T if now is None else now
        self.cycle(now=now)
        post_id = self.only_post()
        self.store.db.execute('DELETE FROM metadata WHERE key=?',
                              (report_publish.post_key(2080, 916, SHA),))
        self.store.db.commit()
        self.client.findable = False
        merge._notify(self.store, self.intent(), 'merged', MERGED)
        self.cycle(now=now)
        return post_id

    def test_a_missing_post_is_pending_with_a_bounded_backoff_not_settled(self):
        self.unlocatable()
        record = self.store.meta(self.head())
        self.assertEqual('unlocatable', record['state'])
        self.assertEqual(1, record['attempts'])
        self.assertGreater(record['next_at'], T)
        self.assertIn(self.head(), self.store.meta(report_publish.MERGE_UPDATES))
        self.assertEqual([], self.client.updates)

    def test_a_missing_post_raises_one_alert_and_later_attempts_only_count(self):
        self.unlocatable()
        alerts = self.store.admin_alerts()
        self.assertEqual(1, len(alerts))
        self.assertIn('merge update post not found', alerts[0]['problem'])
        self.assertEqual('merge_update', alerts[0]['stage'])
        self.cycle(now=T + 40)
        self.cycle(now=T + 400)
        # One row, three attempts: the repeat counter is what shows it persists.
        self.assertEqual(1, len(self.store.admin_alerts()))
        self.assertEqual(3, self.store.admin_alerts()[0]['occurrences'])

    def test_a_reappearing_post_is_updated_in_place_without_a_second_post(self):
        post_id = self.unlocatable()
        self.client.findable = True
        self.cycle(now=self.store.meta(self.head())['next_at'])
        self.assertEqual(post_id, self.only_post())
        self.assertEqual(1, len(self.client.updates))
        self.assertEqual('updated', self.store.meta(self.head())['state'])
        self.assertEqual([], self.store.meta(report_publish.MERGE_UPDATES))

    def test_a_missing_post_stays_pending_across_a_restart(self):
        post_id = self.unlocatable()
        keep = self.store
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.store.report_comment_projects = {2080}
        try:
            self.client.findable = True
            self.cycle(now=T + 40)
            self.assertEqual(post_id, self.only_post())
            self.assertEqual('updated', self.store.meta(self.head())['state'])
        finally:
            self.store.close()
            self.store = keep

    def test_a_failing_edit_never_rereviews_or_remerges(self):
        self.cycle(now=T)
        post_id = self.only_post()
        before = [(task['id'], task['status']) for task in self.store.tasks()]
        merge._notify(self.store, self.intent(), 'merged', MERGED)
        self.client.fail_update = 1
        self.cycle(now=T)
        self.assertEqual(before, [(task['id'], task['status']) for task in self.store.tasks()])
        self.assertEqual(post_id, self.only_post())
        self.assertEqual([], self.client.updates)

    def test_a_blocked_edit_is_reported_by_the_cycle(self):
        self.unlocatable()
        results = self.cycle(now=T + 40)
        blocked = [row for row in results if row.get('note') == 'blocked']
        self.assertEqual(1, len(blocked))
        self.assertIn('missing mm post id', blocked[0]['problem'])



if __name__ == '__main__':
    unittest.main()
