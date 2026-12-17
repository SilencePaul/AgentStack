"""One notice is one post: reduction is whole-line, nothing is cut mid-sentence."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from router.mm import AiCrew, MAX_POST_CHARS
from router.notice_text import clip_items, clip_lines
from router.store import Store

SHA = 'c' * 40


def long_report(items=2, tail=6):
    """A report shaped like the real one: per item 位置/触发/期望/实际/修正."""
    out = ['## 审核结论', '', '被审提交 %s 已核对，结论 BLOCKED。' % SHA[:7], '', '### 发现']
    for index in range(1, items + 1):
        out += ['', '%d. `src/hr_interview_schedule/routers/candidates.py:%d` — 过时指引，'
                '被本 MR 的删除动作直接变成死胡同。' % (index, 1300 + index),
                '   触发：HR 在示例管理页点「提醒」且邮件发送失败，示例页「提醒」可见。',
                '   期望：指引的补发入口存在且可用。',
                '   实际：仍提示「可在示例配置中重试」，而示例配置页已删除该入口。',
                '   修正：改为不指向示例配置页的文案，或同步保留可点入口。']
    for index in range(tail):
        out += ['', '补充第 %d 段：这一行属于正文的一部分，用于验证不会被半句切断，'
                '内容足够长以便触发按行裁剪的分支。' % index]
    return '\n'.join(out)


class ClipTests(unittest.TestCase):
    def test_boundary_is_exact(self):
        text = 'a' * 100 + '\n' + 'b' * 100
        self.assertEqual(text, clip_lines(text, len(text)))
        clipped = clip_lines(text, len(text) - 1)
        self.assertTrue(clipped.startswith('a' * 100 + '\n'))
        self.assertNotIn('b', clipped.split('\n')[1])

    def test_cut_is_on_a_line_boundary_and_counted(self):
        text = '\n'.join('行%d %s' % (i, '内容' * 20) for i in range(12))
        clipped = clip_lines(text, 200)
        head, note = clipped.rsplit('\n', 1)
        self.assertIn('已省略', note)
        source = text.split('\n')
        for line in head.split('\n'):
            self.assertIn(line, source)
        omitted = int(note.split('已省略 ')[1].split(' 行')[0])
        self.assertEqual(len(source) - len(head.split('\n')), omitted)

    def test_multibyte_chinese_is_counted_as_characters(self):
        text = '中文' * 50
        self.assertEqual(text, clip_lines(text, 100))
        self.assertNotEqual(text, clip_lines(text, 99))

    def test_items_are_withheld_whole(self):
        items = ['item-%02d %s' % (i, 'x' * 40) for i in range(10)]
        text = clip_items(items, 200)
        kept = [row for row in text.split('\n') if row.startswith('item-')]
        self.assertTrue(kept)
        self.assertEqual(kept, items[:len(kept)])
        self.assertIn('已省略', text.split('\n')[-1])

    def test_empty_items_stay_empty(self):
        self.assertEqual('', clip_items(['', '   '], 100))


class SendTests(unittest.TestCase):
    def test_oversized_notice_is_refused_not_split(self):
        client = AiCrew('unused')
        client.call = Mock(return_value={'ok': True})
        with self.assertRaises(ValueError):
            client.send({'channel_id': 'c'}, 'x' * (MAX_POST_CHARS + 1), 'k')
        client.call.assert_not_called()

    def test_composed_verdict_fits_one_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'db.sqlite3')
            (root / 'repo').mkdir()
            store.add_project('hr-interview-schedule', root / 'repo')
            task = store.submit('hr-interview-schedule', '评审',
                                source_key='gitlab-mr:hr:2080:dev:916:' + SHA,
                                reply_to={'channel_id': 'c', 'final_only': True,
                                          'mr_iid': 916})
            with store.transaction():
                project = dict(store.get(task['id'])['project'])
                project['mr_review'] = {'iid': 916, 'head': SHA, 'target': 'dev',
                                        'mr_title': '示例配置页删除无用的「操作」列',
                                        'web_url': 'http://gitlab.example/mr/916'}
                store.db.execute('UPDATE tasks SET project=? WHERE id=?',
                                 (json.dumps(project, ensure_ascii=False), task['id']))
            report = long_report()
            store.finish(task['id'], 'review_blocked', report, [])
            text = store.outbox_pending()[0]['text']
            store.close()
            # Title, verdict, reviewed SHA and the MR link survive intact.
            self.assertIn('示例配置页删除无用的「操作」列', text)
            self.assertIn('review_blocked', text)
            self.assertIn(SHA[:12], text)
            self.assertTrue(text.endswith('http://gitlab.example/mr/916'))
            self.assertLessEqual(len(text), MAX_POST_CHARS)
            # Every kept line is a whole source line: the old [:800] slice is gone.
            body = text.split('http://gitlab.example/mr/916')[0]
            for line in body.split('\n')[1:]:
                if not line:
                    continue
                self.assertIn(line, report, line)
            self.assertIn('修正：改为不指向示例配置页的文案，或同步保留可点入口。', text)
