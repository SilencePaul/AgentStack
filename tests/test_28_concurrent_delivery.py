"""阶段7 回归：同一投递键被两条投递循环并发处理时只投一次。

线上 !936 合并通知被发了两条（同 marker、间隔 40 ms）：业务 outbox 循环与
report-publish 循环同在本进程内 drain 同一张表，sent 标记在 send 返回后才写，
两边都能通过扫描再各发一次。夹具用会阻塞的假客户端把窗口撑开，两条线程同时
deliver_pending 必须只投一条。
"""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from router.cli import deliver_pending
from router.store import Store


class SlowClient:
    """Records every send and holds the gate open long enough to race."""

    def __init__(self, delay=0.25):
        self.delay = delay
        self.sent = []
        self.lock = threading.Lock()

    def send(self, route, text, key):
        time.sleep(self.delay)
        with self.lock:
            self.sent.append(key)
            return {'id': 'post-%d' % len(self.sent), 'channel_id': route.get('channel_id')}


class SingleDeliveryTests(unittest.TestCase):
    def _dispatch_once(self, client, store, threads=2):
        barrier = threading.Barrier(threads)
        results = []
        errors = []

        def run():
            try:
                barrier.wait(timeout=5)
                results.append(deliver_pending(store, client, threading.Event()))
            except Exception as exc:                     # noqa: BLE001 - reported below
                errors.append(exc)

        workers = [threading.Thread(target=run) for _ in range(threads)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30)
        return results, errors

    def test_two_loops_post_one_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'router.sqlite3')
            try:
                store.enqueue_notice({'channel_id': 'c-hr', 'team': 'demo-team'},
                                     '✅ MR !936 已合并进 dev', 'report-mm:2080:936:eeeeeeeeeeee')
                client = SlowClient()
                results, errors = self._dispatch_once(client, store)
                self.assertEqual(errors, [])
                self.assertEqual(len(client.sent), 1, 'one key must be posted exactly once')
                pending = store.outbox_pending()
                self.assertEqual(pending, [], 'the delivered row must be marked sent')
            finally:
                store.close()

    def test_sequential_retry_still_delivers_once(self):
        """The lock must not swallow a genuine retry after a failed attempt."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'router.sqlite3')
            try:
                store.enqueue_notice({'channel_id': 'c-hr'}, 'verdict', 'k-seq')
                flaky = SlowClient(delay=0.0)

                def fail(route, text, key):
                    flaky.sent.append('failed-attempt')
                    raise RuntimeError('transport down')

                client = type('C', (), {'send': staticmethod(fail)})()
                deliver_pending(store, client, threading.Event())
                self.assertEqual(len(store.outbox_pending()), 1, 'a failure stays pending')
                good = SlowClient(delay=0.0)
                deliver_pending(store, good, threading.Event())
                self.assertEqual(len(good.sent), 1)
                self.assertEqual(store.outbox_pending(), [])
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()
