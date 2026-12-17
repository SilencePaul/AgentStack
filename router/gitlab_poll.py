"""Outbound GitLab MR polling ingress (replaces the firewall-blocked webhook).

Feeds the SAME standard GitLab Merge Request event dict into
``gitlab_ingress.Ingress.receive`` so the review -> merge-intent -> serial-merge
trunk is reused verbatim. Two-tier cadence, so a burst of same-app MRs is audited
as one batch (pairwise collision matrix) instead of N redundant single-MR passes:

  T3A light tick (every interval_s): ONE opened-MR LIST. On GitLab 14.9.5 the list
      item already carries ``sha``/``merge_status``/``has_conflicts``/author, so
      change detection is per-iid head_sha against stored state -- no per-MR fan-out
      and zero classify when nothing moved.
  T3B heavy batch (only when a whitelisted dev MR head actually changed): run the
      read-only ai-native-mr-audit inventory ONCE for the pairwise collision matrix,
      classify + feed each changed MR into ``receive`` for the clean single-app ones,
      and coalesce multi-app / collision cases into ONE enqueue_notice per round.

The merge trunk, the reviewer's own PASS/BLOCKED evidence, and the global serial
merge lock are untouched; the collision matrix is used only for EARLY-WARNING
notices, never to withhold a submit (the serial merge gate is the sole authority
that prevents concurrent merges from clobbering the dev baseline). External /
non-whitelisted apps stay silent with zero Router footprint.
"""
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from . import gitlab_ingress


def _rule_for(settings, project_id, target_branch):
    for name, rule in settings.get('rules', {}).items():
        if rule.get('project_id') == project_id and rule.get('target_branch') == target_branch:
            return name, rule
    return None, None


def _list_open(client):
    path = '/projects/%s/merge_requests?state=opened&per_page=100&order_by=updated_at' % client.project
    data = client._request(path)
    return data if isinstance(data, list) else []


def _head_of(item):
    sha = item.get('sha')
    if not sha:
        sha = (item.get('last_commit') or {}).get('id')
    return sha if isinstance(sha, str) else None


# mr_audit emits each collision entry as ("!<iid>", "!<iid>", [file, ...]) -- the
# iids are ``!NNN`` strings, never bare ints, so harvest both shapes defensively.
_IID_TOKEN = re.compile(r'^!?([0-9]{1,9})$')


def _collect_iids(node, acc):
    if isinstance(node, dict):
        for v in node.values():
            _collect_iids(v, acc)
    elif isinstance(node, (list, tuple)):
        for v in node:
            _collect_iids(v, acc)
    elif isinstance(node, bool):
        return
    elif isinstance(node, int):
        acc.add(node)
    elif isinstance(node, str):
        m = _IID_TOKEN.match(node.strip())
        if m:
            acc.add(int(m.group(1)))


def _clash_iids(matrix):
    acc = set()
    if isinstance(matrix, dict):
        for entry in matrix.get('clashes') or []:
            _collect_iids(entry, acc)
    return acc


def _paths_involve(client, iid, prefixes):
    try:
        paths = client.changes(iid)
    except Exception:
        return False
    for path in paths or []:
        for pre in prefixes:
            if pre and (path == pre or path.startswith(pre.rstrip('/') + '/')):
                return True
    return False


def _build_event(project_id, iid, attrs, sha, first_action):
    return {
        'object_kind': 'merge_request',
        'project': {'id': project_id},
        'object_attributes': {
            'iid': iid,
            'action': first_action,
            'target_branch': attrs['target_branch'],
            'source_branch': attrs.get('source_branch'),
            'title': attrs.get('title'),
            'author_id': (attrs.get('author') or {}).get('id'),
            'last_commit': {'id': sha},
        },
    }


def _run_matrix(script, project_config, json_out, timeout=90):
    cmd = [sys.executable, script, '--project-config', project_config,
           '--no-table', '--json', json_out]
    try:
        r = subprocess.run(cmd, timeout=timeout, shell=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        out = Path(json_out)
        if not out.exists():
            # The audit exits non-zero (missing MR objects, credential gap, ...) long
            # before it writes --json; surface the real last stderr line instead of a
            # misleading downstream FileNotFoundError. mr_audit never prints creds.
            tail = (r.stderr or '').strip().splitlines()
            logging.warning('gitlab_poll: mr_audit produced no matrix (exit=%s): %s',
                            r.returncode, (tail[-1] if tail else 'no stderr')[:200])
            return None
        return json.loads(out.read_text(encoding='utf-8'))
    except subprocess.TimeoutExpired:
        logging.warning('gitlab_poll: mr_audit timed out; skipping collision matrix')
    except Exception as exc:
        logging.warning('gitlab_poll: mr_audit matrix unavailable (%s); continuing without it',
                        type(exc).__name__)
    return None


def _repo_from_project_config(pcp):
    # mr_audit resolves MR ancestry inside repositories.implementation.path; read the
    # same path so prefetch targets the exact clone it will inspect. Absent/blank
    # config (e.g. empty test fixture) yields None -> prefetch becomes a no-op.
    try:
        cfg = json.loads(Path(pcp).read_text(encoding='utf-8-sig'))
        path = (cfg.get('repositories', {}).get('implementation') or {}).get('path')
        if not path:
            return None
        p = Path(path)
        return p if p.is_absolute() else Path(pcp).resolve().parent / p
    except Exception as exc:
        logging.warning('gitlab_poll: cannot read repo path from project config (%s)', type(exc).__name__)
        return None


def _prefetch_mr_heads(repo, items, timeout=20):
    # A single-branch clone lacks refs/merge-requests/*, so an open MR's head commit is
    # absent and mr_audit's ``merge-base --is-ancestor`` returns 128 -- which aborts the
    # WHOLE collision matrix, not just one MR. Fetch ONLY the missing open-MR heads
    # (incremental: present objects are skipped, so steady state costs no network) and
    # never pull the 1000+ historical MR refs via a wildcard. Fail-soft per ref: one
    # empty/bad MR head must not block the rest.
    if not repo or not items:
        return
    fetched = 0
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    for m in items:
        iid, sha = m.get('iid'), _head_of(m)
        if not iid or not sha:
            continue
        try:
            if subprocess.run(['git', '-C', str(repo), 'cat-file', '-e', sha + '^{commit}'],
                              capture_output=True, timeout=timeout).returncode == 0:
                continue
            r = subprocess.run(
                ['git', '-C', str(repo), 'fetch', '-q', 'origin',
                 '+refs/merge-requests/%s/head:refs/remotes/origin/merge-requests/%s/head' % (iid, iid)],
                capture_output=True, timeout=timeout, env=env)
            if r.returncode == 0:
                fetched += 1
            else:
                logging.debug('gitlab_poll: prefetch !%s rc=%s', iid, r.returncode)
        except subprocess.TimeoutExpired:
            logging.warning('gitlab_poll: prefetch !%s timed out; matrix may skip it', iid)
        except Exception as exc:
            logging.warning('gitlab_poll: prefetch !%s error (%s)', iid, type(exc).__name__)
    if fetched:
        logging.info('gitlab_poll: prefetched %d open-MR head(s) for collision matrix', fetched)


class Poller:
    def __init__(self, store, ops, ingress, rule_name, cfg, apps, prefixes, package_root, notice_reply):
        self.store = store
        self.ops = ops
        self.ingress = ingress
        self.rule_name = rule_name
        self.secret = cfg['secret']
        self.project_id = cfg['project_id']
        self.target = cfg['target_branch']
        self.apps = apps
        self.prefixes = prefixes
        self.package_root = package_root
        self.notice_reply = notice_reply
        self.mr_script = cfg.get('mr_audit_script')
        # Activation scope: an MR created before the recorded T0, drafted, or by an
        # author outside ``author_ids`` never enters the review trunk. ``created_at``
        # is immutable, so a pre-T0 MR stays out even when its head moves later.
        self.created_after = cfg.get('created_after') or None
        self.author_ids = {int(a) for a in (cfg.get('author_ids') or [])
                           if str(a).strip().isdigit()}
        self.probe_dir = Path(package_root) / '.runtime' / 'probe'

    def _admitted(self, m):
        if m.get('draft') or m.get('work_in_progress'):
            return False
        if self.author_ids and (m.get('author') or {}).get('id') not in self.author_ids:
            return False
        if self.created_after:
            created = m.get('created_at')
            if not isinstance(created, str) or created[:19] < str(self.created_after)[:19]:
                return False
        return True

    def _seen_key(self, iid):
        return 'gitlab_poll:seen:%s' % iid

    def _round(self):
        items = _list_open(self.ops.client)
        dev = [m for m in items
               if m.get('target_branch') == self.target
               and m.get('project_id') == self.project_id
               and type(m.get('iid')) is int and _head_of(m)
               and self._admitted(m)]
        seeded = self.store.meta('gitlab_poll:seeded', False)
        changed = [m for m in dev if self.store.meta(self._seen_key(m['iid'])) != _head_of(m)]
        if not seeded:
            # First run after (re)start: DRAIN the currently-open whitelisted
            # backlog rather than skip-recording heads. Skip-and-return meant the
            # service never touched pre-existing open MRs -- a stale head already
            # in ``seen`` never appears in ``changed``, so it waited forever for an
            # unrelated future push. ``receive`` dedups per source_key
            # (rule:project:target:iid:sha), so re-feeding an already-handled head
            # is a no-op while genuinely un-reviewed open MRs get their first
            # review->merge pass now. The batch audit matrix coalesces the notify
            # path, so this is one controlled pass, not a per-MR notification storm.
            changed = dev
            self.store.set_meta('gitlab_poll:seeded', True)
        if not changed:
            self.store.set_meta('gitlab_poll_cursor', _now_iso())
            return {'changed': 0}

        matrix = None
        if self.mr_script:
            pcp = self._first_project_config()
            if pcp:
                self.probe_dir.mkdir(parents=True, exist_ok=True)
                _prefetch_mr_heads(_repo_from_project_config(pcp), items)
                matrix = _run_matrix(self.mr_script, pcp,
                                     str(self.probe_dir / ('poll_matrix_%d.json' % int(time.time()))))
                if isinstance(matrix, dict):
                    # Stable latest copy: review sandboxes and read-only audit
                    # sessions reference this path instead of asking the operator.
                    try:
                        (self.probe_dir / 'poll_matrix_latest.json').write_text(
                            json.dumps(matrix, ensure_ascii=False), encoding='utf-8')
                    except OSError:
                        pass
        clash_iids = _clash_iids(matrix)

        collided = []
        ambiguous = []
        for m in changed:
            iid = m['iid']
            sha = _head_of(m)
            try:
                app_key, reason = self.ops.classify(iid)
            except Exception as exc:
                logging.warning('gitlab_poll: classify !%s failed (%s); retry next round', iid, type(exc).__name__)
                continue
            if app_key and app_key in self.apps:
                action = 'open' if self.store.meta(self._seen_key(iid)) is None else 'update'
                event = _build_event(self.project_id, iid, m, sha, action)
                try:
                    self.ingress.receive(self.rule_name, self.secret, 'Merge Request Hook', event)
                except ValueError as exc:
                    logging.warning('gitlab_poll: receive !%s rejected: %s', iid, str(exc)[:200])
                if iid in clash_iids:
                    collided.append(iid)
            elif app_key is None and reason != 'non-whitelist' and _paths_involve(self.ops.client, iid, self.prefixes):
                ambiguous.append(iid)
            self.store.set_meta(self._seen_key(iid), sha)

        if collided or ambiguous:
            self._emit(collided, ambiguous)
        self.store.set_meta('gitlab_poll_cursor', _now_iso())
        return {'changed': len(changed), 'collided': collided, 'ambiguous': ambiguous}

    def _first_project_config(self):
        for app in self.apps:
            team = self.ops.cfg.app_teams.get(app)
            pcp = team and team.get('project_config_path')
            if pcp:
                p = Path(pcp)
                return str(p if p.is_absolute() else Path(self.package_root) / pcp)
        return None

    def _emit(self, collided, ambiguous):
        if not self.notice_reply:
            return
        parts = []
        if collided:
            parts.append('与其它在开 dev MR 互撞（需人工协调合并顺序/整改）：' + ', '.join('!%d' % i for i in collided))
        if ambiguous:
            parts.append('涉及本 app 但命中多路径/未绑定（需人工确认归属）：' + ', '.join('!%d' % i for i in ambiguous))
        text = 'GitLab 轮询盘点提示（未自动处理，供分流确认）：\n- ' + '\n- '.join(parts)
        key = 'gitlab-poll:batch:' + str(int(time.time() // 300))
        try:
            self.store.enqueue_notice(self.notice_reply, text, key)
        except Exception as exc:
            logging.warning('gitlab_poll: notice enqueue failed (%s)', type(exc).__name__)


def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def networking(store, config, config_path, stopping):
    cfg = config.get('gitlab_poll') or {}
    if cfg.get('enabled') is not True or cfg.get('ingress_mode') != 'poll':
        return
    ops = gitlab_ingress._load_ops(config_path)
    if ops is None or not ops.enabled:
        logging.warning('gitlab_poll: gitlab_ops not enabled; poller idle')
        store.set_meta('gitlab_poll_health', 'disabled')
        return
    secret = cfg.get('secret') or __import__('os').environ.get('AGENTSTACK_GITLAB_WEBHOOK_SECRET')
    if not secret or len(secret) < 24:
        logging.error('gitlab_poll: AGENTSTACK_GITLAB_WEBHOOK_SECRET missing; poller idle')
        store.set_meta('gitlab_poll_health', 'no-secret')
        return
    wh_path = Path(config_path).resolve().with_name('gitlab-webhook.local.json')
    if not wh_path.exists():
        store.set_meta('gitlab_poll_health', 'no-webhook-config')
        return
    settings = json.loads(wh_path.read_text(encoding='utf-8-sig'))
    package_root = str(Path(config_path).resolve().parent)
    project_id = cfg.get('project_id') or ops.project_id
    target = cfg.get('target_branch') or ops.baseline
    rule_name, _rule = _rule_for(settings, project_id, target)
    if not rule_name:
        logging.error('gitlab_poll: no webhook rule for project_id=%s target=%s', project_id, target)
        store.set_meta('gitlab_poll_health', 'no-rule')
        return
    try:
        ingress = gitlab_ingress.Ingress(store, settings, secret, ops=ops)
    except Exception as exc:
        logging.error('gitlab_poll: ingress construction failed: %s', exc)
        store.set_meta('gitlab_poll_health', 'ingress-error')
        return
    apps = set(cfg.get('apps') or [])
    prefixes = [str(ops.cfg.app_teams.get(a, {}).get('dir_prefix', '')).strip('/') for a in apps]
    prefixes = [p for p in prefixes if p]
    notice_reply = _notice_reply(cfg, ops, settings, package_root)
    poller = Poller(store, ops, ingress, rule_name,
                    {'secret': secret, 'project_id': project_id, 'target_branch': target,
                     'mr_audit_script': cfg.get('mr_audit_script'),
                     'created_after': cfg.get('created_after'),
                     'author_ids': cfg.get('author_ids') or []},
                    apps, prefixes, package_root, notice_reply)
    interval = int(cfg.get('interval_s', 60))
    delay = interval
    while not stopping.is_set():
        try:
            poller._round()
            store.set_meta('gitlab_poll_health', 'connected')
            delay = interval
        except Exception as exc:
            logging.warning('gitlab_poll round failed (%s): %s', type(exc).__name__, str(exc)[:300])
            store.set_meta('gitlab_poll_health', 'error:' + type(exc).__name__)
            delay = min(max(delay * 2, interval), 300)
        stopping.wait(delay)


def _notice_reply(cfg, ops, settings, package_root):
    # Route early-warning notices to the first whitelisted app team channel, else the
    # rule fallback channel. Same reply shape Ingress.receive builds.
    for app in (cfg.get('apps') or []):
        team = ops.cfg.app_teams.get(app)
        if team and team.get('channel_id') and team.get('root_id'):
            source = {'channel_id': team['channel_id'], 'root_id': team['root_id'],
                      'team': team.get('mm_team') or team['team_id']}
            owner = team.get('owner_id')
            try:
                route = gitlab_ingress.route(source)
            except ValueError:
                continue
            return dict(route, source_user_id=owner, mention_id=owner, final_only=True, allow_questions=False)
    for rule in settings.get('rules', {}).values():
        fb = rule.get('fallback') or {}
        if fb.get('channel_id') and fb.get('root_id'):
            try:
                route = gitlab_ingress.route(fb)
            except ValueError:
                continue
            owner = fb.get('owner_id')
            return dict(route, source_user_id=owner, mention_id=owner, final_only=True, allow_questions=False)
    return None
