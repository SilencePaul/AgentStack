"""One reviewed SHA, one report note, one summary; retries never duplicate either."""
import json
import tempfile
import threading
import unittest
from pathlib import Path

from router.bug_clients import RemoteError
from router.gitlab_notes import (Notes, NotesHeadDrift, NotesIdentityError, marker)
from router.mm import MAX_POST_CHARS
from router.notice_text import clip_items, clip_lines, post_budget
from router import report_publish
from router.cli import deliver_pending
from router.store import Store

SHA = 'd' * 40


def report(items=3):
    out = ['ROUTER_REVIEW: BLOCKED', '', '## 审核结论', '', '被审提交 %s 结论 BLOCKED。' % SHA[:7]]
    out += ['', '## 需要作者处理']
    for index in range(1, items + 1):
        out += ['', '%d. `src/x.py:%d` — 位置 %d' % (index, 100 + index, index),
                '   触发：作者操作 %d。' % index,
                '   证据：日志第 %d 行。' % index,
                '   影响：第 %d 项功能不可用。' % index,
                '   建议：修正第 %d 项。' % index]
    return '\n'.join(out)


class FakeNotes(Notes):
    """In-memory GitLab: identity, MR read, notes list/create/update/read-back."""

    def __init__(self, head=SHA, me=None, rows=None, state='opened',
                 fail_post=None, apply_then_fail=False, head_after=None):
        super().__init__('http://gitlab.invalid', 'read-token', 'write-token',
                         expected_user_id=299, expected_username='user001')
        self.head, self.me = head, me or {'id': 299, 'username': 'user001'}
        self.rows = list(rows or [])
        self.state, self.fail_post, self.apply_then_fail = state, fail_post, apply_then_fail
        self.head_after, self.mr_reads, self.next_id = head_after, 0, 900
        self.calls = []

    def _http(self, method, path, token, body=None):
        self.calls.append((method, path.split('?')[0], body))
        if path == '/user':
            return dict(self.me)
        if path.endswith('/merge_requests/916'):
            self.mr_reads += 1
            sha = (self.head_after if (self.head_after and self.mr_reads >= 2)
                   else self.head)
            return {'sha': sha, 'state': self.state, 'target_branch': 'dev',
                    'web_url': 'http://gitlab.invalid/mr/916', 'title': '调整示例列'}
        if method == 'GET' and '/notes?' in path:
            return list(self.rows) if 'page=1' in path else []
        if method == 'GET' and '/notes/' in path:
            note_id = int(path.rsplit('/', 1)[1])
            return next(row for row in self.rows if row['id'] == note_id)
        if method == 'POST':
            if self.fail_post:
                raise self.fail_post
            note = {'id': self.next_id, 'body': body['body'].rstrip('\n'),
                    'author': dict(self.me), 'system': False}
            self.next_id += 1
            self.rows.append(note)
            if self.apply_then_fail:
                raise self.apply_then_fail
            return note
        if method == 'PUT':
            note_id = int(path.rsplit('/', 1)[1])
            for row in self.rows:
                if row['id'] == note_id:
                    row['body'] = body['body'].rstrip('\n')
                    return row
            raise AssertionError('unknown note')
        raise AssertionError((method, path))

    def writes(self):
        return [c for c in self.calls if c[0] in ('POST', 'PUT')]


def make_task(store, root, summary=None, status='review_blocked', reply=None):
    root = Path(root)
    (root / 'repo').mkdir(exist_ok=True)
    store.add_project('hr-interview-schedule', root / 'repo')
    task = store.submit('hr-interview-schedule', '评审',
                        source_key='gitlab-mr:AgentStack:2080:dev:916:' + SHA,
                        reply_to=reply or {'channel_id': 'c', 'root_id': 'r',
                                           'mention_id': 'mm-user',
                                           'final_only': True, 'mr_iid': 916})
    with store.transaction():
        project = dict(store.get(task['id'])['project'])
        project['mr_review'] = {'project_id': 2080, 'iid': 916, 'head': SHA,
                                'base': 'b' * 40, 'target': 'dev',
                                'mr_title': '调整示例列',
                                'web_url': 'http://gitlab.invalid/mr/916'}
        store.db.execute('UPDATE tasks SET project=? WHERE id=?',
                         (json.dumps(project, ensure_ascii=False), task['id']))
    store.report_comment_projects = {2080}
    store.finish(task['id'], status, summary if summary is not None else report(), [])
    return store.get(task['id'])


SETTINGS = {'enabled': True, 'project_ids': [2080], 'expected_user_id': 299,
            'expected_username': 'user001', 'url': 'http://gitlab.invalid',
            'project_path': 'example/demo-apps', 'banner': ''}


class ClipBoundaryTests(unittest.TestCase):
    def test_single_item_is_not_marked_when_nothing_is_omitted(self):
        self.assertEqual('完整的一条问题', clip_items(['完整的一条问题'], 6000))

    def test_fitting_text_is_returned_verbatim(self):
        text = 'x' * 100 + '\ny'
        self.assertEqual(text, clip_lines(text, len(text)))

    def test_marker_counts_inside_the_budget(self):
        clipped = clip_lines('x' * 100 + '\ny', 100)
        self.assertLessEqual(len(clipped), 100)
        self.assertIn('已省略', clipped)

    def test_long_single_line_keeps_a_marked_head(self):
        clipped = clip_lines('中' * 5000, 300)
        self.assertLessEqual(len(clipped), 300)
        self.assertIn('已省略', clipped)

    def test_final_post_with_suffix_and_mention_fits(self):
        key = 'report-mm:2080:916:' + SHA[:12]
        body = clip_lines('行内容\n' * 9000, post_budget(key) - 100)
        final = '@user001 ' + body + '\n\n[router-delivery:' + key + ']'
        self.assertLessEqual(len(final), MAX_POST_CHARS)


class PublishNoteTests(unittest.TestCase):
    def test_identity_mismatch_writes_nothing(self):
        notes = FakeNotes(me={'id': 1, 'username': 'someone'})
        with self.assertRaises(NotesIdentityError):
            notes.publish(2080, 916, SHA, report_publish.compose_comment(
                {'id': 't', 'attempt': 1, 'status': 'review_blocked', 'summary': report()},
                {'project_id': 2080, 'iid': 916, 'head': SHA}, SETTINGS))
        self.assertEqual([], notes.writes())

    def test_head_drift_before_publish_writes_nothing(self):
        notes = FakeNotes(head='e' * 40)
        with self.assertRaises(NotesHeadDrift):
            notes.publish(2080, 916, SHA, report_publish.compose_comment(
                {'id': 't', 'attempt': 1, 'status': 'review_blocked', 'summary': report()},
                {'project_id': 2080, 'iid': 916, 'head': SHA}, SETTINGS))
        self.assertEqual([], notes.writes())

    def test_head_change_during_publish_is_reported(self):
        notes = FakeNotes(head_after='f' * 40)
        with self.assertRaises(NotesHeadDrift):
            notes.publish(2080, 916, SHA, report_publish.compose_comment(
                {'id': 't', 'attempt': 1, 'status': 'review_blocked', 'summary': report()},
                {'project_id': 2080, 'iid': 916, 'head': SHA}, SETTINGS))
        self.assertEqual(1, len([c for c in notes.writes() if c[0] == 'POST']))

    def test_rerun_reuses_the_same_note(self):
        notes = FakeNotes()
        body = report_publish.compose_comment(
            {'id': 't', 'attempt': 1, 'status': 'review_blocked', 'summary': report()},
            {'project_id': 2080, 'iid': 916, 'head': SHA}, SETTINGS)
        first = notes.publish(2080, 916, SHA, body)
        second = notes.publish(2080, 916, SHA, body)
        self.assertEqual('created', first['action'])
        self.assertEqual('unchanged', second['action'])
        self.assertEqual(first['note_id'], second['note_id'])
        self.assertEqual(1, len([c for c in notes.writes() if c[0] == 'POST']))

    def test_changed_body_updates_the_same_note(self):
        notes = FakeNotes()
        base = {'id': 't', 'attempt': 1, 'status': 'review_blocked', 'summary': report()}
        spec = {'project_id': 2080, 'iid': 916, 'head': SHA}
        first = notes.publish(2080, 916, SHA, report_publish.compose_comment(base, spec, SETTINGS))
        again = dict(base, summary=report() + '\n\n补充：重跑后的新证据。')
        second = notes.publish(2080, 916, SHA, report_publish.compose_comment(again, spec, SETTINGS))
        self.assertEqual('updated', second['action'])
        self.assertEqual(first['note_id'], second['note_id'])
        self.assertEqual(1, len(notes.rows))

    def test_trailing_newline_is_normalized_like_gitlab(self):
        notes = FakeNotes()
        body = report_publish.compose_comment(
            {'id': 't', 'attempt': 1, 'status': 'review_blocked', 'summary': report()},
            {'project_id': 2080, 'iid': 916, 'head': SHA}, SETTINGS) + '\n'
        first = notes.publish(2080, 916, SHA, body)
        second = notes.publish(2080, 916, SHA, body)
        self.assertEqual('created', first['action'])
        self.assertEqual('unchanged', second['action'])
        self.assertEqual(first['body_sha256'], second['body_sha256'])
        self.assertEqual(1, len(notes.rows))
        self.assertEqual(1, len([c for c in notes.writes() if c[0] == 'POST']))

    def test_lost_response_does_not_duplicate(self):
        notes = FakeNotes(apply_then_fail=RemoteError())
        base = {'id': 't', 'attempt': 1, 'status': 'review_blocked', 'summary': report()}
        spec = {'project_id': 2080, 'iid': 916, 'head': SHA}
        with self.assertRaises(RemoteError):
            notes.publish(2080, 916, SHA, report_publish.compose_comment(base, spec, SETTINGS))
        second = notes.publish(2080, 916, SHA, report_publish.compose_comment(base, spec, SETTINGS))
        self.assertEqual('unchanged', second['action'])
        self.assertEqual(1, len(notes.rows))


class PublishCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.task = make_task(self.store, self.tmp.name)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_finish_parks_the_status_line(self):
        self.assertEqual([], self.store.outbox_pending())
        self.assertTrue(self.store.meta(report_publish.defer_key(self.task['id'], 0)))

    def test_comment_then_one_summary_and_no_duplicate_on_retry(self):
        notes = FakeNotes()
        result = report_publish.publish_pending(
            self.store, notes, deliver_from_outbox(self.store, []),
            settings_now=SETTINGS)[0]
        self.assertEqual('created', result['note'])
        self.assertEqual(SHA, result['head_after'])
        self.assertEqual(1, len(notes.rows))
        body = notes.rows[0]['body']
        self.assertIn(marker(2080, 916, SHA), body)
        self.assertIn(SHA, body)
        for row in report_publish.actionable_items(report()):
            self.assertIn(row, body)
        # The row, not the returned list, is the delivery receipt.
        row = self.store.outbox_by_key(result['mm_key'])
        self.assertTrue(row['sent'])
        self.assertEqual([], self.store.outbox_pending())
        self.assertIn(result['note_url'], row['text'])
        self.assertIn(SHA, row['text'])
        self.assertIn('问题 3 项', row['text'])
        self.assertIn('BLOCKED', row['text'])
        self.assertLessEqual(len(row['text']) + len('\n\n[router-delivery:' + row['dedup_key'] + ']')
                             + 64, MAX_POST_CHARS)
        again = report_publish.publish_pending(
            self.store, notes, deliver_from_outbox(self.store, []), settings_now=SETTINGS)
        self.assertEqual([], again)
        self.assertEqual(1, len(notes.rows))
        self.assertEqual([], self.store.outbox_pending())

    def test_summary_failure_keeps_the_comment_and_the_pending_row(self):
        notes = FakeNotes()
        result = report_publish.publish_pending(
            self.store, notes, lambda key: [RuntimeError('mm down')],
            settings_now=SETTINGS)[0]
        self.assertFalse(result['mm_delivered'])
        self.assertEqual(1, len(notes.rows))
        self.assertEqual(1, len(self.store.outbox_pending()))
        retried = report_publish.publish_pending(
            self.store, notes, deliver_from_outbox(self.store, []),
            settings_now=SETTINGS)[0]
        self.assertTrue(retried['mm_delivered'])
        self.assertEqual('sent', retried['mm_state'])
        self.assertEqual(1, len(notes.rows))          # the comment is reused, not rewritten
        self.assertEqual([], self.store.outbox_pending())

    def test_head_drift_blocks_and_alerts_without_summary(self):
        notes = FakeNotes(head='e' * 40)
        result = report_publish.publish_pending(
            self.store, notes, lambda key: [], settings_now=SETTINGS)[0]
        self.assertEqual('blocked', result['note'])
        self.assertEqual('report_head_drift', result['problem'])
        self.assertEqual([], self.store.outbox_pending())
        self.assertTrue(self.store.meta(report_publish.fail_key(2080, 916, SHA)))
        self.assertTrue(self.store.admin_alerts())

    def test_identity_failure_blocks_without_writing(self):
        notes = FakeNotes(me={'id': 7, 'username': 'stranger'})
        result = report_publish.publish_pending(
            self.store, notes, lambda key: [], settings_now=SETTINGS)[0]
        self.assertEqual('report_identity', result['problem'])
        self.assertEqual([], notes.writes())
        self.assertEqual([], self.store.outbox_pending())

    def test_dry_run_writes_nothing_and_enqueues_nothing(self):
        notes = FakeNotes()
        result = report_publish.publish_pending(
            self.store, notes, None, settings_now=SETTINGS, dry_run=True)[0]
        self.assertEqual('dry-run', result['note'])
        self.assertEqual([], notes.writes())
        self.assertEqual([], self.store.outbox_pending())


class FormalReportTests(unittest.TestCase):
    """What the reader sees: real issues only, no fixtures, no silent loss."""

    SPEC = {'project_id': 2080, 'iid': 916, 'head': SHA}
    TASK = {'id': 't', 'attempt': 1, 'status': 'review_blocked', 'summary': ''}

    def body(self, summary, status='review_blocked'):
        task = dict(self.TASK, summary=summary, status=status)
        return report_publish.compose_comment(task, self.SPEC, SETTINGS)

    def test_internal_markers_and_acceptance_fixtures_are_removed(self):
        summary = report() + '\n' + '\n'.join(
            '验收填充第 %03d 段：离线长度夹具' % i for i in range(20))
        summary += '\n\nsrc/x.py:101 — 验收占位问题 1\nACCEPTANCE-REPORT-TAIL-MARKER'
        body = self.body(summary)
        for noise in ('ROUTER_REVIEW:', '验收填充第', '验收占位问题',
                      'ACCEPTANCE-REPORT-TAIL-MARKER'):
            self.assertNotIn(noise, body)
        self.assertIn('## 需要作者处理', body)

    def test_every_real_issue_line_is_kept(self):
        body = self.body(report(items=4))
        for index in (1, 4):
            for piece in ('`src/x.py:%d` — 位置 %d' % (100 + index, index),
                          '触发：作者操作 %d。' % index,
                          '证据：日志第 %d 行。' % index,
                          '影响：第 %d 项功能不可用。' % index,
                          '建议：修正第 %d 项。' % index):
                self.assertIn(piece, body)
        self.assertNotIn('已省略', body)

    def test_short_pass_is_one_line_without_a_details_block(self):
        body = self.body('ROUTER_REVIEW: PASS\n\n评审通过，无阻塞项。', status='succeeded')
        self.assertIn(report_publish.SHORT_PASS, body)
        self.assertNotIn('<details', body)
        self.assertLess(len(body), 1200)

    def test_long_report_is_collapsible_but_complete(self):
        rows = ['ROUTER_REVIEW: BLOCKED', '', '## 需要作者处理', '']
        rows += ['证据行 %03d：真实内容，不得丢失。' % i for i in range(300)]
        body = self.body('\n'.join(rows))
        self.assertIn('<details>', body)
        self.assertNotIn('<details open>', body)
        self.assertIn('证据行 000', body)
        self.assertIn('证据行 299', body)
        self.assertNotIn('已省略', body)

    def test_blank_runs_and_repeated_lines_collapse(self):
        body = self.body('ROUTER_REVIEW: BLOCKED\n\n\n\n同一行\n同一行\n\n## 需要作者处理\n1. 问题')
        self.assertNotIn('\n\n\n', body)
        self.assertEqual(1, body.count('同一行'))

    def test_refined_body_replaces_the_old_filler_and_retry_keeps_it(self):
        notes = FakeNotes()
        old = self.body(report() + '\n' + '\n'.join(
            '验收填充第 %03d 段' % i for i in range(50)))
        first = notes.publish(2080, 916, SHA, old)
        short = self.body('ROUTER_REVIEW: PASS\n\n已改为简短验收说明。', status='succeeded')
        second = notes.publish(2080, 916, SHA, short)
        third = notes.publish(2080, 916, SHA, short)
        self.assertEqual('created', first['action'])
        self.assertEqual('updated', second['action'])
        self.assertEqual('unchanged', third['action'])
        self.assertEqual(first['note_id'], second['note_id'])
        self.assertEqual(1, len(notes.rows))
        self.assertIn(report_publish.SHORT_PASS, notes.rows[0]['body'])
        self.assertNotIn('验收填充第', notes.rows[0]['body'])

def deliver_from_outbox(store, posts):
    """Stand-in for cli.deliver_pending: send one pending row, mark it sent."""
    def deliver(key):
        for row in store.outbox_pending():
            if row['dedup_key'] == key:
                posts.append(key)
                store.outbox_sent(row['id'])
                return 0
        return 0
    return deliver


class ReportPairRecoveryTests(unittest.TestCase):
    """The comment and the summary complete separately; a crash between them
    must resume into exactly one comment and one summary, never into silence."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='report-pair-')
        self.store = Store(Path(self.tmp) / 'router.db')
        make_task(self.store, self.tmp)
        self.notes = FakeNotes()
        self.posts = []

    def tearDown(self):
        self.store.db.close()

    def reopen(self):
        self.store.db.close()
        self.store = Store(Path(self.tmp) / 'router.db')
        self.store.report_comment_projects = {2080}

    def cycle(self, now=None):
        return report_publish.publish_pending(
            self.store, self.notes, deliver_from_outbox(self.store, self.posts),
            settings_now=SETTINGS, now=now)

    def test_crash_before_outbox_insert_resumes_the_summary(self):
        def boom(*a, **k):
            raise RuntimeError('injected crash before durable outbox insert')
        self.store.enqueue_notice = boom
        with self.assertRaises(RuntimeError):
            self.cycle()
        del self.store.enqueue_notice
        # The comment is durable, the summary is not: the head must not be dropped.
        self.assertTrue(self.store.meta(report_publish.note_key(2080, 916, SHA)))
        self.reopen()
        result = self.cycle()
        self.assertEqual(1, len(self.notes.writes()))          # no second comment
        self.assertEqual(1, len(self.posts))                   # exactly one summary
        self.assertEqual('created', result[0]['note'])
        self.assertEqual('sent', self.store.meta(
            report_publish.summary_key(2080, 916, SHA))['state'])
        self.assertEqual([], self.cycle())                     # replay adds nothing
        self.assertEqual(1, len(self.posts))

    def test_lost_note_record_adopts_the_remote_comment_without_writing(self):
        original = self.store.set_meta

        def set_meta(key, value):
            if key.startswith('report.note:'):
                raise RuntimeError('injected crash after the comment, before its record')
            return original(key, value)
        self.store.set_meta = set_meta
        with self.assertRaises(RuntimeError):
            self.cycle()
        self.store.set_meta = original
        self.reopen()
        result = self.cycle()
        self.assertEqual(1, len(self.notes.writes()))          # POST only, never PUT
        self.assertEqual('adopted', result[0]['note'])
        self.assertEqual(1, len(self.posts))
        self.assertEqual(1, len(self.notes.rows))

    def test_lost_sent_flag_does_not_post_a_second_summary(self):
        original = self.store.set_meta

        def set_meta(key, value):
            if isinstance(value, dict) and value.get('state') == 'sent':
                raise RuntimeError('injected crash after the post, before the flag')
            return original(key, value)
        self.store.set_meta = set_meta
        with self.assertRaises(RuntimeError):
            self.cycle()
        self.store.set_meta = original
        self.assertEqual(1, len(self.posts))
        self.reopen()
        result = self.cycle()
        self.assertEqual(1, len(self.posts))                   # no duplicate post
        self.assertEqual('already-sent', result[0]['mm_state'])
        self.assertEqual('sent', self.store.meta(
            report_publish.summary_key(2080, 916, SHA))['state'])

    def test_lost_response_after_apply_is_adopted_on_the_next_cycle(self):
        self.notes.apply_then_fail = RuntimeError('gitlab read timed out after apply')
        first = self.cycle()
        self.assertEqual('blocked', first[0]['note'])
        self.assertEqual(1, len(self.notes.rows))              # applied once
        second = self.cycle(now=10 ** 10)
        self.assertEqual('adopted', second[0]['note'])
        self.assertEqual(1, len(self.notes.rows))
        self.assertEqual(1, len(self.posts))

    def test_pending_tasks_keeps_a_head_whose_summary_is_not_sent(self):
        self.cycle()
        self.assertEqual([], [t['id'] for t, _, _ in report_publish.pending_tasks(
            self.store, SETTINGS)])
        state = self.store.meta(report_publish.summary_key(2080, 916, SHA))
        self.store.set_meta(report_publish.summary_key(2080, 916, SHA),
                            dict(state, state='queued'))
        self.assertEqual(1, len(report_publish.pending_tasks(self.store, SETTINGS)))


if __name__ == '__main__':
    unittest.main()


class Sender:
    """Stand-in for mm.AiCrew: records the posts that would have been sent."""

    def __init__(self):
        self.posts = []

    def send(self, route, text, key):
        self.posts.append({'route': route, 'text': text, 'key': key})


class NoticeStateTests(unittest.TestCase):
    """A summary is only sent when its outbox row says so (r7 item 3.1).

    The production ``cli.deliver_pending`` is driven directly: a permission block,
    an existing block, a stopping service or a transport failure must all leave the
    row unsent and the stored state honest, and a cleared block must post once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')
        self.task = make_task(self.store, self.tmp.name)
        self.notes = FakeNotes()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def cycle(self, sender, stopping=None, state_version=None):
        if state_version is not None:
            self.store.set_meta('harness.state_version', state_version)
        return report_publish.publish_pending(
            self.store, self.notes,
            lambda key: deliver_pending(self.store, sender, stopping or threading.Event(),
                                        only=lambda item: item['dedup_key'] == key),
            settings_now=SETTINGS)

    def summary(self):
        return self.store.meta(report_publish.summary_key(2080, 916, SHA)) or {}

    def row(self):
        return dict(self.store.db.execute(
            'select id,dedup_key,sent from outbox order by id').fetchone())

    def clear_block(self, recovery=None):
        row = self.row()
        if recovery:
            self.store.set_meta('notice_recovery:' + row['dedup_key'],
                                {'outbox_id': row['id'], 'task_id': self.task['id'],
                                 'dedup_key': row['dedup_key']})
        self.store.db.execute('DELETE FROM metadata WHERE key=?',
                              ('outbox_blocked:%s' % row['id'],))
        self.store.db.commit()

    def test_missing_notify_grant_keeps_the_summary_blocked(self):
        sender = Sender()
        result = self.cycle(sender, state_version=1)[0]
        self.assertFalse(result['mm_delivered'])
        self.assertEqual('blocked', result['mm_state'])
        self.assertIn('notify grant missing', result['mm_reason'])
        self.assertEqual('blocked', self.summary()['state'])
        self.assertEqual([], sender.posts)
        self.assertEqual(0, self.row()['sent'])

    def test_existing_block_is_respected_until_it_is_cleared(self):
        self.cycle(Sender(), state_version=1)            # records the block
        sender = Sender()
        again = self.cycle(sender, state_version=0)[0]
        self.assertEqual('blocked', again['mm_state'])
        self.assertEqual([], sender.posts)
        self.clear_block(recovery=True)
        cleared = self.cycle(sender, state_version=1)[0]
        self.assertEqual('sent', cleared['mm_state'])
        self.assertEqual(1, len(sender.posts))
        self.assertEqual(1, self.row()['sent'])

    def test_stopping_posts_nothing_and_keeps_it_queued(self):
        stopping = threading.Event()
        stopping.set()
        result = self.cycle(Sender(), stopping=stopping)[0]
        self.assertEqual('queued', result['mm_state'])
        self.assertFalse(result['mm_delivered'])
        self.assertEqual('queued', self.summary()['state'])
        self.assertEqual(0, self.row()['sent'])

    def test_transport_failure_is_retried_not_reported_as_sent(self):
        class Boom(Sender):
            def send(self, route, text, key):
                raise RuntimeError('mm down')
        result = self.cycle(Boom())[0]
        self.assertEqual('queued', result['mm_state'])
        self.assertEqual('queued', self.summary()['state'])
        self.assertEqual(0, self.row()['sent'])
        sender = Sender()
        retried = self.cycle(sender)[0]
        self.assertEqual('sent', retried['mm_state'])
        self.assertEqual(1, len(sender.posts))

    def test_a_restart_after_a_block_still_delivers_once(self):
        self.cycle(Sender(), state_version=1)
        self.clear_block(recovery=True)
        keep = self.store
        self.store = Store(Path(self.tmp.name) / 'db.sqlite3')   # process restarted
        self.store.report_comment_projects = {2080}
        self.notes = FakeNotes(rows=self.notes.rows)
        sender = Sender()
        try:
            result = self.cycle(sender, state_version=1)[0]
            self.assertEqual('sent', result['mm_state'])
            self.assertEqual(1, len(sender.posts))
            self.assertEqual(1, self.row()['sent'])
            self.assertEqual([], self.cycle(sender, state_version=1))
            self.assertEqual(1, len(sender.posts))
        finally:
            self.store.close()
            self.store = keep
