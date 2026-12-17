"""HR review summary/comment must come from the validated handoff, never prose.

Covers the !959 first-head (note 12345) replay, structured vs prose conflicts,
missing/invalid/misbound handoffs, author/manual/technical classification with
maintenance-only alerts, legacy pre-handoff compatibility, a new-SHA PASS with
GitLab-read-back merge state, and outbox retry dedup. Fully offline.
"""
import json
import tempfile
import unittest
from pathlib import Path

from router import admin_alert
from router import handoff
from router import hr_handoff
from router import report_publish
from router.gitlab_notes import Notes, marker
from router.store import Store

SHA1 = 'dddddddddddddddddddddddddddddddddddddddd'
SHA2 = '3' * 40
BASE = 'b' * 40
IID = 959
TITLE = 'hr/hr_interview_schedule: 示例表格对齐'
URL = 'http://gitlab.invalid/example/demo-apps/-/merge_requests/959'
SETTINGS = {'enabled': True, 'project_ids': [2080], 'expected_user_id': 299,
            'expected_username': 'user001', 'url': 'http://gitlab.invalid',
            'project_path': 'example/demo-apps', 'banner': ''}
POLICY = {'version': 1, 'actions': ['merge_mr', 'notify'], 'require_tests': False,
          'ci_required': False, 'ci_basis': 'HR review is static; no CI gate exists',
          'allow_local_gate': False, 'required_checks': [], 'ci_jobs': [],
          'paused': False}

ITEM1 = 'SampleTable.vue:10-12 示例列宽合计 115.5%，导致溢出，请调整列宽。'
ITEM2 = 'SampleTable.vue:30-31 勾选框在窄屏被裁切，请调整边距。'

PROSE_959 = """本文审阅的 MR !959 仅一个提交（head dddddddd，仅改 `SampleTable.vue`）。

发现如下：

1. **`SampleTable.vue:10-12`（列宽百分比合计不是 100%）**
   15 列宽度求和为 115.5%。
2. **`SampleTable.vue:30-31`（勾选列被裁切）**
   窄屏下勾选框会被裁切。

未能核实：本地无 node_modules，无法实际起前端构建。

ROUTER_REVIEW: BLOCKED
"""


def review_check(sha, name='read-pinned-diff'):
    return {'name': name, 'kind': 'review', 'applicable': True,
            'command': 'read the pinned diff', 'exit_code': 0,
            'evidence': 'review notes', 'sha': sha}


def payload(task_id, *, attempt=1, iid=IID, sha=SHA1, verdict='BLOCKED',
            author=None, manual=None, technical=None, checks=None,
            ci_state=None, ci_sha='same', role='reviewer', kind='mr_review'):
    d = {
        'version': 1, 'role': role, 'kind': kind, 'task_id': task_id,
        'attempt': attempt,
        'mr': {'project_id': 2080, 'iid': iid, 'head_sha': sha, 'target': 'dev'},
        'verdict': verdict,
        'author_items': list(author or []),
        'technical_blockers': list(technical or []),
        'manual_items': list(manual or []),
        'suggestions': [],
        'checks': list(checks) if checks is not None else (
            [review_check(sha)] if verdict == 'PASS' else []),
        'ci': {'state': ci_state or ('success' if verdict == 'PASS' else 'failed'),
               'sha': sha if ci_sha == 'same' else ci_sha,
               'pipeline_id': None, 'project_id': 2080,
               'basis': 'head pipeline read back'},
    }
    if verdict == 'PASS':
        d['review'] = {'summary': 'read the pinned diff; no blocking issue',
                       'files': ['src/a.py']}
    return d


def event_for(task_id, **kw):
    data = payload(task_id, **kw)
    return {'payload': handoff.canonical(data), 'verdict': data['verdict']}


class FakeNotes(Notes):
    """In-memory GitLab: identity, MR read, notes list/create/update/read-back."""

    def __init__(self, head=SHA1, me=None, rows=None):
        super().__init__('http://gitlab.invalid', 'read-token', 'write-token',
                         expected_user_id=299, expected_username='user001')
        self.head = head
        self.me = me or {'id': 299, 'username': 'user001'}
        self.rows = list(rows or [])
        self.next_id = 900
        self.calls = []

    def _http(self, method, path, token, body=None):
        self.calls.append((method, path.split('?')[0]))
        if path == '/user':
            return dict(self.me)
        if path.endswith('/merge_requests/%s' % IID):
            return {'sha': self.head, 'state': 'opened', 'target_branch': 'dev',
                    'web_url': URL, 'title': TITLE}
        if method == 'GET' and '/notes?' in path:
            return list(self.rows) if 'page=1' in path else []
        if method == 'GET' and '/notes/' in path:
            note_id = int(path.rsplit('/', 1)[1])
            return next(row for row in self.rows if row['id'] == note_id)
        if method == 'POST':
            note = {'id': self.next_id, 'body': body['body'].rstrip('\n'),
                    'author': dict(self.me), 'system': False}
            self.next_id += 1
            self.rows.append(note)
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


def deliver_from_outbox(store, posts):
    def deliver(key):
        for row in store.outbox_pending():
            if row['dedup_key'] == key:
                posts.append(key)
                store.outbox_sent(row['id'])
                return 0
        return 0
    return deliver


def make_task(store, root, *, summary, event=None, status='review_blocked',
              policy=POLICY, sha=SHA1, iid=IID, title=TITLE,
              merge_eligible=False, attempt=1):
    root = Path(root)
    (root / 'repo').mkdir(exist_ok=True)
    if not any(p['id'] == 'hr' for p in store.projects()):
        store.add_project('hr', root / 'repo')
    task = store.submit('hr', '评审 MR',
                        source_key='gitlab-mr:AgentStack:2080:dev:%s:%s' % (iid, sha),
                        reply_to={'channel_id': 'c', 'root_id': 'r',
                                  'mention_id': 'mm-user', 'final_only': True,
                                  'mr_iid': iid})
    with store.transaction():
        project = dict(store.get(task['id'])['project'])
        project['mr_review'] = {
            'project_id': 2080, 'iid': iid, 'head': sha, 'base': BASE,
            'target': 'dev', 'mr_title': title, 'web_url': URL,
            'merge_eligible': merge_eligible}
        project['policy'] = policy
        store.db.execute('UPDATE tasks SET project=?, attempt=? WHERE id=?',
                         (json.dumps(project, ensure_ascii=False), attempt, task['id']))
    store.report_comment_projects = {2080}
    if event is not None:
        store.event(task['id'], 'review_handoff', event)
    store.finish(task['id'], status, summary, [])
    return store.get(task['id'])


class CapturingSender:
    def __init__(self):
        self.posts = []

    def send(self, route, text, key):
        self.posts.append({'route': dict(route), 'text': text, 'key': key})


class HRHandoffSummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'router.sqlite3')
        self.notes = FakeNotes()
        self.posts = []

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def cycle(self, now=None):
        return report_publish.publish_pending(
            self.store, self.notes, deliver_from_outbox(self.store, self.posts),
            settings_now=SETTINGS, now=now)

    def summary_text(self):
        return self.store.meta(report_publish.summary_key(2080, IID, SHA1))['text']

    # --- !959 note 12345 replay -------------------------------------------------
    def test_959_first_head_replay_lists_both_author_items(self):
        task = make_task(
            self.store, self.tmp.name,
            summary=PROSE_959 + '\n' + handoff.canonical(payload(
                'pending', author=[ITEM1, ITEM2])),
            event=None)
        # Bind the same canonical event to the real task id (event precedes finish).
        event_payload = payload(
            task['id'], author=[ITEM1, ITEM2])
        self.store.event(task['id'], 'review_handoff',
                         {'payload': handoff.canonical(event_payload), 'verdict': 'BLOCKED'})
        result = self.cycle()[0]
        self.assertEqual('created', result['note'])
        text = self.summary_text()
        self.assertNotIn('问题 0 项', text)
        self.assertIn('问题 2 项（作者 2／人工 0；技术故障不计入）', text)
        self.assertIn('115.5%', text)
        self.assertIn('勾选框', text)
        self.assertIn('BLOCKED', text)
        body = self.notes.rows[0]['body']
        self.assertIn('### 需要作者处理（2 项）', body)
        self.assertIn('115.5%', body)
        self.assertIn('勾选框', body)
        self.assertNotIn('问题明细提取异常', body)
        self.assertIn(marker(2080, IID, SHA1), body)
        self.assertEqual([], self.store.admin_alerts())

    # --- prose vs structured contradiction --------------------------------------
    def test_prose_contradiction_follows_structured_event(self):
        task = make_task(self.store, self.tmp.name,
                         summary='ROUTER_REVIEW: PASS\n\n所有检查通过，问题 0 项，无需处理。\n',
                         event=None)
        self.store.event(task['id'], 'review_handoff', event_for(
            task['id'], verdict='BLOCKED', author=['真实作者问题']))
        facts = report_publish.hr_facts(self.store, task,
                                        task['project']['mr_review'], SETTINGS)
        self.assertEqual('handoff', facts['mode'])
        self.assertEqual('BLOCKED', facts['verdict'])
        self.assertEqual(['真实作者问题'], facts['author_items'])
        self.cycle()
        text = self.summary_text()
        self.assertNotIn('问题 0 项', text)
        self.assertIn('问题 1 项（作者 1／人工 0；技术故障不计入）', text)
        self.assertIn('真实作者问题', text)
        self.assertIn('BLOCKED', text)
        self.assertIn('结论：BLOCKED（评审未通过，未合并）', self.notes.rows[0]['body'])

    def test_structured_author_items_are_not_taken_from_prose(self):
        task = make_task(self.store, self.tmp.name,
                         summary='ROUTER_REVIEW: BLOCKED\n\n正文额外描述：作者未修 X。\n',
                         event=None)
        self.store.event(task['id'], 'review_handoff', event_for(
            task['id'], verdict='BLOCKED', author=['结构化唯一事项']))
        self.cycle()
        text = self.summary_text()
        self.assertIn('结构化唯一事项', text)
        self.assertNotIn('作者未修 X', text)
        body = self.notes.rows[0]['body']
        self.assertIn('- 结构化唯一事项', body)
        # Prose remains available only inside the raw-report details block.
        self.assertIn('作者未修 X', body)

    # --- missing / invalid / misbound -------------------------------------------
    def test_missing_new_handoff_is_anomaly_and_never_zero_issues(self):
        task = make_task(
            self.store, self.tmp.name,
            summary='ROUTER_REVIEW: BLOCKED\n\n## 需要作者处理\n\n1. 正文里的作者问题\n')
        result = self.cycle()[0]
        self.assertEqual('created', result['note'])
        text = self.summary_text()
        self.assertIn('问题明细提取异常', text)
        self.assertNotIn('问题 0 项', text)
        self.assertNotIn('正文里的作者问题', text)
        self.assertNotIn('1. 正文里的作者问题', text)
        body = self.notes.rows[0]['body']
        self.assertIn('### 问题明细提取异常', body)
        self.assertIn('未从报告正文推断 PASS/BLOCKED 或归属事项', body)
        self.assertNotIn('### 需要作者处理', body)
        self.assertIn('原始报告正文（仅供排查，不作为结论/事项来源）', body)
        alerts = self.store.admin_alerts()
        self.assertEqual(1, len(alerts))
        self.assertEqual('report_handoff_anomaly', alerts[0]['problem'])
        self.assertEqual('report_handoff', alerts[0]['stage'])
        self.assertEqual('hr:%s:report_handoff_anomaly' % IID, alerts[0]['topic'])
        # Dedup: re-registering the same facts only bumps the counter.
        facts = report_publish.hr_facts(self.store, task,
                                        task['project']['mr_review'], SETTINGS)
        report_publish._ensure_hr_alerts(self.store, task,
                                         task['project']['mr_review'], facts)
        report_publish._ensure_hr_alerts(self.store, task,
                                         task['project']['mr_review'], facts)
        alerts = self.store.admin_alerts()
        self.assertEqual(1, len(alerts))
        self.assertGreaterEqual(alerts[0]['occurrences'], 3)
        sender = CapturingSender()
        admin_alert.deliver(self.store, sender)
        self.assertEqual(1, len(sender.posts))
        self.assertEqual('55de4c4070d52884fa85c0e7d1',
                         sender.posts[0]['route']['mention_id'])
        self.assertEqual('78a76938f5b3b34ec777c90f78',
                         sender.posts[0]['route']['channel_id'])
        self.assertIn('@user001', sender.posts[0]['text'])
        self.assertIn('问题明细提取异常', sender.posts[0]['text'])
        self.assertIn('不重审', sender.posts[0]['text'])
        self.assertEqual(1, len(self.posts))

    def test_invalid_or_misbound_event_is_anomaly(self):
        task = make_task(self.store, self.tmp.name,
                         summary='ROUTER_REVIEW: BLOCKED\n\n正文仍需作者\n',
                         event=None)
        # Event bound to another task/head is never accepted.
        self.store.event(task['id'], 'review_handoff', event_for(
            'someone-else', verdict='BLOCKED', author=['不应采信']))
        facts = report_publish.hr_facts(self.store, task,
                                        task['project']['mr_review'], SETTINGS)
        self.assertEqual('anomaly', facts['mode'])
        self.assertIn('无效或错绑', facts['anomaly'])
        self.cycle()
        text = self.summary_text()
        self.assertIn('问题明细提取异常', text)
        self.assertNotIn('不应采信', text)
        self.assertNotIn('问题 0 项', text)

    def test_malformed_event_payload_is_anomaly(self):
        task = make_task(self.store, self.tmp.name,
                         summary='ROUTER_REVIEW: PASS\n\n无问题\n', event=None)
        self.store.event(task['id'], 'review_handoff',
                         {'payload': '```router-handoff\n{not json\n```',
                          'verdict': 'PASS'})
        facts = report_publish.hr_facts(self.store, task,
                                        task['project']['mr_review'], SETTINGS)
        self.assertEqual('anomaly', facts['mode'])
        self.assertIsNone(facts['verdict'])
        self.assertFalse(report_publish._pass_with_merge(
            task, task['project']['mr_review'], facts, self.store))
        self.cycle()
        self.assertIn('问题明细提取异常', self.summary_text())

    # --- classification and technical-only alerting -----------------------------
    def test_author_manual_technical_classification_and_alert(self):
        task = make_task(self.store, self.tmp.name,
                         summary='ROUTER_REVIEW: BLOCKED\n\n正文段落\n',
                         event=None)
        self.store.event(task['id'], 'review_handoff', event_for(
            task['id'], verdict='BLOCKED', author=['作者需改 A'],
            manual=['人工判断 M'], technical=['平台依赖缺失 T']))
        self.cycle()
        text = self.summary_text()
        self.assertIn('问题 2 项（作者 1／人工 1；技术故障不计入）', text)
        self.assertIn('需作者处理（1 项）：', text)
        self.assertIn('作者需改 A', text)
        self.assertIn('需人工判断（非作者问题，1 项）：', text)
        self.assertIn('人工判断 M', text)
        self.assertIn('技术说明：1 项平台/技术故障（非作者问题，已同步维护线程 @user001）。', text)
        body = self.notes.rows[0]['body']
        self.assertIn('### 需要作者处理（1 项）', body)
        self.assertIn('### 需人工判断（非作者问题，1 项）', body)
        self.assertIn('### 技术说明（平台/环境事实，非作者问题，1 项）', body)
        self.assertIn('技术故障不计为作者问题', body)
        alerts = self.store.admin_alerts()
        self.assertEqual(1, len(alerts))
        self.assertEqual('report_technical_blockers', alerts[0]['problem'])
        self.assertEqual('hr:%s:report_technical_blockers' % IID, alerts[0]['topic'])
        rendered = admin_alert.render(alerts[0], self.store)
        self.assertIn('@user001', rendered)
        self.assertIn('非作者问题', rendered)
        self.assertIn('不重审', rendered)
        self.assertIn(TITLE, rendered)

    # --- legacy pre-handoff compatibility ---------------------------------------
    def test_legacy_report_without_handoff_keeps_prose_parsing(self):
        task = make_task(
            self.store, self.tmp.name,
            summary=('ROUTER_REVIEW: BLOCKED\n\n## 需要作者处理\n\n'
                     '1. `src/legacy.py:1` — 旧格式作者问题\n'),
            policy=None)
        facts = report_publish.hr_facts(self.store, task,
                                        task['project']['mr_review'], SETTINGS)
        self.assertEqual('legacy', facts['mode'])
        self.cycle()
        text = self.summary_text()
        self.assertIn('问题 1 项', text)
        self.assertIn('旧格式作者问题', text)
        self.assertNotIn('问题明细提取异常', text)
        self.assertEqual([], self.store.admin_alerts())
        self.assertNotIn('### 需要作者处理', self.notes.rows[0]['body'])

    # --- new SHA PASS and GitLab-read-back merge state --------------------------
    def test_new_sha_pass_and_merge_state_from_gitlab_readback(self):
        old = make_task(self.store, self.tmp.name,
                        summary=PROSE_959 + '\n' + handoff.canonical(payload(
                            'pending', author=[ITEM1, ITEM2])), event=None)
        self.store.event(old['id'], 'review_handoff', event_for(
            old['id'], verdict='BLOCKED', author=[ITEM1, ITEM2]))
        first = self.cycle()[0]
        self.assertEqual('created', first['note'])
        old_note_id = first['note_id']
        old_body = self.notes.rows[0]['body']

        # New head, same MR: PASS with merge authority, no merge result read yet.
        self.notes.head = SHA2
        new = make_task(
            self.store, self.tmp.name, summary='ROUTER_REVIEW: PASS\n通过\n',
            status='succeeded', sha=SHA2, merge_eligible=True, event=None)
        self.store.event(new['id'], 'review_handoff', event_for(
            new['id'], sha=SHA2, verdict='PASS'))
        facts = report_publish.hr_facts(self.store, new,
                                        new['project']['mr_review'], SETTINGS)
        self.assertEqual(('handoff', 'PASS'), (facts['mode'], facts['verdict']))
        self.assertTrue(report_publish._pass_with_merge(
            new, new['project']['mr_review'], facts, self.store))
        # Note-first still happens; summary parks until GitLab read-back proves merge.
        parked = [r for r in self.cycle() if r['sha'] == SHA2]
        self.assertTrue(parked, 'expected new SHA cycle result')
        self.assertEqual('awaiting-merge', parked[0]['mm_state'])
        self.assertEqual(2, len(self.notes.rows))
        body = self.notes.rows[1]['body']
        self.assertIn(marker(2080, IID, SHA2), body)
        self.assertIn(report_publish.SHORT_PASS, body)
        self.assertIn('PASS（评审通过）', body)
        # No merge claim before GitLab read-back exists.
        new_summary_key = report_publish.mm_key(2080, IID, SHA2)
        self.assertIsNone(self.store.outbox_by_key(new_summary_key))
        # GitLab read-back lands; the same cycle sends the merged wording.
        readback = '✅ MR !%s 已合并（GitLab 回读：state=merged，merged_at=2026-12-15T12:00:00Z）' % IID
        self.store.set_meta(report_publish.merge_result_key(2080, IID, SHA2),
                            {'result': 'merged', 'text': readback, 'at': 1})
        sent = [r for r in self.cycle() if r['sha'] == SHA2]
        self.assertTrue(sent)
        row = self.store.outbox_by_key(new_summary_key)
        self.assertTrue(row['sent'])
        self.assertIn('GitLab 回读', row['text'])
        self.assertIn(readback, row['text'])
        self.assertNotIn('问题 0 项', row['text'])
        # Old SHA report/summary remains untouched (no rewrite, no duplicate note).
        self.assertEqual(old_note_id, self.store.meta(
            report_publish.note_key(2080, IID, SHA1))['note_id'])
        self.assertIn('115.5%', self.store.meta(
            report_publish.summary_key(2080, IID, SHA1))['text'])
        self.assertEqual(old_body, self.notes.rows[0]['body'])
        self.assertEqual(1, len([r for r in self.notes.rows
                                 if marker(2080, IID, SHA1) in r['body']]))
        self.assertEqual(1, len([r for r in self.notes.rows
                                 if marker(2080, IID, SHA2) in r['body']]))

    def test_title_change_does_not_alter_verdict_or_items(self):
        task = make_task(self.store, self.tmp.name,
                         summary='ROUTER_REVIEW: PASS\n通过\n', status='succeeded',
                         title='新标题：PASS 无问题（只是标题）', event=None)
        self.store.event(task['id'], 'review_handoff', event_for(
            task['id'], verdict='BLOCKED', author=['标题变了也要保留事项']))
        self.cycle()
        text = self.summary_text()
        self.assertIn('新标题：PASS 无问题（只是标题）', text)
        self.assertIn('BLOCKED（评审未通过，未合并）', text)
        self.assertIn('问题 1 项（作者 1／人工 0；技术故障不计入）', text)
        self.assertIn('标题变了也要保留事项', text)

    # --- outbox retry dedup ------------------------------------------------------
    def test_outbox_retry_reuses_note_and_summary_once(self):
        task = make_task(self.store, self.tmp.name,
                         summary='ROUTER_REVIEW: BLOCKED\n\n正文\n', event=None)
        self.store.event(task['id'], 'review_handoff', event_for(
            task['id'], verdict='BLOCKED', author=['重试只发一次']))
        key = report_publish.mm_key(2080, IID, SHA1)

        def boom(_key):
            raise RuntimeError('mm down')
        first = report_publish.publish_pending(
            self.store, self.notes, boom, settings_now=SETTINGS, now=1000)[0]
        self.assertFalse(first['mm_delivered'])
        self.assertEqual(1, len(self.notes.rows))
        pending = self.store.outbox_pending()
        self.assertEqual(1, len(pending))
        first_text = pending[0]['text']
        self.assertIn('重试只发一次', first_text)
        self.assertNotIn('问题 0 项', first_text)

        second = self.cycle(now=100000)[0]
        self.assertTrue(second['mm_delivered'])
        self.assertEqual('sent', second['mm_state'])
        self.assertEqual(1, len(self.notes.rows))
        self.assertEqual(1, len(self.posts))
        rows = self.store.db.execute('SELECT dedup_key, text FROM outbox').fetchall()
        self.assertEqual(1, len(rows))
        self.assertEqual(first_text, rows[0]['text'])
        self.assertEqual([], self.cycle())
        self.assertEqual(1, len(self.posts))
        self.assertEqual(1, len(self.notes.rows))

    # --- stored canonical absence re-validation ---------------------------------
    def test_consume_stored_absence_uses_recorded_result(self):
        task_id = 'a' * 32
        absence_row = {
            'name': 'absent-old-symbol', 'kind': 'absence', 'applicable': True,
            'command': '', 'exit_code': 0, 'declared_exit_code': None,
            'evidence': '', 'sha': None, 'status': 'clean',
            'absence': {'pattern': 'oldSymbol', 'match': 'literal',
                        'paths': ['src/a.py'], 'raw_exit_code': 1,
                        'verdict': 'clean', 'matched_lines': 0, 'sample': [],
                        'tree': '/tmp/review-tree', 'tree_head': SHA1,
                        'elapsed_ms': 5},
        }
        data_payload = payload(task_id, sha=SHA1, verdict='PASS',
                               checks=[review_check(SHA1), absence_row])
        text = handoff.canonical(data_payload)
        mr = {'project_id': 2080, 'iid': IID, 'head': SHA1, 'target': 'dev'}
        view = hr_handoff.consume_stored(text, task_id=task_id, attempt=1, mr=mr,
                                      event_verdict='PASS', require_tests=False,
                                      policy=POLICY, stored=True)
        self.assertTrue(view['valid'])
        self.assertEqual('PASS', view['verdict'])
        bad = json.loads(json.dumps(absence_row))
        bad['absence']['tree_head'] = SHA2
        bad_payload = payload(task_id, sha=SHA1, verdict='PASS',
                              checks=[review_check(SHA1), bad])
        bad_view = hr_handoff.consume_stored(handoff.canonical(bad_payload),
                                          task_id=task_id, attempt=1, mr=mr,
                                          event_verdict='PASS', require_tests=False,
                                          policy=POLICY, stored=True)
        self.assertTrue(bad_view['valid'])
        self.assertIsNone(bad_view['verdict'])


if __name__ == '__main__':
    unittest.main()
