"""合并写请求「副作用未知」后的恢复回归（r2 修复轮，2026-12-01）。

被测真实入口：``router.gitlab_mr_merge.advance`` 的 ``merging`` / ``awaiting_dev_pipeline``
/ ``deferred`` / ``queued`` 分支，以及 ``MRManager.advance_merge`` 授权链。
唯一替身是最外层 GitLab HTTP（``UncertainServer`` 进程内对象，先落服务端副作用再抛异常），
异常签名与产品客户端一致：``bug_clients.RemoteError(status=None)`` = 连接超时/响应丢失。

正确业务行为（修复前本文件必须失败，不得放宽任何门）：
  * 确定拒绝（4xx 语义响应）仍可阻塞；400/405/406/409 走既有回读；
  * 副作用未知不得写成终态 blocked 永不回读，必须持久记录未确认并经真实入口只读回读；
  * 回读仍 opened 不得立即重复写合并，处置必须明确且有界；
  * 只有 project/MR/head/target 绑定全中才认定落定；
  * 请求次数与实际副作用次数分开计数。
"""
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

from router import gitlab_mr_merge as gm
from router.bug_clients import RemoteError
from router.store import Store

SHA = 'a' * 40


class UncertainServer:
    """假 GitLab 服务端：副作用先落地，再决定如何答复客户端（响应丢失/确定拒绝/正常）。

    mode='delayed' 额外建模「服务端先接收请求、延迟才执行」：写请求只记账不立即生效，
    到第 `apply_after` 次回读才把原请求执行完——用于验证复核期间不会误发第二次写。
    """

    def __init__(self, mr):
        self.state = dict(mr)
        self.mode = 'lose'          # lose(副作用落+响应丢) | ok | deny(确定拒绝,无副作用) | delayed(先接收后延迟执行)
        self.fail_get = False       # 回读暂时失败
        self.merge_requests = 0     # 实际收到的 PUT /merge 次数
        self.merge_effects = 0      # 实际发生的合并副作用次数
        self.gets = 0
        self.reads_after_request = 0
        self.apply_after = 5        # delayed 模下，写请求后第几次回读原请求才完成
        self.pending_effect = False

    def merge(self, iid, sha):
        self.merge_requests += 1
        if self.mode == 'delayed':
            # 请求已被服务端接收，但执行入队延迟；客户端这一轮拿不到答复。
            self.pending_effect = True
            self.reads_after_request = 0
            raise RemoteError()
        if self.mode != 'deny':
            # 与真实 GitLab 一致：合并是服务端状态机动作，先改状态再答复。
            self.state.update(state='merged', sha=sha, target_branch='dev')
            self.merge_effects += 1
        if self.mode == 'lose':
            raise RemoteError()                 # 连接超时/响应丢失（status None）
        if self.mode == 'deny':
            raise RemoteError(403)              # 确定权限/策略拒绝
        return {'state': 'merged'}

    def mr(self, iid):
        self.gets += 1
        if self.pending_effect:
            self.reads_after_request += 1
            if self.reads_after_request >= self.apply_after:
                self.pending_effect = False
                self.state.update(state='merged', sha=self.state.get('sha'), target_branch='dev')
                self.merge_effects += 1
        if self.fail_get:
            raise RemoteError()
        return dict(self.state)


class Client:
    def __init__(self, server, changes=None, probe=None):
        self.server = server
        self._changes = list(changes or ['sales/d365-nano/a.py'])
        self.notes = []
        self.probe = probe          # 发出写请求那一刻的快照钩子（验证写前记账）

    def mr(self, iid):
        return self.server.mr(iid)

    def changes(self, iid):
        return list(self._changes)

    def pipeline(self, iid):
        return {'status': 'success', 'sha': SHA}

    def merge(self, iid, sha):
        if self.probe:
            self.probe()
        return self.server.merge(iid, sha)

    def note(self, iid, text, key):
        self.notes.append((iid, text, key))

    def update_title(self, iid, title):
        return {'title': title}


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'router.sqlite3'
        self.store = Store(self.db)
        self.addCleanup(self.store.close)
        (self.root / 'clone').mkdir()
        (self.root / 'apps.tsv').write_text('d365\tsales/d365-nano\n', encoding='utf-8')
        self.cfg = gm.OpsConfig({
            'enabled': True, 'baseline': 'dev', 'project_id': 2080,
            'gitlab_url': 'https://gitlab.invalid', 'project_path': 'example/demo-apps',
            'clone_ops': str(self.root / 'clone'), 'wt_root': str(self.root / 'wt'),
            'apps_tsv': str(self.root / 'apps.tsv'), 'app_column': 1, 'path_column': 2,
            'cooldown_s': 0, 'dev_pipeline_wait_s': 300,
            'app_teams': {'d365': {'team_id': 'team-d365', 'dir_prefix': 'sales/d365-nano',
                                   'test_command': ['python', '-c', 'pass']}},
        }, package_root=str(self.root))
        self.server = UncertainServer({'state': 'opened', 'target_branch': 'dev', 'sha': SHA,
                                       'merge_status': 'can_be_merged'})
        self.client = Client(self.server)
        self.write_probe = []
        self.clock = 1_800_000_000

    def seed(self, source_key, stage='merging', **over):
        intent = {'iid': 7, 'sha': SHA, 'target': 'dev', 'project_id': 2080,
                  'team_id': 'team-d365', 'app_key': 'd365', 'stage': stage,
                  'source_key': source_key, 'reply': {'channel_id': 'chan', 'root_id': 'root',
                                                      'team': 'team-d365'},
                  'mr_title': 'fix: x', 'updated_at': 0}
        intent.update(over)
        self.store.set_meta(gm._intent_key(source_key), intent)
        return intent

    def step(self, source_key):
        intent = self.store.meta(gm._intent_key(source_key))
        self.clock += 16
        with patch.object(gm.time, 'time', return_value=self.clock):
            return gm.advance(self.store, source_key, dict(intent), self.cfg, self.client)

    def reopen_store(self):
        """模拟进程重建：新 Store 实例读同一持久状态库。"""
        self.store.close()
        self.store = Store(self.db)
        self.addCleanup(self.store.close)

    def outbox(self):
        with self.store.lock:
            return self.store.db.execute('SELECT text, dedup_key, sent FROM outbox').fetchall()

    def persisted(self, source_key):
        """从同一 db 另开连接读持久态：证明记账是落盘的，不是只在内存里。"""
        probe = Store(self.db)
        try:
            return probe.meta(gm._intent_key(source_key)) or {}
        finally:
            probe.close()

    def arm_write_probe(self, source_key):
        """在真正发出写请求的那一刻快照持久态（写前不落盘就抓不到记账）。"""
        self.write_probe = []
        self.client.probe = lambda: self.write_probe.append(self.persisted(source_key))

    def expire_defer(self, source_key):
        """只推时间不真睡：让 deferred 冷却到期（产品代码强制 >=15s，真等会拖长取证）。"""
        intent = dict(self.store.meta(gm._intent_key(source_key)) or {})
        if intent.get('deferred_at'):
            intent['deferred_at'] -= 16_000
            self.store.set_meta(gm._intent_key(source_key), intent)


class LostResponseRecoveryTest(Fixture):
    def test_side_effect_persisted_then_lost_response_is_reverified_not_blocked(self):
        """服务端已合并 + 响应丢失：不得写终态 blocked 永不回读，须持久未确认并回读落定。"""
        self.seed('sk-lost')
        intent = self.step('sk-lost')          # merging -> merge() 抛 RemoteError(None)
        self.assertNotEqual('blocked', intent['stage'],
                            '副作用未知被当成确定失败：' + str(intent.get('reason')))
        self.assertEqual('awaiting_dev_pipeline', intent['stage'])
        self.assertEqual('unknown', intent.get('merge_outcome'))
        self.assertEqual(1, self.server.merge_requests)
        self.assertEqual(1, self.server.merge_effects)
        intent = self.step('sk-lost')          # 真实回读入口确认
        self.assertEqual('landed_verified', intent['stage'])
        self.assertEqual(1, self.server.merge_requests, '回读确认阶段不得重复写合并')
        self.assertEqual(1, self.server.merge_effects, '合并副作用必须仅一次')

    def test_recovery_after_rebuild_keeps_single_side_effect(self):
        """副作用已发生、客户端持久态未确认时进程中断：重建后经真实入口回读，不重复写。"""
        self.seed('sk-crash', stage='merging')
        # 建模 kill -9 落在「服务端已合并、客户端尚未落任何状态」之间：
        # 服务端状态与副作用计数直接置位，intent 持久态仍是 merging。
        self.server.state.update(state='merged', sha=SHA, target_branch='dev')
        self.server.merge_requests += 1
        self.server.merge_effects += 1
        self.reopen_store()
        intent = self.step('sk-crash')         # merging 分支合并前先只读回读 -> already
        self.assertNotEqual('blocked', intent['stage'])
        self.assertEqual(1, self.server.merge_requests, '回读已确认落定，不得再写')
        intent = self.step('sk-crash')
        self.assertEqual('landed_verified', intent['stage'])
        self.assertEqual(1, self.server.merge_effects)

    def test_read_back_failure_keeps_explicit_unconfirmed_state(self):
        """回读暂时失败：保持明确未确认，不判成功/未合并，不重复写合并。"""
        self.seed('sk-readfail')
        intent = self.step('sk-readfail')
        self.assertEqual('awaiting_dev_pipeline', intent['stage'])
        self.server.fail_get = True
        before_requests = self.server.merge_requests
        intent = self.step('sk-readfail')
        self.assertNotIn(intent['stage'], ('blocked', 'done', 'landed_verified'),
                         '回读失败被误判为终态：' + str(intent.get('reason')))
        self.assertEqual('unknown', intent.get('merge_outcome'))
        self.assertEqual(before_requests, self.server.merge_requests, '回读失败不得触发写合并')
        self.server.fail_get = False
        intent = self.step('sk-readfail')
        self.assertEqual('landed_verified', intent['stage'])

    def test_still_open_never_remerges_immediately(self):
        """回读仍 opened：不得立即重复写合并，也不得误判终态，只做有界只读复核。"""
        self.seed('sk-open')
        intent = self.step('sk-open')                          # 首次写 → 响应丢失
        self.server.state.update(state='opened')                  # 服务端其实没合
        self.server.merge_effects = 0
        gets_after_first_write = self.server.gets
        for _ in range(5):
            intent = self.step('sk-open')
            self.assertNotEqual('blocked', intent['stage'],
                                '仅因一次响应丢失就被判死：' + str(intent.get('reason')))
        self.assertLessEqual(self.server.merge_requests, 1,
                             'opened 复核窗口内不得重复写合并')
        self.assertGreater(self.server.gets, gets_after_first_write,
                           '未确认结果必须经真实入口持续只读回读，而不是原地不动')

    def test_drift_after_uncertain_is_never_claimed_as_landed(self):
        """副作用未知后回读发现 head/target 漂移：绝不认定落定（不放宽 SHA 校验）。"""
        self.seed('sk-drift')
        self.step('sk-drift')
        self.server.state.update(state='merged', sha='c' * 40)
        intent = self.step('sk-drift')
        self.assertEqual('blocked', intent['stage'])
        self.assertNotIn(intent['stage'], ('landed_verified', 'done'))
        self.assertEqual(1, self.server.merge_effects)

    def test_deterministic_rejection_still_blocks(self):
        """确定权限拒绝（403）：仍立即阻塞，不得盲目重试。"""
        self.seed('sk-deny')
        self.server.mode = 'deny'
        intent = self.step('sk-deny')
        self.assertEqual('blocked', intent['stage'])
        self.assertEqual(0, self.server.merge_effects)
        self.assertEqual(1, self.server.merge_requests)

    def test_uncertain_round_emits_no_blocked_notice_then_one_merged_notice(self):
        """未确认阶段不向作者报「未合并」；落定到 done 后只报一次「已合并」。"""
        self.seed('sk-notify')
        self.step('sk-notify')
        self.assertEqual([], [r for r in self.outbox() if '未合并' in (r[0] or '')])
        stage = 'awaiting_dev_pipeline'
        for _ in range(6):
            intent = self.step('sk-notify')
            stage = intent['stage']
            if stage == 'done':
                break
        self.assertEqual('done', stage)
        rows = [r for r in self.outbox() if '已合并进' in (r[0] or '')]
        self.assertEqual(1, len(rows))
        self.assertEqual([], [r for r in self.outbox() if '未合并' in (r[0] or '')])

    def test_bounded_reads_end_in_explicit_unconfirmed_block(self):
        """回读持续失败：达到有界上限后转「仍未确认」人工复核，绝不宣称成功或未合并。"""
        self.seed('sk-cap')
        self.step('sk-cap')
        self.server.fail_get = True
        intent = None
        for _ in range(getattr(gm, 'MERGE_UNCERTAIN_MAX_ROUNDS', 6) + 2):
            intent = self.step('sk-cap')
            if intent['stage'] == 'blocked':
                break
        self.assertEqual('blocked', intent['stage'])
        self.assertIn('未确认', str(intent.get('reason')))
        self.assertNotIn('未合并：', str(intent.get('reason')))
        self.assertEqual(1, self.server.merge_requests, '复核期间不得追加写合并')

    def test_legacy_blocked_intents_are_not_replayed(self):
        """兼容存量：已处于 blocked 的历史 intent 不被自动重放（清库/重放均禁止）。"""
        self.seed('sk-legacy', stage='blocked', reason='合并请求失败（None）', updated_at=1)
        before = self.store.meta(gm._intent_key('sk-legacy'))
        progressed = gm._run_round(self.store, self.cfg, self.client, threading.Event())
        after = self.store.meta(gm._intent_key('sk-legacy'))
        self.assertFalse(progressed)
        self.assertEqual(before['stage'], after['stage'])
        self.assertEqual(0, self.server.merge_requests)


class WriteAccountingTest(Fixture):
    """写请求记账与「结果未知不得自动再写」（fix-rev1 初查反馈第 2/3/4 条）。

    三个计数各断各的，不拿任何一个代理另一个：
      * ``server.merge_requests`` = 实际发出的 PUT /merge 请求次数；
      * ``server.merge_effects``  = 服务端真实发生的合并副作用次数；
      * ``intent['merge_writes']`` = 客户端持久记账的写请求尝试次数（不是副作用数）。
    不变量：发请求前必须持久预留；落盘后、发送前崩溃时记账可大于实际请求数。
    """

    def test_first_write_is_accounted_once_and_persisted_before_the_call(self):
        """正常首次写：记账恰 1，且在 client.merge 之前已落盘并标记「写已发起未定」。"""
        self.seed('sk-acc1')
        self.arm_write_probe('sk-acc1')
        intent = self.step('sk-acc1')
        self.assertEqual(1, self.server.merge_requests)
        self.assertEqual(1, self.server.merge_effects)
        self.assertEqual(1, int(intent.get('merge_writes') or 0),
                         '持久写次数必须等于实际写请求次数：writes=%s' % (intent.get('merge_writes'),))
        self.assertEqual(1, len(self.write_probe), '写请求应只发出一次')
        self.assertEqual(1, int(self.write_probe[0].get('merge_writes') or 0),
                         '写请求发出前必须已持久记账，否则上限只是内存计数、崩溃即丢历史')
        self.assertTrue(self.write_probe[0].get('merge_write_pending'),
                        '发出写请求前必须持久标记「已发起、结果未定」')

    def test_retry_never_double_counts_a_single_request(self):
        """一次重试只记一次：任意时刻持久写次数 == 实际请求次数（fix-rev1 在此双计）。"""
        self.cfg.dev_pipeline_wait_s = 0
        self.seed('sk-acc2')
        self.arm_write_probe('sk-acc2')
        self.step('sk-acc2')                         # 首次写：副作用落地但响应丢失
        self.server.state.update(state='opened')     # 回读始终 opened（模拟未落定）
        self.server.merge_effects = 0
        intent = None
        for _ in range(getattr(gm, 'MERGE_UNCERTAIN_MAX_ROUNDS', 6) * 4 + 8):
            self.expire_defer('sk-acc2')
            intent = self.step('sk-acc2')
            self.assertEqual(self.server.merge_requests, int(intent.get('merge_writes') or 0),
                             '同一次重试被计两次：writes=%s requests=%d'
                             % (intent.get('merge_writes'), self.server.merge_requests))
            self.assertLessEqual(self.server.merge_effects, 1, '复核不得增加合并副作用')
            if intent['stage'] == 'blocked':
                break
        self.assertEqual(1, self.server.merge_requests, '无平台幂等契约依据不得发出第二次写')

    def test_no_second_write_while_result_unconfirmed(self):
        """延迟执行链：接收请求→客户端超时→连续回读 opened→重建恢复→原请求完成。

        全程不得因一次 opened 就重发危写，也不得误报未合并；原请求完成后经回读落定。
        """
        self.cfg.dev_pipeline_wait_s = 0
        self.seed('sk-dly')
        self.server.mode = 'delayed'
        self.server.apply_after = 3
        intent = self.step('sk-dly')
        self.assertEqual(1, self.server.merge_requests)
        self.assertEqual(0, self.server.merge_effects, '服务端延迟执行期间副作用应为 0')
        self.assertEqual('unknown', intent.get('merge_outcome'))
        for _ in range(4):
            self.expire_defer('sk-dly')
            intent = self.step('sk-dly')
            self.assertEqual(1, self.server.merge_requests, 'opened 本身不能证明前次请求已结束')
            self.assertNotEqual('blocked', intent['stage'])
        self.assertEqual([], [r for r in self.outbox() if '未合并' in (r[0] or '')])
        self.reopen_store()                          # 客户端重建/恢复
        self.client = Client(self.server)
        for _ in range(getattr(gm, 'MERGE_UNCERTAIN_MAX_ROUNDS', 6) * 4 + 8):
            self.expire_defer('sk-dly')
            intent = self.step('sk-dly')
            self.assertEqual(1, self.server.merge_requests, '重建后也不得补发第二次写')
            if intent['stage'] in ('done', 'blocked'):
                break
        self.assertEqual('done', intent['stage'],
                         '原请求延迟完成须经回读落定，不得被重写或判未确认：stage=%s reason=%s'
                         % (intent['stage'], str(intent.get('reason'))[:60]))
        self.assertEqual(1, self.server.merge_effects)
        self.assertEqual(1, len([r for r in self.outbox() if '已合并进' in r[0]]))

    def test_crash_between_request_and_result_keeps_conservative_recovery(self):
        """请求已发出、结果尚未落盘的崩溃窗口：重建后只读回读，不得再发第二次写。"""
        self.seed('sk-crashwin', stage='merging', merge_writes=1, merge_write_pending=True)
        intent = self.step('sk-crashwin')
        self.assertEqual(0, self.server.merge_requests,
                         '持久态已显示有未定写请求时不得再写：requests=%d' % self.server.merge_requests)
        self.assertNotEqual('blocked', intent['stage'])
        self.assertIn(intent['stage'], ('deferred', 'awaiting_dev_pipeline'))
        self.server.state.update(state='merged', sha=SHA, target_branch='dev')
        for _ in range(4):
            self.expire_defer('sk-crashwin')
            intent = self.step('sk-crashwin')
            if intent['stage'] == 'landed_verified':
                break
        self.assertEqual('landed_verified', intent['stage'])
        self.assertEqual(0, self.server.merge_requests, '整个恢复过程零新增写请求')
        self.assertEqual(0, self.server.merge_effects, '落定证据只来自回读，不来自再写')

    def test_bounded_read_only_rounds_end_in_explicit_handoff(self):
        """连续回读 opened：只做有界只读复核，达上限转明确未确认/人工复核，不靠轮数重发。"""
        self.cfg.dev_pipeline_wait_s = 0
        self.seed('sk-cap2')
        self.step('sk-cap2')
        self.server.state.update(state='opened')
        self.server.merge_effects = 0
        intent = None
        for _ in range(getattr(gm, 'MERGE_UNCERTAIN_MAX_ROUNDS', 6) * 4 + 8):
            self.expire_defer('sk-cap2')
            intent = self.step('sk-cap2')
            self.assertEqual(1, self.server.merge_requests, '回读 opened 不能证明前次请求已结束，不得发第二次写')
            if intent['stage'] == 'blocked':
                break
        self.assertEqual('blocked', intent['stage'])
        self.assertIn('未确认', str(intent.get('reason')))
        self.assertEqual(1, int(intent.get('merge_writes') or 0))
        self.assertEqual(0, self.server.merge_effects, '未落定期间不得真正产生副作用')
        self.assertEqual([], [r for r in self.outbox() if '未合并' in (r[0] or '')],
                         '未确认收口不得播报未合并')

    def test_three_counters_stay_distinct_on_success_and_rejection(self):
        """确定成功与确定拒绝路径：请求数/副作用数/持久记账数三者不混用。"""
        self.seed('sk-cnt-deny')
        self.server2 = UncertainServer({'state': 'opened', 'target_branch': 'dev', 'sha': SHA,
                                        'merge_status': 'can_be_merged'})
        self.server2.mode = 'deny'
        gm.advance(self.store, 'sk-cnt-deny', dict(self.store.meta(gm._intent_key('sk-cnt-deny'))),
                   self.cfg, Client(self.server2))
        persisted = self.persisted('sk-cnt-deny')
        self.assertEqual((1, 0, 1), (self.server2.merge_requests, self.server2.merge_effects,
                                     int(persisted.get('merge_writes') or 0)),
                         '被确定拒绝也是「发出过一次写请求」，但副作用必须为 0')
        self.assertEqual('blocked', persisted['stage'])
        self.seed('sk-cnt-ok')
        self.server.mode = 'ok'
        intent = self.step('sk-cnt-ok')
        self.assertEqual((1, 1, 1), (self.server.merge_requests, self.server.merge_effects,
                                     int(intent.get('merge_writes') or 0)))
        self.assertNotEqual('unknown', intent.get('merge_outcome'))


class RecoveryBoundaryTest(Fixture):
    def test_pending_crash_read_failures_are_bounded(self):
        self.seed('pending', merge_writes=1, merge_write_pending=True)
        self.server.fail_get = True
        for _ in range(20):
            self.expire_defer('pending')
            try:
                self.step('pending')
            except RemoteError:
                pass
        state = self.persisted('pending')
        self.assertEqual('blocked', state['stage'])
        self.assertIn('未确认', state['reason'])
        self.assertEqual(0, self.server.merge_requests)

    def test_pending_binding_drift_does_not_report_unmerged(self):
        self.seed('drift', merge_writes=1, merge_write_pending=True)
        self.server.state['sha'] = 'b' * 40
        self.step('drift')
        notices = [r[0] for r in self.outbox()]
        self.assertTrue(notices)
        self.assertFalse(any('未合并：' in x for x in notices), str(notices))

    def test_unresolved_write_keeps_serial_slot_after_backoff_and_handoff(self):
        self.seed('first', merge_writes=1, merge_write_pending=True)
        self.step('first')
        self.seed('second', iid=8)
        self.step('second')
        self.assertEqual(0, self.server.merge_requests)
        for _ in range(20):
            self.expire_defer('first')
            self.step('first')
        self.assertEqual('blocked', self.persisted('first')['stage'])
        self.reopen_store()
        self.assertEqual('first', gm._active_merge_owner(self.store, 'second'))
        self.expire_defer('second')
        for _ in range(3):
            self.step('second')
        self.assertEqual(0, self.server.merge_requests)

    def test_pending_does_not_block_other_repository_target(self):
        self.seed('first', merge_writes=1, merge_write_pending=True)
        self.seed('other', iid=8, project_id=99)
        self.assertIsNone(gm._active_merge_owner(self.store, 'other'))

    def test_crash_after_reservation_before_send_does_not_invent_a_request(self):
        class Crash(BaseException): pass
        self.seed('reserved')
        def stop_before_send():
            raise Crash()
        self.client.probe = stop_before_send
        with self.assertRaises(Crash):
            self.step('reserved')
        self.assertEqual(0, self.server.merge_requests)
        self.assertEqual(1, self.persisted('reserved')['merge_writes'])
        self.assertTrue(self.persisted('reserved')['merge_write_pending'])
        self.reopen_store()
        self.client = Client(self.server)
        for _ in range(12):
            self.step('reserved')
        self.assertEqual('blocked', self.persisted('reserved')['stage'])
        self.assertEqual(0, self.server.merge_requests)
        self.assertFalse(any('未合并：' in r[0] for r in self.outbox()))

    def test_crash_after_server_effect_recovers_from_persisted_reservation(self):
        class Crash(BaseException): pass
        self.seed('effect')
        real_merge = self.server.merge
        def crash_after_merge(iid, sha):
            self.server.mode = 'ok'
            real_merge(iid, sha)
            raise Crash()
        self.client.merge = crash_after_merge
        with self.assertRaises(Crash):
            self.step('effect')
        self.assertTrue(self.persisted('effect')['merge_write_pending'])
        self.reopen_store()
        self.client = Client(self.server)
        for _ in range(3):
            self.step('effect')
        self.assertEqual('done', self.persisted('effect')['stage'])
        self.assertEqual((1, 1), (self.server.merge_requests, self.server.merge_effects))
        self.assertEqual(1, len([r for r in self.outbox() if '已合并进' in r[0]]))

    def test_scheduler_round_continues_to_other_repository_after_a_hold(self):
        import json
        self.seed('hold', stage='blocked', merge_outcome='unknown')
        for key, project_id in [('waiting', 2080), ('other', 99)]:
            intent = self.seed(key, stage='queued', iid=8, project_id=project_id)
            directory = self.root / key
            directory.mkdir()
            self.store.add_project(key, directory)
            task = self.store.submit(key, 'review')
            snapshot = task['project']
            snapshot.update(policy={'version': 1, 'actions': ['merge_mr', 'notify']},
                            mr_review={'iid': 8, 'project_id': project_id, 'target': 'dev', 'head': SHA})
            self.store.db.execute('UPDATE tasks SET project=?,attempt=1 WHERE id=?',
                                 (json.dumps(snapshot), task['id']))
            self.store.set_meta('mr.review:' + task['id'],
                                {'attempt': 1, 'verdict': 'PASS',
                                 'mr': {'iid': 8, 'project_id': project_id, 'target': 'dev', 'head_sha': SHA}})
            intent.update(task_id=task['id'], admission_version=1,
                          updated_at=1 if key == 'waiting' else 2)
            self.store.set_meta(gm._intent_key(key), intent)
        gm._run_round(self.store, self.cfg, self.client, threading.Event())
        self.assertEqual('deferred', self.persisted('waiting')['stage'])
        self.assertEqual('merging', self.persisted('other')['stage'])
        self.assertEqual(0, self.server.merge_requests)

    def test_read_backoff_does_not_exhaust_budget_without_time_passing(self):
        from unittest.mock import patch
        self.seed('pending', merge_writes=1, merge_write_pending=True)
        self.server.fail_get = True
        with patch.object(gm.time, 'time', return_value=1000):
            for _ in range(20):
                try:
                    gm.advance(self.store, 'pending', self.persisted('pending'), self.cfg, self.client)
                except RemoteError: pass
        self.assertEqual(1, self.server.gets)
        self.assertEqual(1, self.persisted('pending')['merge_uncertain_rounds'])


class MergeSlotScopeTest(Fixture):
    """合并槽作用域 = (project_id, target) 两维（r3-followup-20261201 补齐的正式回归）。

    既有 23 项只覆盖"换 project_id 不互阻"，没有用例证明**同仓库不同目标分支**也不互阻；
    若作用域键被收窄成只按 project_id（或只按 target），dev 的未确认写会跨分支挡住无关
    目标分支。这里两条都建在真实入口上，并带内置反向对照——守卫被改坏时必红。
    """

    def test_merge_slot_scope_is_project_plus_target(self):
        """纯作用域矩阵：只换 target 不互阻；两维全同才互阻。"""
        self.seed('holder', stage='merging', target='dev')                      # project 2080 / dev
        self.seed('same-target', stage='queued', iid=8, target='dev')
        self.seed('other-target', stage='queued', iid=9, target='release')
        self.seed('other-project', stage='queued', iid=10, project_id=999, target='dev')
        self.assertEqual('holder', gm._active_merge_owner(self.store, 'same-target'))
        self.assertIsNone(gm._active_merge_owner(self.store, 'other-target'))
        self.assertIsNone(gm._active_merge_owner(self.store, 'other-project'))
        # 反向对照：占槽者只改 target，遮挡方向必须跟着搬家（证明 target 真的参与判定）
        moved = dict(self.persisted('holder'))
        moved['target'] = 'release'
        self.store.set_meta(gm._intent_key('holder'), moved)
        self.assertIsNone(gm._active_merge_owner(self.store, 'same-target'))
        self.assertEqual('holder', gm._active_merge_owner(self.store, 'other-target'))

    def test_unresolved_write_on_other_target_does_not_stall_same_repo_merge(self):
        """行为级：同仓库的未确认写只占自己那个目标分支的槽，不挡别的目标分支推进。"""
        self.seed('hold', merge_writes=1, merge_write_pending=True, target='dev')
        # 内置反向对照：同仓库 + 同 target 必须被串行门挡住，一次合并写都不发
        self.seed('same-repo-same-target', stage='merging', iid=8, target='dev')
        blocked = self.step('same-repo-same-target')
        self.assertEqual('deferred', blocked['stage'])
        self.assertIn('串行', str(blocked.get('reason')), str(blocked))
        self.assertEqual(0, self.server.merge_requests)
        # 被测：把占槽记录只换成别的目标分支，同仓库的 dev 合并必须照常推进
        moved = dict(self.persisted('hold'))
        moved['target'] = 'release'
        self.store.set_meta(gm._intent_key('hold'), moved)
        self.seed('other-target-seeker', stage='merging', iid=9, target='dev')
        self.server.mode = 'ok'
        advanced = self.step('other-target-seeker')
        self.assertNotIn('串行', str(advanced.get('reason')), str(advanced))
        self.assertEqual(1, self.server.merge_requests)
        self.assertEqual(1, self.server.merge_effects)
        self.assertEqual('awaiting_dev_pipeline', advanced['stage'])
        self.assertEqual(1, self.persisted('other-target-seeker')['merge_writes'])
        # 未确认写始终只此一份，且没有把它误报成"未合并"
        self.assertEqual(1, self.persisted('hold')['merge_writes'])
        self.assertFalse(any('未合并：' in r[0] for r in self.outbox()), str(self.outbox()))

if __name__ == '__main__':
    unittest.main()
