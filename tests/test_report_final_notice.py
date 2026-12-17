"""One final notice per reviewed head: the merge outcome belongs to it.

A PASS that also carries merge authority must not announce "评审通过" and then
"已合并" as two separate finals, and must not fall silent while the merge is
pending. These tests drive the production publish_pending and the production
gitlab_mr_merge._notify with in-memory GitLab/Mattermost stand-ins.
"""
import json
import tempfile
import unittest
from pathlib import Path

from router import gitlab_mr_merge as merge
from router import report_publish
from router.store import Store

from tests.test_report_comment import (FakeNotes, SETTINGS, SHA, deliver_from_outbox,
                                       make_task)

PASS_SUMMARY = 'ROUTER_REVIEW: PASS\n\n## 审核结论\n\n评审通过，无阻塞项。'


def pass_task(store, root, merge_eligible=False):
    task = make_task(store, root, summary=PASS_SUMMARY, status='reported_unverified')
    with store.transaction():
        project = dict(store.get(task['id'])['project'])
        project['mr_review']['merge_eligible'] = merge_eligible
        store.db.execute('UPDATE tasks SET project=? WHERE id=?',
                         (json.dumps(project, ensure_ascii=False), task['id']))
    return store.get(task['id'])


class FinalNoticeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='final-notice-')
        self.store = Store(Path(self.tmp) / 'router.db')
        self.store.report_comment_projects = {2080}
        self.notes = FakeNotes()
        self.posts = []

    def tearDown(self):
        self.store.db.close()

    def cycle(self, now=None):
        return report_publish.publish_pending(
            self.store, self.notes, deliver_from_outbox(self.store, self.posts),
            settings_now=SETTINGS, now=now)

    def intent(self, task):
        return {'task_id': task['id'], 'source_key': task['source_key'],
                'iid': 916, 'sha': SHA, 'project_id': 2080,
                'mr_title': '调整示例列',
                'reply': {'channel_id': 'c', 'root_id': 'r'}}

    def outbox(self):
        return [dict(r) for r in self.store.db.execute(
            'select id,dedup_key,sent,text from outbox order by id')]

    def test_pass_with_merge_waits_then_reports_the_merge_once(self):
        task = pass_task(self.store, self.tmp, merge_eligible=True)
        first = self.cycle()
        self.assertEqual('awaiting-merge', first[0]['mm_state'])
        self.assertEqual([], self.outbox())              # nothing announced yet
        merge._notify(self.store, self.intent(task), 'merged',
                      '✅ MR !916「调整示例列」已合并进 dev')
        rows = self.outbox()
        self.assertEqual(1, len(rows))                   # one row, report key
        self.assertTrue(rows[0]['dedup_key'].startswith('report-mm:2080:916:'))
        self.assertIn('已合并进 dev', rows[0]['text'])
        self.assertIn('被审 head：' + SHA, rows[0]['text'])
        self.assertIn('#note_900', rows[0]['text'])
        second = self.cycle()
        self.assertEqual(1, len(self.posts))             # exactly one final notice
        self.assertEqual('sent', self.store.meta(
            report_publish.summary_key(2080, 916, SHA))['state'])
        self.assertEqual([], self.cycle())               # replay adds nothing
        self.assertEqual(1, len(self.posts))
        self.assertEqual([], merge._notify(self.store, self.intent(task), 'merged',
                                           '✅ MR !916「调整示例列」已合并进 dev') or [])

    def test_merge_first_still_produces_one_linked_final(self):
        task = pass_task(self.store, self.tmp, merge_eligible=True)
        merge._notify(self.store, self.intent(task), 'merged',
                      '✅ MR !916「调整示例列」已合并进 dev')
        self.assertEqual([], self.outbox())              # no comment yet: parked as data
        result = self.cycle()
        self.assertEqual('sent', result[0]['mm_state'])
        rows = self.outbox()
        self.assertEqual(1, len(rows))
        self.assertIn('已合并进 dev', rows[0]['text'])
        self.assertIn('#note_900', rows[0]['text'])      # the link exists by then
        self.assertEqual(1, len(self.posts))
        self.assertEqual(1, len(self.notes.writes()))

    def test_refused_or_unconfirmed_merge_is_never_reported_as_merged(self):
        task = pass_task(self.store, self.tmp, merge_eligible=True)
        self.cycle()
        merge._notify(self.store, self.intent(task), 'blocked',
                      '🛑 MR !916「调整示例列」合并结果未确认：仅只读复核 3/3')
        rows = self.outbox()
        self.assertEqual(1, len(rows))
        self.assertIn('合并结果未确认', rows[0]['text'])
        self.assertNotIn('已合并', rows[0]['text'])
        self.cycle()
        self.assertEqual(1, len(self.posts))

    def test_bounded_wait_still_notifies_and_a_late_merge_adds_nothing(self):
        task = pass_task(self.store, self.tmp, merge_eligible=True)
        self.cycle()
        parked = self.store.meta(report_publish.summary_key(2080, 916, SHA))
        later = int(parked['composed_at']) + report_publish.MERGE_WAIT_S + 1
        result = self.cycle(now=later)
        self.assertEqual('sent', result[0]['mm_state'])
        self.assertEqual(1, len(self.posts))
        self.assertNotIn('已合并', self.outbox()[0]['text'])
        merge._notify(self.store, self.intent(task), 'merged',
                      '✅ MR !916「调整示例列」已合并进 dev')
        self.cycle(now=later + 5)
        self.assertEqual(1, len(self.posts))             # never a second final

    def test_blocked_comment_after_the_merge_still_notifies_without_a_fake_link(self):
        task = pass_task(self.store, self.tmp, merge_eligible=True)
        merge._notify(self.store, self.intent(task), 'merged',
                      '✅ MR !916「调整示例列」已合并进 dev')
        self.notes.head = 'e' * 40                       # the MR already moved on
        result = self.cycle()
        self.assertEqual('blocked', result[0]['note'])
        self.assertEqual(1, len(self.posts))
        text = self.outbox()[0]['text']
        self.assertIn('已合并进 dev', text)
        self.assertIn('完整报告：未发布', text)
        self.assertEqual([], self.notes.rows)            # no historical comment invented

    def test_pass_without_merge_authority_notifies_immediately(self):
        pass_task(self.store, self.tmp, merge_eligible=False)
        result = self.cycle()
        self.assertEqual('sent', result[0]['mm_state'])
        self.assertEqual(1, len(self.posts))
        self.assertNotIn('已合并', self.outbox()[0]['text'])


if __name__ == '__main__':
    unittest.main()
