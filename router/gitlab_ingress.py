"""GitLab MR ingress for the business Router's existing startup path."""
import hashlib
import hmac
from ipaddress import ip_address
import json
import logging
import os
from pathlib import Path
import re

from .webhooks import WebhookListener


def route(settings):
    keys = ('channel_id', 'root_id', 'team')
    result = {k: settings[k] for k in keys if settings.get(k)}
    if not all(isinstance(result.get(k), str) and result[k].strip() for k in keys[:2]):
        raise ValueError('Configure an existing MM channel and root post')
    return result


class Ingress:
    def __init__(self, store, config, secret, ops=None):
        if not secret or len(secret) < 24:
            raise ValueError('Set AGENTSTACK_GITLAB_WEBHOOK_SECRET (at least 24 characters)')
        self.secret = secret.encode()
        self.store = store
        self.rules = config['rules']
        self.authors = config['gitlab_author_mm_ids']
        self.ops = ops  # optional OpsRouter facade; when set and enabled it gates/routes MRs by app
        projects = {p['id'] for p in store.projects()}
        ops_active = bool(ops and ops.enabled)
        if ops_active:
            # Per-app routing replaces the single rule team; the whitelisted teams
            # must be registered instead of (or in addition to) the umbrella team.
            for team in ops.cfg.app_teams.values():
                if team['team_id'] not in projects:
                    raise ValueError('gitlab_ops app team is not a registered Router project: ' + str(team['team_id']))
            # Merge per-project author mappings from independent project config files
            pkg_root = Path(ops.cfg.package_root) if ops.cfg.package_root else Path('.')
            for team_cfg in ops.cfg.app_teams.values():
                pcp = team_cfg.get('project_config_path')
                if pcp:
                    p = Path(pcp) if Path(pcp).is_absolute() else pkg_root / pcp
                    if p.exists():
                        try:
                            pcfg = json.loads(p.read_text(encoding='utf-8-sig'))
                            self.authors.update(pcfg.get('author_mappings', {}))
                        except (OSError, ValueError):
                            pass
        for name, rule in self.rules.items():
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name) or (rule['team'] not in projects and not ops_active):
                raise ValueError('Invalid webhook rule or unregistered Router team')
            route(rule['fallback'])
            if not rule['fallback'].get('owner_id') or not rule.get('target_branch') or type(rule['project_id']) is not int:
                raise ValueError('Configure fallback owner, GitLab project ID and target branch')
            for app in rule.get('app_routes', {}).values():
                route(app)
            if rule.get('app_routes') and (type(rule.get('path_column')) is not int or rule['path_column'] < 1):
                raise ValueError('Set the one-based apps.tsv path_column')

    def receive(self, name, token, event_type, event):
        if not isinstance(token, str) or not hmac.compare_digest(token.encode(), self.secret):
            raise PermissionError('Invalid token')
        rule = self.rules.get(name)
        if not rule or event_type != 'Merge Request Hook' or not isinstance(event, dict) or event.get('object_kind') != 'merge_request':
            raise ValueError('Expected configured MR event')
        project = event.get('project')
        attrs = event.get('object_attributes')
        if not isinstance(project, dict) or project.get('id') != rule['project_id'] or not isinstance(attrs, dict):
            raise ValueError('Unexpected MR project or attributes')
        if attrs.get('action') not in ('open', 'update', 'reopen') or attrs.get('target_branch') != rule['target_branch']:
            return {'ignored': True}
        iid = attrs.get('iid')
        commit = attrs.get('last_commit')
        sha = commit.get('id') if isinstance(commit, dict) else None
        if type(iid) != int or iid < 1 or not isinstance(sha, str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', sha):
            raise ValueError('Invalid MR version')
        owner = self.authors.get(str(attrs.get('author_id')))
        fallback_owner = rule['fallback']['owner_id']
        recipient = owner or fallback_owner
        team = rule['team']
        route_source = rule['fallback']
        merge_eligible = False
        allow_unmapped = False
        ops = self.ops
        if ops is not None and ops.enabled and project['id'] == ops.project_id and attrs.get('target_branch') == ops.baseline:
            # Whitelist gate: only a clean single-app change on a whitelisted app
            # becomes a (merge-eligible) review task; everything else is ignored so
            # the other apps keep zero Router footprint.
            from .bug_clients import RemoteError
            try:
                app_key, reason = ops.classify(iid)
            except RemoteError as exc:
                raise ValueError('MR 分类暂不可用，请重试（' + str(exc.status) + '）') from None
            if app_key is None:
                return {'ignored': True, 'reason': reason}
            team_cfg = ops.team_for(app_key)
            team = team_cfg['team_id']
            recipient = owner or team_cfg.get('owner_id') or fallback_owner
            route_source = {'channel_id': team_cfg['channel_id'], 'root_id': team_cfg['root_id'], 'team': team_cfg.get('mm_team') or team}
            merge_eligible = True
            allow_unmapped = team_cfg.get('allow_unmapped_authors') is True
        reply = dict(route(route_source), source_user_id=recipient, mention_id=recipient, final_only=True, allow_questions=True, mr_iid=iid)
        if allow_unmapped and not owner:
            # No verified MM identity yet: never carry a fallback @target. Prepare
            # derives either the mapped route or a missing-mapping grant whose
            # delivery is suppressed and escalated to the maintenance thread.
            reply.pop('source_user_id', None)
            reply.pop('mention_id', None)
        key = f"gitlab-mr:{name}:{rule['project_id']}:{rule['target_branch']}:{iid}:{sha}"
        goal = (f'只读评审 MR !{iid}，head={sha}。使用工作区固定的 refs/review/target 与 HEAD 的 merge-base 检查完整差异。'
                '报告两个提交 SHA、冲突、问题文件及项目要求的证据。仅按当前项目策略判断测试要求；无 CI 时不得擅自添加本地替代测试硬门。'
                '禁止修改业务代码、提交、合并、部署。')
        if merge_eligible and team_cfg.get('project_config_path'):
            # Merge-eligible reviews are authoritative only with evidence: run the
            # read-only ai-native-mr-audit inventory against this app's project config
            # and ground ROUTER_REVIEW in its target-branch/conflict/pipeline/test result.
            goal += ('作为完整技能契约中的一步（不替代 SKILL 的完整只读审核），请以只读方式运行 '
                     'ai-native-mr-audit 盘点本 app 差异（严禁 --autorun/--execute 等写操作，'
                     '严禁改代码、提交、合并、部署）：'
                     'python scripts/mr_audit.py --project-config ' + team_cfg['project_config_path'] +
                     ' --no-table --no-fetch --json <run_dir>/mr_audit.json；'
                     '同时按技能 L112 运行项目配置的真实 quality_gate 并记录命令/退出码，'
                     '据目标分支/冲突/pipeline/测试结论给出 ROUTER_REVIEW: PASS 或 BLOCKED 及需作者处理事项。')
        with self.store.transaction():
            previous = self.store.db.execute('SELECT id FROM tasks WHERE source_key=?', (key,)).fetchone()
            if previous:
                return {'task_id': previous[0]}
            if not owner and not allow_unmapped:
                notice_key = 'missing-author:' + hashlib.sha256(key.encode()).hexdigest()
                self.store.enqueue_notice(reply, f'MR !{iid} ({sha[:12]}) 的作者缺少 MM 身份映射，请补充配置后重投该事件。', notice_key)
                return {'needs_mapping': True}
            task = self.store.submit(team, goal, key, reply)
            spec = dict(iid=iid, head=sha, project_id=rule['project_id'], target=rule['target_branch'], apps=rule.get('app_routes', {}),
                        path_column=rule.get('path_column'), mr_title=str(attrs.get('title',''))[:200])
            if merge_eligible:
                spec.update(merge_eligible=True, app_key=app_key, team_id=team, project_id=rule['project_id'])
            snapshot = dict(task['project'], review_only=True, workspace_mode='git', mr_review=spec)
            self.store.db.execute('UPDATE tasks SET project=? WHERE id=?', (json.dumps(snapshot), task['id']))
            # Self-healing supersede: the MR head just moved, so every still-queued
            # task pinned to an older sha of this same MR can never pass the SHA
            # guard. Cancel them quietly (no notification, no failed noise).
            prefix = key.rsplit(':', 1)[0] + ':'
            stale = self.store.db.execute(
                "SELECT id FROM tasks WHERE source_key LIKE ? AND source_key<>? AND id<>? AND status='queued'",
                (prefix + '%', key, task['id'])).fetchall()
            for row in stale:
                if self.store.db.execute("UPDATE tasks SET status='cancelled' WHERE id=? AND status='queued'",
                                          (row[0],)).rowcount:
                    self.store.db.execute('INSERT INTO events(task_id,kind,detail) VALUES (?,?,?)',
                                          (row[0], 'superseded', 'MR 头已前进，旧 SHA 排队任务被新事件取代'))
            return {'task_id': task['id']}


def start(store, config_path):
    path = Path(config_path).resolve().with_name('gitlab-webhook.local.json')
    if not path.exists():
        return None
    settings = json.loads(path.read_text(encoding='utf-8-sig'))
    host = ip_address(settings['listen_host'])
    sources = {str(ip_address(ip)) for ip in settings.get('allowed_sources', [])}
    if host.version != 4 or host.is_unspecified or (not host.is_loopback and not sources):
        raise ValueError('Use a specific IPv4 address and allowlist GitLab source IPs for LAN ingress')
    receiver = Ingress(store, settings, os.environ.get('AGENTSTACK_GITLAB_WEBHOOK_SECRET'), ops=_load_ops(config_path))
    receiver.allowed_sources = sources or {'127.0.0.1'}
    listener = WebhookListener((str(host), settings['port']), receiver)
    listener.start()
    logging.info('GitLab MR receiver listening on %s:%s', *listener.address)
    return listener


def _load_ops(config_path):
    """Build an OpsRouter from ``config.local.json.gitlab_ops`` when it is enabled.

    Returns ``None`` when the block is absent or disabled so the ingress keeps the
    original review-only behavior (feature default-OFF)."""
    try:
        raw = json.loads(Path(config_path).resolve().read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None
    block = raw.get('gitlab_ops')
    if not isinstance(block, dict) or block.get('enabled') is not True:
        return None
    from .gitlab_mr_merge import OpsConfig, OpsRouter
    cfg = OpsConfig(block, package_root=str(Path(config_path).resolve().parent))
    return OpsRouter(cfg)


def prepare_review(source, root, spec):
    from .workspaces import git
    # Fetch only named refs from the registered clone's trusted origin.
    remote = git(source, 'remote', 'get-url', 'origin')
    git(root.parent, 'init', '-q', str(root))
    # The sandbox must be self-contained for read-only audit tooling:
    # register the trusted origin and mirror the target branch into
    # refs/remotes/origin/<target>, so origin/dev-style baselines resolve
    # without any fetch or operator authorization (snapshot semantics match
    # the SHA guardrail: frozen at event time, deliberately not followed).
    git(root, 'remote', 'add', 'origin', remote)
    try:
        git(root, 'fetch', '--no-tags', '--', remote,
            'refs/heads/' + spec['target'] + ':refs/review/target',
            'refs/heads/' + spec['target'] + ':refs/remotes/origin/' + spec['target'],
            f"refs/merge-requests/{spec['iid']}/head:refs/review/head")
    except ValueError:
        raise ValueError('无法拉取目标分支或 MR ref，请检查业务仓库 origin 与守护进程的 Git 权限。') from None
    head = git(root, 'rev-parse', 'refs/review/head')
    if head != spec['head']:
        raise ValueError('MR 已有新提交，本次事件的 SHA 已过期。')
    target = git(root, 'rev-parse', 'refs/review/target')
    base = git(root, 'merge-base', target, head)
    selected = None
    app_key = spec.get('app_key')
    if spec['apps']:
        table = git(root, 'show', target + ':.gitlab/ci/apps.tsv')
        column = spec['path_column'] - 1
        prefixes = set()
        for line in table.splitlines():
            if line.strip() and not line.lstrip().startswith('#'):
                # apps.tsv is pipe-delimited in the real repo (its header states "'|' 分隔");
                # the shipped package splits on tab. Accept both so per-app routing works
                # against example/demo-apps while the tab-based test stays valid.
                fields = re.split(r'[|\t]', line)
                if len(fields) <= column:
                    raise ValueError('apps.tsv 路径列配置无效')
                prefixes.add(fields[column].strip().strip('/'))
        changed = git(root, 'diff', '--no-renames', '--name-only', '-z', base, head).split('\0')
        owners = {max((p for p in prefixes if p and (f == p or f.startswith(p + '/'))),
                      key=len, default=None) for f in changed if f}
        if len(owners) != 1 or next(iter(owners)) not in spec['apps']:
            raise ValueError('MR 涉及未绑定路径或多个 app，请在分流线程人工确认。')
        app_key = owners.pop()
        selected = route(spec['apps'][app_key])
    git(root, 'checkout', '--detach', head)
    # Preparation-phase dependency delivery: the read-only review phase must find
    # node_modules already installed by lock SHA under env_cache_root, and must never
    # run npm ci inside the protected sandbox (that missing delivery was the gate
    # exit-127 / 'eslint: command not found' breakpoint).
    try:
        ops = _load_ops(str(Path(__file__).resolve().parent.parent / 'config.local.json'))
        team = ops.team_for(app_key) if (ops and ops.enabled and app_key) else None
        if team:
            from .gitlab_mr_merge import stage_lock_dependencies
            records = stage_lock_dependencies(ops.cfg, team, root)
            logging.info('review dependencies staged for %s: %s', app_key,
                         json.dumps(records, ensure_ascii=False)[:1200])
            selected = dict(selected or {}, dependencies=records)
    except Exception as exc:
        logging.warning('review dependency staging failed (%s: %s)',
                        type(exc).__name__, str(exc)[:200])
    return target, selected
