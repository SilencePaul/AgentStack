"""Regression coverage for the outbound GitLab MR polling ingress.

``gitlab_poll`` is the replacement for the firewall-blocked webhook receiver: it
turns a per-iid head-sha change into the SAME event dict fed to
``Ingress.receive``. This suite pins the state machine that runs unattended 24x7
without touching the network, spawning a subprocess, or requiring a live GitLab:

  * seed on (re)start DRAINS the current whitelisted backlog (dedup-safe), so
    pre-existing open MRs are reviewed now instead of waiting for a future push;
  * an idle round (nothing moved) costs zero classify/feed;
  * a whitelisted head change feeds exactly one review task (action=open vs update);
  * non-whitelisted MRs stay silent, ambiguous ones surface an early warning;
  * the pairwise collision matrix (mr_audit ``!NNN`` strings) marks collided MRs --
    the bug class this module must never regress on;
  * classify / matrix failures degrade safely (retry next round, no crash).
"""
import json
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from router import gitlab_poll
from router.gitlab_ingress import Ingress
from router.gitlab_poll import (Poller, _build_event, _clash_iids, _collect_iids, _run_matrix,
                                _repo_from_project_config, _prefetch_mr_heads)
from router.store import Store

PROJECT_ID = 2080
TARGET = 'dev'
SHA1 = 'a' * 40
SHA2 = 'b' * 40


def mr(iid, sha, *, target=TARGET, project_id=PROJECT_ID, author_id=325):
    """Shape mirrors a GitLab 14.9.5 opened-MR list item: top-level sha, int iid,
    nested author object (receive() derives author_id from it)."""
    return {'iid': iid, 'target_branch': target, 'project_id': project_id, 'sha': sha,
            'author': {'id': author_id}, 'title': 't%d' % iid, 'source_branch': 'feat'}


class FakeClient:
    def __init__(self, items):
        self.project = str(PROJECT_ID)
        self.items = items
        self.changes_map = {}

    def _request(self, path):
        return self.items

    def changes(self, iid):
        return self.changes_map.get(iid, [])


class FakeOps:
    def __init__(self, client, classifications, app_teams):
        self.client = client
        self._cls = classifications
        self.enabled = True
        self.project_id = PROJECT_ID
        self.baseline = TARGET
        self.cfg = types.SimpleNamespace(app_teams=app_teams)

    def classify(self, iid):
        result = self._cls.get(iid)
        if isinstance(result, Exception):
            raise result
        return result


class FakeIngress:
    def __init__(self):
        self.calls = []

    def receive(self, name, token, event_type, event):
        self.calls.append((name, event_type, event))
        return {'task_id': 't'}


class PollerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'router.sqlite3')
        self.addCleanup(self.store.close)

    def make(self, items, classifications, apps=('d365-nano',), *, app_teams=None,
             prefixes=('sales/d365-nano',), mr_script=None, notice_reply=None):
        client = FakeClient(items)
        ops = FakeOps(client, classifications, app_teams if app_teams is not None else {})
        self.ingress = FakeIngress()
        cfg = {'secret': 's' * 32, 'project_id': PROJECT_ID, 'target_branch': TARGET,
               'mr_audit_script': mr_script}
        poller = Poller(self.store, ops, self.ingress, 'AgentStack', cfg, set(apps),
                        list(prefixes), str(self.root), notice_reply)
        self.client = client
        return poller

    # ---- seed / idle ---------------------------------------------------------
    def test_seed_drains_current_whitelisted_backlog(self):
        # First run after (re)start must FEED the open backlog (not skip-and-return),
        # otherwise pre-existing open MRs are never reviewed. receive() dedups per
        # source_key so this stays safe on restart.
        items = [mr(1391, SHA1), mr(1411, SHA2)]
        poller = self.make(items, {1391: ('d365-nano', ''), 1411: ('d365-nano', '')})
        result = poller._round()
        self.assertEqual(result['changed'], 2)
        self.assertEqual(len(self.ingress.calls), 2)
        self.assertTrue(self.store.meta('gitlab_poll:seeded', False))
        self.assertEqual(self.store.meta('gitlab_poll:seen:1391'), SHA1)
        self.assertEqual(self.store.meta('gitlab_poll:seen:1411'), SHA2)

    def test_idle_round_is_zero_cost(self):
        items = [mr(1391, SHA1)]
        poller = self.make(items, {1391: ('d365-nano', '')})
        poller._round()  # seed drains the backlog (feeds 1)
        after_seed = len(self.ingress.calls)
        result = poller._round()  # nothing moved
        self.assertEqual(result, {'changed': 0})
        self.assertEqual(len(self.ingress.calls), after_seed)  # idle round adds nothing

    # ---- whitelisted change feeds exactly one -------------------------------
    def test_head_change_feeds_whitelisted_mr(self):
        items = [mr(1391, SHA1)]
        poller = self.make(items, {1391: ('d365-nano', '')})
        poller._round()  # seed drains backlog (action=open)
        self.ingress.calls.clear()
        items[0]['sha'] = SHA2  # author pushes a new head
        result = poller._round()
        self.assertEqual(result['changed'], 1)
        self.assertEqual(len(self.ingress.calls), 1)
        name, event_type, event = self.ingress.calls[0]
        self.assertEqual((name, event_type), ('AgentStack', 'Merge Request Hook'))
        attrs = event['object_attributes']
        self.assertEqual((attrs['iid'], attrs['last_commit']['id'], attrs['action']),
                         (1391, SHA2, 'update'))
        self.assertEqual(attrs['author_id'], 325)
        self.assertEqual(self.store.meta('gitlab_poll:seen:1391'), SHA2)

    def test_new_mr_after_seed_feeds_with_open_action(self):
        items = [mr(1391, SHA1)]
        poller = self.make(items, {1391: ('d365-nano', ''), 1385: ('d365-nano', '')})
        poller._round()  # seed drains backlog (feeds 1391)
        self.ingress.calls.clear()
        items.append(mr(1385, SHA2))  # a brand-new dev MR appears
        poller._round()
        self.assertEqual(len(self.ingress.calls), 1)
        self.assertEqual(self.ingress.calls[0][2]['object_attributes']['action'], 'open')

    # ---- whitelist gating ----------------------------------------------------
    def test_non_whitelisted_mr_stays_silent(self):
        items = [mr(1391, SHA1)]
        poller = self.make(items, {1391: (None, 'non-whitelist')})
        poller._round()  # seed
        items[0]['sha'] = SHA2
        result = poller._round()
        self.assertEqual(self.ingress.calls, [])
        self.assertEqual(result['ambiguous'], [])  # reason 'non-whitelist' -> not ambiguous

    def test_ambiguous_multi_path_hit_is_early_warning_not_fed(self):
        items = [mr(1399, SHA1)]
        poller = self.make(items, {1399: (None, 'multi-app')})
        self.client.changes_map[1399] = ['sales/d365-nano/app/main.py']
        poller._round()  # seed
        items[0]['sha'] = SHA2
        result = poller._round()
        self.assertEqual(self.ingress.calls, [])  # never submitted
        self.assertEqual(result['ambiguous'], [1399])

    # ---- collision matrix (the bug class this module must not regress on) ----
    def test_collided_iids_survive_the_string_matrix_shape(self):
        items = [mr(1391, SHA1), mr(1411, SHA2)]
        app_teams = {'d365-nano': {'project_config_path': str(self.root / 'p.json')}}
        (self.root / 'p.json').write_text('{}')
        poller = self.make(items, {1391: ('d365-nano', ''), 1411: ('d365-nano', '')},
                           app_teams=app_teams, mr_script='mr_audit.py')
        poller._round()  # seed drains backlog
        self.ingress.calls.clear()
        items[0]['sha'] = 'c' * 40
        items[1]['sha'] = 'd' * 40  # both heads move to brand-new shas
        with patch('router.gitlab_poll._run_matrix',
                   return_value={'clashes': [('!1391', '!1411', ['shared/f.py'])]}):
            result = poller._round()
        self.assertEqual(sorted(result['collided']), [1391, 1411])
        # both are still fed (matrix only warns, never withholds a submit)
        self.assertEqual(len(self.ingress.calls), 2)

    def test_clash_harvest_parses_bang_strings_and_guards_bool(self):
        acc = set()
        _collect_iids(True, acc)  # bool subclasses int; must NOT become iid 1
        self.assertEqual(acc, set())
        self.assertEqual(_clash_iids({'clashes': [('!1391', 1411, ['f']), (False,)]}),
                         {1391, 1411})
        self.assertEqual(_clash_iids(None), set())

    # ---- graceful degradation ------------------------------------------------
    def test_classify_failure_retries_next_round(self):
        items = [mr(1391, SHA1)]
        poller = self.make(items, {1391: RuntimeError('classify 503')})
        poller._round()  # seed drains -> classify raises -> continue, seen NOT advanced
        items[0]['sha'] = SHA2
        result = poller._round()
        self.assertEqual(self.ingress.calls, [])
        # seen head NOT advanced -> stays "changed", so the next round retries
        self.assertNotEqual(self.store.meta('gitlab_poll:seen:1391'), SHA2)
        self.assertIn(1391, [m['iid'] for m in items
                             if self.store.meta('gitlab_poll:seen:%d' % m['iid']) != m['sha']])

    def test_run_matrix_degrades_to_none_on_failure(self):
        with patch('router.gitlab_poll.subprocess.run', side_effect=OSError('boom')):
            self.assertIsNone(_run_matrix('s.py', 'p.json', str(self.root / 'o.json')))

    def test_run_matrix_reads_json_on_success(self):
        out = self.root / 'o.json'

        def fake_run(cmd, **kwargs):
            out.write_text(json.dumps({'clashes': [['!5', '!6', ['f']]]}))
            return types.SimpleNamespace(returncode=0)

        with patch('router.gitlab_poll.subprocess.run', side_effect=fake_run):
            matrix = _run_matrix('s.py', 'p.json', str(out))
        self.assertEqual(_clash_iids(matrix), {5, 6})

    # ---- MR-head prefetch (the single-branch-clone ancestry fix) -------------
    def test_repo_from_project_config_reads_absolute_impl_path(self):
        pcp = self.root / 'pc.json'
        pcp.write_text(json.dumps({'repositories': {'implementation': {'path': '/srv/repo'}}}))
        self.assertEqual(str(_repo_from_project_config(str(pcp))), '/srv/repo')

    def test_repo_from_project_config_blank_returns_none(self):
        pcp = self.root / 'pc2.json'
        pcp.write_text('{}')
        self.assertIsNone(_repo_from_project_config(str(pcp)))

    def test_prefetch_skips_object_already_present(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=0)  # cat-file -> present

        with patch('router.gitlab_poll.subprocess.run', side_effect=fake_run):
            _prefetch_mr_heads('/srv/repo', [mr(5, SHA1)])
        # only the cat-file probe ran; no fetch issued -> steady state is zero network
        self.assertEqual(len(calls), 1)
        self.assertTrue(all('fetch' not in c for c in calls))

    def test_prefetch_fetches_missing_head(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=(0 if 'fetch' in cmd else 128))

        with patch('router.gitlab_poll.subprocess.run', side_effect=fake_run):
            _prefetch_mr_heads('/srv/repo', [mr(5, SHA1)])
        fetch_calls = [c for c in calls if 'fetch' in c]
        self.assertEqual(len(fetch_calls), 1)
        self.assertIn('refs/merge-requests/5/head', ' '.join(fetch_calls[0]))

    def test_prefetch_noop_without_repo(self):
        with patch('router.gitlab_poll.subprocess.run', side_effect=AssertionError('must not run')):
            _prefetch_mr_heads(None, [mr(5, SHA1)])

    # ---- event builder + opt-in gate ----------------------------------------
    def test_build_event_derives_author_id_from_nested_object(self):
        event = _build_event(PROJECT_ID, 7, mr(7, SHA1), SHA1, 'update')
        self.assertEqual(event['object_kind'], 'merge_request')
        self.assertEqual(event['project']['id'], PROJECT_ID)
        attrs = event['object_attributes']
        self.assertEqual(attrs['author_id'], 325)
        self.assertEqual(attrs['last_commit']['id'], SHA1)

    def test_networking_disabled_when_not_poll_mode(self):
        # ingress_mode is the opt-in switch; anything else must return immediately
        # without starting a loop thread or touching health.
        gitlab_poll.networking(self.store, {'gitlab_poll': {'enabled': True,
                          'ingress_mode': 'webhook'}}, str(self.root / 'config.local.json'),
                          threading.Event())
        self.assertIsNone(self.store.meta('gitlab_poll_health'))


class RealPathOps:
    """OpsRouter facade rich enough to drive BOTH the poller and a real Ingress,
    so the poll -> receive seam can be exercised without a live GitLab."""
    enabled = True
    project_id = PROJECT_ID
    baseline = TARGET

    def __init__(self, client, app_key='d365', team_id='team-d365'):
        self.client = client
        self.app_key = app_key
        self.team_id = team_id
        self.cfg = types.SimpleNamespace(
            app_teams={app_key: {'team_id': team_id}}, package_root=None)

    def classify(self, iid):
        return (self.app_key, None)

    def team_for(self, app_key):
        return {'team_id': self.team_id, 'channel_id': 'chan', 'root_id': 'root',
                'owner_id': 'own', 'mm_team': self.team_id, 'project_config_path': None}


class PollToIngressIntegrationTest(unittest.TestCase):
    """Prove the migration's core claim -- a head change the poller surfaces is
    fed into the REAL ``Ingress.receive`` and becomes the SAME merge-eligible
    review task the webhook would have produced (trunk reused verbatim)."""

    SHA_NEW = 'c' * 40

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'router.sqlite3')
        self.addCleanup(self.store.close)
        (self.root / 'team-d365').mkdir()
        self.store.add_project('team-d365', self.root / 'team-d365')
        self.secret = 's' * 32
        self.settings = {'gitlab_author_mm_ids': {'325': 'mm325'}, 'rules': {'AgentStack': {
            'project_id': PROJECT_ID, 'team': 'team-d365', 'target_branch': TARGET,
            'fallback': {'channel_id': 'fb', 'root_id': 'fbr', 'owner_id': 'fbo'}}}}

    def wire(self, items):
        client = FakeClient(items)
        ops = RealPathOps(client)
        ingress = Ingress(self.store, self.settings, self.secret, ops=ops)
        cfg = {'secret': self.secret, 'project_id': PROJECT_ID, 'target_branch': TARGET,
               'mr_audit_script': None}
        return Poller(self.store, ops, ingress, 'AgentStack', cfg, {'d365'},
                      ['sales/d365-nano'], str(self.root), None)

    def test_seed_drains_backlog_into_merge_eligible_review_task(self):
        # The migration's core claim, now proven on the FIRST round: an open backlog
        # MR the poller drains is fed into the REAL Ingress.receive and becomes the
        # SAME merge-eligible review task the webhook would have produced.
        items = [mr(1391, SHA1)]
        poller = self.wire(items)
        result = poller._round()  # seed drains backlog
        self.assertEqual(result['changed'], 1)
        key = f"gitlab-mr:AgentStack:{PROJECT_ID}:{TARGET}:1391:{SHA1}"
        row = self.store.db.execute('SELECT id FROM tasks WHERE source_key=?', (key,)).fetchone()
        self.assertIsNotNone(row, 'first-run drain must submit the backlog MR review task')
        # A subsequent head change feeds a NEW review task for the new sha.
        items[0]['sha'] = self.SHA_NEW
        self.assertEqual(poller._round()['changed'], 1)
        key2 = f"gitlab-mr:AgentStack:{PROJECT_ID}:{TARGET}:1391:{self.SHA_NEW}"
        row = self.store.db.execute('SELECT id FROM tasks WHERE source_key=?', (key2,)).fetchone()
        self.assertIsNotNone(row, 'poller-fed head change must submit the exact webhook source_key')
        snap = self.store.get(row[0])['project']
        spec = snap['mr_review']
        self.assertTrue(snap['review_only'] and snap['workspace_mode'] == 'git')
        self.assertTrue(spec['merge_eligible'])
        self.assertEqual((spec['app_key'], spec['team_id'], spec['head'], spec['iid']),
                         ('d365', 'team-d365', self.SHA_NEW, 1391))

    def test_resubmit_same_head_is_idempotent(self):
        items = [mr(1391, SHA1)]
        poller = self.wire(items)
        poller._round()  # seed drains -> one SHA1 review task
        self.assertEqual(len(self.store.tasks()), 1)
        self.store.set_meta('gitlab_poll:seen:1391', SHA2)  # force it to look changed again
        poller._round()  # same SHA1 head -> receive dedupes on source_key, no duplicate
        self.assertEqual(len(self.store.tasks()), 1)

    def test_unknown_author_surfaces_mapping_notice_not_a_task(self):
        items = [mr(1391, SHA1, author_id=999)]  # author 999 has no mm mapping
        poller = self.wire(items)
        poller._round()  # seed drains -> receive hits needs_mapping (never submits)
        # needs_mapping produces one notice instead of a task.
        self.assertEqual(self.store.tasks(), [])
        self.assertEqual(len(self.store.outbox_pending()), 1)


if __name__ == '__main__':
    unittest.main()
