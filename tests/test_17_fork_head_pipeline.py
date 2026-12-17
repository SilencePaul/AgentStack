"""A fork pipeline can belong to the source project even when the target lists none."""
import unittest

from router import gitlab_mr_merge as gm
from router.bug_clients import RemoteError

SHA = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
OTHER = 'e' * 40
TARGET_PID = 2080
FORK_PID = 3001


def fork_mr(**over):
    """MR payload for GET /projects/2080/merge_requests/501."""
    mr = {'state': 'opened', 'target_branch': 'dev', 'sha': SHA,
          'merge_status': 'can_be_merged', 'project_id': TARGET_PID,
          'target_project_id': TARGET_PID, 'source_project_id': FORK_PID,
          'head_pipeline': {'id': 40001, 'iid': 134, 'project_id': FORK_PID,
                            'status': 'failed', 'sha': SHA,
                            'source': 'merge_request_event'}}
    mr.update(over)
    return mr


def cfg(sha=SHA):
    c = gm.OpsConfig({'enabled': True, 'baseline': 'dev', 'project_id': TARGET_PID,
                      'gitlab_url': 'https://gitlab.invalid',
                      'project_path': 'example/demo-apps'})
    c._intent_head = sha
    return c


class Client:
    def __init__(self, mr, pipeline=None, jobs='unreadable'):
        self._mr = dict(mr)
        self._pipeline = pipeline
        self._jobs = jobs
        self.merged = []
        self.notes = []
        self.job_reads = []

    def mr(self, iid):
        return dict(self._mr)

    def pipeline(self, iid):
        if isinstance(self._pipeline, RemoteError):
            raise self._pipeline
        return self._pipeline

    def pipeline_jobs(self, project_id, pipeline_id):
        self.job_reads.append((project_id, pipeline_id))
        if self._jobs == 'unreadable':
            return None
        if self._jobs == 'readable':
            return [{'name': 'fe-quality-gate', 'status': 'failed'},
                    {'name': 'validate-contracts', 'status': 'success'}]
        return []

    def note(self, iid, text, key):
        self.notes.append((iid, text, key))

    def merge(self, iid, sha):
        self.merged.append((iid, sha))
        return {'state': 'merged'}

    def update_title(self, iid, title):
        return {'title': title}


def gate(mr, **kw):
    return gm._gate_status(Client(mr, **kw), int(mr.get('iid') or 501), cfg(mr['sha']))


class ForkHeadPipelineResolution(unittest.TestCase):
    def test_same_sha_fork_failed_blocks_and_names_the_real_pipeline(self):
        action, detail = gate(fork_mr())
        self.assertEqual('block', action)
        self.assertIn('pipeline=failed', detail)
        self.assertNotIn('pipeline 缺失', detail)
        for token in ('3001', '40001', '134', 'fork', 'mr_payload.head_pipeline'):
            self.assertIn(token, detail)

    def test_unreadable_failed_jobs_are_a_technical_evidence_gap(self):
        action, detail = gate(fork_mr(), jobs='unreadable')
        self.assertEqual('block', action)
        self.assertIn('不可读', detail)
        self.assertIn('技术证据缺口', detail)
        self.assertNotIn('PASS', detail.replace('判 PASS', ''))

    def test_readable_failed_jobs_name_the_failing_job(self):
        action, detail = gate(fork_mr(), jobs='readable')
        self.assertEqual('block', action)
        self.assertIn('fe-quality-gate', detail)

    def test_absent_head_pipeline_is_reported_as_absent_not_elsewhere(self):
        mr = fork_mr(head_pipeline=None)
        action, detail = gate(mr, pipeline=None)
        self.assertEqual('block', action)
        self.assertIn('pipeline 缺失', detail)
        self.assertIn('head_pipeline=null', detail)
        self.assertIn('未取得同 SHA 本地完整等价证据', detail)
        self.assertIn('不视为通过', detail)

    def test_fork_pipeline_never_authorizes_a_write_even_when_green(self):
        mr = fork_mr(head_pipeline=dict(fork_mr()['head_pipeline'], status='success'))
        action, detail = gate(mr)
        self.assertEqual('block', action)
        self.assertIn('不扩大代推/合并信任范围', detail)

    def test_wrong_project_pipeline_is_a_safe_block(self):
        mr = fork_mr(head_pipeline=dict(fork_mr()['head_pipeline'], project_id=9999))
        action, detail = gate(mr, pipeline=None)
        self.assertEqual('block', action)
        self.assertIn('归属项目无法绑定', detail)

    def test_stale_pipeline_sha_is_a_safe_block(self):
        mr = fork_mr(head_pipeline=dict(fork_mr()['head_pipeline'], sha=OTHER))
        action, detail = gate(mr)
        self.assertEqual('block', action)
        self.assertIn('过期 pipeline', detail)

    def test_unknown_pipeline_status_is_a_safe_block(self):
        mr = fork_mr(head_pipeline=dict(fork_mr()['head_pipeline'], status='blocked'))
        action, detail = gate(mr)
        self.assertEqual('block', action)
        self.assertIn('状态未知', detail)

    def test_association_endpoint_404_blocks_instead_of_raising(self):
        mr = fork_mr(head_pipeline=None)
        action, detail = gate(mr, pipeline=RemoteError(404))
        self.assertEqual('block', action)
        self.assertIn('pipeline 缺失', detail)

    def test_target_domain_pipeline_hard_gate_unchanged(self):
        mr = fork_mr(head_pipeline=dict(fork_mr()['head_pipeline'],
                                        project_id=TARGET_PID, status='success'))
        self.assertEqual('merge', gate(mr)[0])
        inflight = fork_mr(head_pipeline=dict(fork_mr()['head_pipeline'],
                                              project_id=TARGET_PID, status='running'))
        self.assertEqual('defer', gate(inflight)[0])


class AdvanceNeverMergesAFork(unittest.TestCase):
    def test_blocked_stage_and_no_privileged_write(self):
        import tempfile
        from pathlib import Path
        from router.store import Store
        from router import gitlab_mr_merge as mod
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / 'apps.tsv').write_text('d365\tsales/d365-nano\n', encoding='utf-8')
        store = Store(root / 'router.sqlite3')
        self.addCleanup(store.close)
        conf = gm.OpsConfig({'enabled': True, 'baseline': 'dev', 'project_id': TARGET_PID,
                             'gitlab_url': 'https://gitlab.invalid',
                             'project_path': 'example/demo-apps',
                             'clone_ops': str(root / 'clone'), 'wt_root': str(root / 'wt'),
                             'apps_tsv': str(root / 'apps.tsv'), 'app_column': 1,
                             'path_column': 2, 'cooldown_s': 0, 'dev_pipeline_wait_s': 300,
                             'app_teams': {'d365': {'team_id': 't', 'dir_prefix': 'sales/d365-nano',
                                                    'test_command': ['true']}}},
                            package_root=str(root))
        intent = {'iid': 501, 'sha': SHA, 'target': 'dev', 'project_id': TARGET_PID,
                  'team_id': 't', 'app_key': 'd365', 'stage': 'queued',
                  'source_key': 'sk-501', 'reply': {'channel_id': 'c', 'root_id': 'r',
                                                     'team': 't'}, 'updated_at': 0}
        client = Client(fork_mr())
        out = mod.advance(store, 'sk-501', intent, conf, client)
        self.assertEqual('blocked', out['stage'])
        self.assertEqual([], client.merged)
        self.assertIn('pipeline=failed', out['reason'])


if __name__ == '__main__':
    unittest.main()
