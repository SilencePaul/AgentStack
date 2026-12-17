"""One result, one notice; a gate refusal is not a notice failure; no host paths out.

The three defects these cases pin down were all visible in the HR channel:

* three retries of one preparation failure posted three identical notices (the
  dedup key was per attempt);
* a notice for an attempt that never finished pasted its whole report, including
  a ``ROUTER_REVIEW: PASS`` nobody had adopted;
* an author-scope refusal was announced as "Router 侧环境异常" with the advice
  "push 新 commit 或改 title 均可" - wrong class, wrong advice, and the title half
  was false because neither ingress nor poll keys on the title.

Host paths are operator information: neither a channel notice nor an admin alert
may publish where the Router's runtime and workspaces live.

2026-12-14 rule: a recoverable platform fault (stack digest mismatch, a missing
staged-checkout contract, a worker that failed to start) means the MR was never
judged. It is operator news: one deduped admin alert on the operator line and
zero channel notices, so the author is never told to act on a review that did
not run. A real code block still goes to the author.
"""
import json
import tempfile
import unittest
from pathlib import Path

from router.admin_alert import render
from router.diagnostic_reports import redact
from router.store import Store

SHA_A = 'a' * 40
SHA_B = 'b' * 40
HOST = '/home/user001/example-release'
REAL = 'router: reviewer wrote no handoff'
ENV = ("Workspace preparation failed: git dir hardlink copy failed: cp: cannot create "
       "hard link '%s/state/trees/936/.git/index' to '%s/release/iso/src/repo/.git/index'"
       % (HOST, HOST))
REFUSAL = ("Workspace preparation failed: MR author 'outlaw' is outside the approved "
           "author scope")
PASS_SUMMARY = (
    "MR !936「hr/hr_interview_schedule: x」 @ eeeeeeeeeeee · failed\n"
    "## 核对范围\n- base `bbbbbbb`，head `eeeeeee`；均只动 `hr/hr_interview_schedule`。\n\n"
    "未发现本次变更引入的可观察代码问题。\n\n"
    "ROUTER_REVIEW: PASS\n\n"
    '```router-handoff\n{"version":1,"verdict":"PASS","task_id":"t1"}\n```\n'
    "http://gitlab.example.invalid/example/demo-apps/-/merge_requests/936\n")


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'state.db')
        self.addCleanup(self.store.close)
        (self.root / 'repo').mkdir()
        self.store.add_project('p', self.root / 'repo')

    def mr_task(self, head=SHA_A, iid=936, source=None):
        task = self.store.submit(
            'p', 'review', source_key=source or 'gitlab-mr:x:2080:dev:%d:%s' % (iid, head),
            reply_to={'channel_id': 'chan', 'root_id': 'tuu3-other-mr', 'mr_iid': iid,
                      'final_only': True})
        with self.store.transaction():
            project = dict(self.store.get(task['id'])['project'])
            project.update(review_only=True,
                           mr_review=dict(iid=iid, head=head, target='dev',
                                          project_id=2080, merge_eligible=False,
                                          mr_title='hr/hr_interview_schedule: x',
                                          web_url='http://gitlab.example.invalid/x/-/merge_requests/%d'
                                                  % iid))
            self.store.db.execute('UPDATE tasks SET project=? WHERE id=?',
                                  (json.dumps(project), task['id']))
        return self.store.get(task['id'])

    def outbox(self):
        return [dict(row) for row in self.store.db.execute(
            'SELECT id,dedup_key,reply_to,text,sent FROM outbox ORDER BY id')]


class DedupTests(_Base):
    def test_three_retries_of_one_platform_fault_alert_the_operator_once(self):
        # Three separate events for the same MR and head, as a retried review is.
        # The MR was never judged: the author sees nothing, and the repeats land
        # on one operator alert as a count.
        for index in range(3):
            task = self.mr_task(source='gitlab-mr:retry%d:2080:dev:936:%s' % (index, SHA_A))
            self.store.finish(task['id'], 'failed', ENV, [])
        self.assertEqual([], self.outbox())
        alerts = self.store.admin_alerts()
        self.assertEqual(1, len(alerts))
        self.assertEqual('platform_fault', alerts[0]['stage'])
        self.assertEqual('recoverable_platform_fault', alerts[0]['problem'])
        self.assertEqual(3, alerts[0]['occurrences'])

    def test_a_different_outcome_at_the_same_head_is_delivered(self):
        first = self.mr_task()
        self.store.finish(first['id'], 'failed', ENV, [])
        second = self.mr_task(source='gitlab-mr:webhook:2080:dev:936:%s' % SHA_A)
        self.store.finish(second['id'], 'timed_out', 'team execution timeout', [])
        keys = [row['dedup_key'] for row in self.outbox()]
        self.assertEqual(1, len(keys))
        self.assertIn('timed_out', keys[0])
        # The platform fault went to the operator line, never to the channel.
        self.assertEqual(['recoverable_platform_fault'],
                         [alert['problem'] for alert in self.store.admin_alerts()])

    def test_a_new_head_platform_fault_still_stays_off_the_channel(self):
        # Both heads never got judged. Nothing reaches the author, and the
        # operator line keeps one alert for the same problem on this MR while
        # carrying the newest head so the operator retries against it.
        first = self.mr_task(head=SHA_A)
        self.store.finish(first['id'], 'failed', ENV, [])
        second = self.mr_task(head=SHA_B)
        self.store.finish(second['id'], 'failed', ENV, [])
        self.assertEqual([], self.outbox())
        alerts = self.store.admin_alerts()
        self.assertEqual(1, len(alerts))
        self.assertEqual(2, alerts[0]['occurrences'])
        self.assertEqual(SHA_B, alerts[0]['payload']['head'])

    def test_the_notice_is_not_filed_under_another_mrs_thread(self):
        task = self.mr_task()
        self.store.finish(task['id'], 'failed', REAL, [])
        route = json.loads(self.outbox()[0]['reply_to'])
        self.assertEqual('chan', route['channel_id'])
        self.assertNotIn('root_id', route)

    def test_a_retry_can_queue_the_same_outcome_again(self):
        task = self.mr_task()
        self.store.finish(task['id'], 'failed', REAL, [])
        self.assertEqual(1, len(self.outbox()))
        self.store.retry(task['id'], SHA_A,
                         live_mr={'state': 'opened', 'sha': SHA_A,
                                  'target_branch': 'dev', 'project_id': 2080})
        # The superseded attempt's unsent row is removed, not flagged sent: if the
        # retry fails the same way that one notice must still be able to go out.
        self.assertEqual([], self.store.outbox_pending())
        self.store.claim()
        self.store.finish(task['id'], 'failed', REAL, [])
        rows = self.outbox()
        self.assertEqual(1, len(rows))
        self.assertEqual('notice:p:936:aaaaaaaaaaaa:failed', rows[0]['dedup_key'])


class UnadoptedVerdictTests(_Base):
    def test_a_pass_inside_a_failed_attempt_is_not_published_as_the_result(self):
        task = self.mr_task()
        self.store.finish(task['id'], 'failed', PASS_SUMMARY, [])
        text = self.outbox()[0]['text']
        self.assertNotIn('ROUTER_REVIEW: PASS', text)
        self.assertNotIn('router-handoff', text)
        self.assertNotIn('"verdict"', text)
        self.assertIn('未被采纳', text)
        self.assertIn('完整记录：/diag report ' + task['id'], text)
        self.assertIn('failed', text.splitlines()[0])

    def test_a_failure_without_a_verdict_keeps_its_own_words(self):
        task = self.mr_task()
        self.store.finish(task['id'], 'failed', 'router: reviewer wrote no handoff', [])
        text = self.outbox()[0]['text']
        self.assertIn('reviewer wrote no handoff', text)
        self.assertNotIn('未被采纳', text)


class AdmissionRefusalTests(_Base):
    def test_an_author_scope_refusal_is_an_operator_alert_not_a_channel_notice(self):
        task = self.mr_task()
        self.store.finish(task['id'], 'failed', REFUSAL, [])
        self.assertEqual([], self.outbox())
        alerts = self.store.admin_alerts()
        self.assertEqual(1, len(alerts))
        self.assertEqual('prepare_refused', alerts[0]['stage'])
        self.assertEqual('authority_refused', alerts[0]['problem'])
        kinds = [row[0] for row in self.store.db.execute(
            'SELECT kind FROM events WHERE task_id=?', (task['id'],))]
        self.assertIn('notice_suppressed', kinds)

    def test_the_same_refusal_counts_once_and_never_reaches_the_channel(self):
        for source in ('gitlab-mr:a:2080:dev:936:' + SHA_A,
                       'gitlab-mr:b:2080:dev:936:' + SHA_A):
            task = self.mr_task(source=source)
            self.store.finish(task['id'], 'failed', REFUSAL, [])
        alerts = self.store.admin_alerts()
        self.assertEqual(1, len(alerts))
        self.assertEqual(2, alerts[0]['occurrences'])
        self.assertEqual([], self.outbox())

    def test_the_alert_states_the_gate_and_carries_no_host_path(self):
        task = self.mr_task()
        self.store.finish(task['id'], 'failed',
                          REFUSAL + " (snapshot %s/state/tree.json)" % HOST, [])
        alert = self.store.admin_alerts()[0]
        text = render(alert, self.store)
        self.assertIn('策略/授权门禁拒绝', text)
        self.assertIn('审核未执行', text)
        self.assertIn('准备阶段（准入被拒，审核未执行）', text)
        self.assertIn('submit-mr', text)
        self.assertNotIn(HOST, text)
        self.assertNotIn('改 title', text)
        self.assertNotIn('环境异常', text)


class PlatformFaultNoticeTests(_Base):
    def test_the_author_sees_nothing_and_the_operator_alert_is_scrubbed(self):
        task = self.mr_task()
        self.store.finish(task['id'], 'failed',
                          ENV + ' (snapshot %s/state/tree.json)' % HOST, [])
        self.assertEqual([], self.outbox())
        alert = self.store.admin_alerts()[0]
        text = render(alert, self.store)
        self.assertIn('平台可恢复故障', text)
        self.assertIn('只在维护线告警', text)
        self.assertIn('作者无需处理', text)
        # The old channel copy promised '只有 push 新 commit'; the author is
        # no longer told anything, so that promise must not survive here.
        self.assertNotIn('push 新 commit', text)
        self.assertNotIn(HOST, text)


class HostPathRedactionTests(unittest.TestCase):
    def test_host_paths_are_redacted(self):
        text = redact("cp %s/x/.git/index -> C:\\Users\\me\\repo" % HOST)
        self.assertNotIn(HOST, text)
        self.assertNotIn('C:\\Users', text)
        self.assertIn('[REDACTED-PATH]', text)

    def test_repository_relative_and_container_paths_survive(self):
        text = redact('see hr/hr_interview_schedule/x.py:12 and /evidence/input/trial.diff')
        self.assertIn('hr/hr_interview_schedule/x.py:12', text)
        self.assertIn('/evidence/input/trial.diff', text)


if __name__ == '__main__':
    unittest.main()
