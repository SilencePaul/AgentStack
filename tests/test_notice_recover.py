"""The audited single-row notice recovery: exact target, read back first, one send.

The cases drive the production ``cli.main`` (real argparse, real store, doubled MM
transport). What is proved: a row is only reachable when its exact task and exact
``dedup_key`` agree; an already delivered row is read back and never resent; and a
neighbouring pending row keeps its block, so nothing is released in bulk.
"""
import io
import json
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from router import cli
from router.store import Store

SHA = 'b' * 40
CHANNEL = '132fba778a49b66686bad62e8a'


class FakeClient:
    def __init__(self):
        self.sent = []

    def get(self, path):
        return {'id': '55de4c4070d52884fa85c0e7d1'}

    def send(self, route, text, key):
        self.sent.append((route.get('channel_id'), text, key))
        return {'ok': True}


class NoticeRecoverTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / 'router.sqlite3')
        self.addCleanup(self.store.close)
        self.store.set_meta('harness.state_version', 1)
        self._made = 0
        self.target = self.task()
        self.other = self.task()
        self.key = 'task:%s:attempt:3' % self.target['id']
        self.other_key = 'task:%s:attempt:1' % self.other['id']
        route = {'channel_id': CHANNEL, 'team': 'demo-team', 'mr_iid': 916}
        self.store.enqueue_notice(route, 'MR !916 @ %s · review_blocked' % SHA[:12],
                                  self.key, self.target['id'])
        self.store.enqueue_notice(route, 'MR !916 未评审', self.other_key, self.other['id'])
        (self.root / 'config.json').write_text('{}', encoding='utf-8')
        self.client = FakeClient()

    def task(self):
        # ``source_key`` is UNIQUE; each helper call must create its own row.
        self._made += 1
        return self.store.submit_snapshot(
            'hr', 'review',
            {'id': 'hr', 'path': str(self.root),
             'policy': {'actions': [], 'paused': False},
             'mr_review': {'project_id': 2080, 'iid': 916, 'head': SHA, 'target': 'dev',
                           'mr_title': 'hr/hr_interview_schedule: 示例配置页删除无用的「操作」列',
                           'web_url': 'http://gitlab.example.invalid/example/demo-apps/-/merge_requests/916'}},
            source_key='gitlab-mr:AgentStack%d:2080:dev:916:%s' % (self._made, SHA))

    def run_cli(self, *argv):
        out = io.StringIO()
        with patch.object(cli, 'transport_client', lambda config: self.client), \
                patch.object(sys, 'argv', ['router', '--config', str(self.root / 'config.json'),
                                           '--runtime', str(self.root)] + list(argv)), \
                redirect_stdout(out):
            cli.main()
        return out.getvalue()

    def rows(self):
        return {row[0]: row[1] for row in
                self.store.db.execute('SELECT dedup_key, sent FROM outbox')}

    def events(self, task_id):
        return [row[0] for row in self.store.db.execute(
            'SELECT kind FROM events WHERE task_id=? ORDER BY id', (task_id,))]

    def test_reads_back_then_delivers_exactly_that_row(self):
        printed = self.run_cli('notices-recover', '--task', self.target['id'],
                               '--key', self.key, '--reason', 'only the BLOCKED conclusion',
                               '--operator', 'user001')
        report = json.loads(printed)
        self.assertFalse(report['already_sent'])
        self.assertTrue(report['delivered'])
        self.assertEqual(916, report['readback']['iid'])
        self.assertEqual(SHA, report['readback']['head'])
        self.assertEqual(1, len(self.client.sent))
        self.assertEqual(self.key, self.client.sent[0][2])
        self.assertEqual(CHANNEL, self.client.sent[0][0])
        rows = self.rows()
        self.assertEqual(1, rows[self.key])
        self.assertEqual(0, rows[self.other_key])                  # never widened
        grant = self.store.meta('notice_recovery:' + self.key)
        self.assertEqual(self.target['id'], grant['task_id'])
        self.assertEqual('user001', grant['operator'])
        self.assertEqual(['notice_recovery_authorized', 'notice_recovered'],
                         [kind for kind in self.events(self.target['id'])
                          if kind.startswith('notice_recover')])

    def test_second_invocation_only_reads_the_row_back(self):
        self.run_cli('notices-recover', '--task', self.target['id'], '--key', self.key,
                     '--reason', 'first')
        printed = self.run_cli('notices-recover', '--task', self.target['id'], '--key', self.key,
                               '--reason', 'second')
        self.assertTrue(json.loads(printed)['already_sent'])
        self.assertEqual(1, len(self.client.sent))

    def test_already_sent_row_is_never_resent(self):
        row = [item for item in self.store.outbox_pending()
               if item['dedup_key'] == self.key][0]
        self.store.outbox_sent(row['id'])
        printed = self.run_cli('notices-recover', '--task', self.target['id'], '--key', self.key,
                               '--reason', 'late report')
        self.assertTrue(json.loads(printed)['already_sent'])
        self.assertEqual([], self.client.sent)

    def test_key_bound_to_another_task_is_refused(self):
        with self.assertRaises(ValueError):
            self.run_cli('notices-recover', '--task', self.other['id'], '--key', self.key,
                         '--reason', 'wrong task')
        self.assertEqual([], self.client.sent)
        self.assertEqual(0, self.rows()[self.key])

    def test_unknown_key_is_refused_instead_of_invented(self):
        with self.assertRaises(ValueError):
            self.run_cli('notices-recover', '--task', self.target['id'],
                         '--key', 'task:absent:attempt:9', '--reason', 'typo')
        self.assertEqual([], self.client.sent)

    def test_without_an_authorization_every_row_stays_blocked(self):
        failures = cli.deliver_pending(self.store, self.client, threading.Event())
        self.assertEqual([], failures)
        self.assertEqual([], self.client.sent)
        self.assertEqual(2, len(self.store.outbox_pending()))
        blocked = [row[0] for row in self.store.db.execute(
            "SELECT key FROM metadata WHERE key LIKE 'outbox_blocked:%'")]
        self.assertEqual(2, len(blocked))

    def test_recovering_one_row_leaves_the_neighbour_blocked(self):
        self.run_cli('notices-recover', '--task', self.target['id'], '--key', self.key,
                     '--reason', 'operator approved this one')
        cli.deliver_pending(self.store, self.client, threading.Event())
        self.assertEqual([self.key], [call[2] for call in self.client.sent])
        pending = [row['dedup_key'] for row in self.store.outbox_pending()]
        self.assertEqual([self.other_key], pending)


if __name__ == '__main__':
    unittest.main()
