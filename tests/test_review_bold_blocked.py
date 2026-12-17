"""Regression: a bold-wrapped reviewer BLOCKED must fail closed like the bare marker.

Real !1520 ended with ``**ROUTER_REVIEW: BLOCKED**``. The supervisor only matched
the bare line, so it fell through to the generic "did not provide a passing
terminal verdict" failure, whose rendered (blockquoted) report then classified as
a technical/operator issue and dropped the four author items.

Only an exactly bold-wrapped BLOCKED for an MR reviewer is accepted; bare
markers, PASS parsing, tester handling and malformed/quoted/embedded variants
keep their original behaviour.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from router import store
from router.team import TeamWorker


AUTHOR_ITEMS = [
    '作者项一：重写 MR 标题与描述以匹配净 head',
    '作者项二：确认总任务层补充意见口径',
    '作者项三：补 BMAD 变更门禁工件',
    '作者项四：补前端收口证据（pipeline 85020 pending）',
]


def report(marker):
    return '\n'.join([
        '## Reviewer 复核报告',
        '### 需作者处理',
        *['- ' + item for item in AUTHOR_ITEMS],
        '',
        marker,
    ])


def rendered(raw):
    """Mirror worker.render_report: blockquote the model reply and append footer."""
    return ('⚠️ 未核验：本轮已返回，但未提供独立验收条件，不能认定任务完成\n'
            '模型回复（原文，不作为独立验收证据）：\n'
            + '\n'.join('> ' + line for line in raw.splitlines())
            + '\n\nProcess exit code: 0\nEvidence: test')


class RoleChild:
    instances = []

    def __init__(self, command, task, directory, event):
        self.task = task
        self.directory = directory
        self.result_summary = None
        self.result = {'status': 'reported_unverified', 'process_exit_code': 0, 'summary': ''}
        self.stopped = False
        RoleChild.instances.append(self)

    def start(self):
        self.directory.mkdir()

    def poll(self):
        return self.result

    def stop(self, reason):
        self.stopped = True


class BoldBlockedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.stamp = {'git': {'sha256': 'stable'}, 'files': {}}
        RoleChild.instances = []
        self.task = {
            'team_protocol': 1,
            'goal': 'Implement goal',
            'rules_snapshot': 'immutable',
            'project': {
                'path': str(self.root), 'timeout': 30, 'idle_timeout': 5,
                'mr_review': {'iid': 1520, 'head': 'd5439ac3', 'target': 'dev',
                              'merge_eligible': True},
            },
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _worker(self, name='run'):
        w = TeamWorker(['fake'], self.task, self.root / name, lambda *a: None, RoleChild)
        patcher = patch.object(w, '_snapshot', return_value=self.stamp)
        patcher.start()
        self.addCleanup(patcher.stop)
        return w

    def _complete(self, child, raw):
        child.result_summary = raw
        child.result = {'status': 'reported_unverified', 'process_exit_code': 0,
                        'summary': rendered(raw)}

    def _to_reviewer(self):
        w = self._worker()
        w.start()
        self._complete(w.child, 'developer 完成')
        self.assertIsNone(w.poll())
        self.assertIn('ROLE: reviewer', w.child.task['goal'])
        return w, w.child

    def _to_tester(self):
        w, reviewer = self._to_reviewer()
        self._complete(reviewer, '审阅完成\nROUTER_REVIEW: PASS')
        self.assertIsNone(w.poll())
        self.assertIn('ROLE: tester', w.child.task['goal'])
        return w, w.child

    def assert_author_block(self, result):
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(result['summary'].startswith('reviewer 评审阻塞。'),
                        result['summary'][:160])
        self.assertNotIn('did not provide a passing terminal verdict', result['summary'])
        for item in AUTHOR_ITEMS:
            self.assertIn(item, result['summary'])
        self.assertEqual(store._classify_blocked(result['summary']), 'author')
        sections, _ = store._parse_review_sections(result['summary'])
        self.assertEqual(len(sections['author']), len(AUTHOR_ITEMS))

    def assert_not_accepted(self, result):
        self.assertIsNotNone(result)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('did not provide a passing terminal verdict', result['summary'])

    def test_bold_blocked_reviewer_mr_fails_closed_as_author_block(self):
        w, reviewer = self._to_reviewer()
        self._complete(reviewer, report('**ROUTER_REVIEW: BLOCKED**'))
        self.assert_author_block(w.poll())

    def test_bare_blocked_reviewer_mr_unchanged(self):
        w, reviewer = self._to_reviewer()
        self._complete(reviewer, report('ROUTER_REVIEW: BLOCKED'))
        self.assert_author_block(w.poll())

    def test_bold_blocked_tester_still_not_accepted(self):
        w, tester = self._to_tester()
        self._complete(tester, report('**ROUTER_TEST: BLOCKED**'))
        self.assert_not_accepted(w.poll())

    def test_bold_pass_is_not_a_pass(self):
        w, reviewer = self._to_reviewer()
        self._complete(reviewer, '## 复核\n结论良好\n**ROUTER_REVIEW: PASS**')
        self.assert_not_accepted(w.poll())
        self.assertEqual(len(RoleChild.instances), 2)  # tester never started

    def test_malformed_markers_still_not_accepted(self):
        variants = [
            '> **ROUTER_REVIEW: BLOCKED**',            # quoted
            '**ROUTER_REVIEW: BLOCKED',                # unbalanced
            '***ROUTER_REVIEW: BLOCKED***',            # triple
            '结论 **ROUTER_REVIEW: BLOCKED** 完毕',    # prose-embedded
        ]
        for i, marker in enumerate(variants):
            with self.subTest(marker=marker):
                RoleChild.instances = []
                w = self._worker('run-%d' % i)
                w.start()
                self._complete(w.child, 'developer 完成')
                self.assertIsNone(w.poll())
                self._complete(w.child, report(marker))
                self.assert_not_accepted(w.poll())

    def test_bold_blocked_without_mr_review_unchanged(self):
        del self.task['project']['mr_review']
        w, reviewer = self._to_reviewer()
        self._complete(reviewer, report('**ROUTER_REVIEW: BLOCKED**'))
        self.assert_not_accepted(w.poll())
        self.assertEqual(len(RoleChild.instances), 2)  # no rework developer started


if __name__ == '__main__':
    unittest.main(verbosity=2)
