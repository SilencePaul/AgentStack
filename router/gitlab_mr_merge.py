"""Deterministic GitLab MR merge orchestration for the two whitelisted teams.

This is the single privileged writer: it runs inside the Router process (the only
place with a GitLab token) as one serialized thread mirroring ``cli.serve``'s
``multica_networking``. The Qoder team/worker only produces the review verdict and a
merge intent; every write (audit note, ``PUT /merge``, defect-table transition) is
decided here from deterministic gates, never from free-form model text.

Safety invariants (all enforced before any remote write):
  * only ``target_branch == baseline`` (dev) is ever auto-merged;
  * only whitelisted apps (their configured team) are eligible;
  * the MR head must equal the event sha (re-read just before merging, drift blocks);
  * GitLab must report ``merge_status == can_be_merged`` (zero conflict vs baseline);
  * the pipeline must match the exact head and project policy; only the explicitly
    authorised D365 scope may substitute complete, verified same-SHA local evidence;
    missing evidence never silently passes;
  * one merge reservation per repository/target, including unresolved writes during
    backoff or manual reconciliation, so same-baseline merges cannot race;
  * a blocked item is only reported to the owner; the connector never closes other
    MRs, force-pushes, deploys, or edits anything outside the configured defect table.
"""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, build_opener

from . import app_registry
from .bug_clients import RemoteError, _base, _NoRedirect


MERGE_STAGES = ('queued', 'merging', 'awaiting_dev_pipeline', 'landed_verified',
               'defect_table_updated', 'done', 'blocked', 'deferred')
# A lost response or 5xx can follow a successful server-side merge. Reconcile only
# with reads; no platform idempotency contract permits another merge write. The
# persisted reservation survives crashes even before the request was actually sent.
MERGE_UNCERTAIN_MAX_ROUNDS = 6
# The merge waits for the report comment so the final notice links to it. The
# reason string is a constant because the deferred branch re-checks exactly this
# condition and resumes without a full cooldown once it is satisfied.
REPORT_NOTE_WAIT_REASON = '报告评论尚未发布，先出结论再合并'
# Statuses the plan maps between the MR merge leg and the BugLoop defect leg.
DEFECT_STATUS_ORDER = ('待修', '修复中', '待复测')


def _load_token(cfg):
    """Resolve a GitLab token from env name or a private file. Never logged/returned in errors."""
    value = getattr(cfg, '_write_token_secret', None)
    if not value and cfg.write_token_env:
        value = os.environ.get(cfg.write_token_env)
    if not value and cfg.write_token_file:
        try:
            raw = Path(cfg.write_token_file).read_text(encoding='utf-8').strip()
            value = raw or None
        except OSError:
            value = None
    if not isinstance(value, str) or not value or '\r' in value or '\n' in value:
        raise RemoteError()
    return value


def inject_read_token(cfg):
    """Serve-time credential preparation for reviewer workers and the Router.

    Two least-privilege guarantees, both needed because ``clean_environment()``
    only strips names containing ``GITLAB``/``MM_``/``FEISHU``/``AGENTSTACK_TOKEN``:

    * The read-only MR ticket (a name without ``GITLAB``, e.g. ``MR_RO_TOKEN``) is
      published to the environment so the reviewer subprocess can run a read-only
      ``ai-native-mr-audit`` inventory.
    * Any Maintainer write ticket exported to the serve process is pulled OUT of
      the shared environment into an in-process secret, so worker subprocesses
      (which inherit ``os.environ``) never see it -- only the Router merge thread
      uses it, via :func:`_load_token`.
    """
    if not cfg.enabled:
        return False
    if cfg.write_token_env and os.environ.get(cfg.write_token_env):
        cfg._write_token_secret = os.environ.pop(cfg.write_token_env)
    if not cfg.read_token_env:
        return False
    if os.environ.get(cfg.read_token_env):
        return True
    if not cfg.read_token_file:
        return False
    try:
        raw = Path(cfg.read_token_file).read_text(encoding='utf-8').strip()
    except OSError:
        return False
    if not raw or '\r' in raw or '\n' in raw:
        return False
    os.environ[cfg.read_token_env] = raw
    return True


def scrub_write_token(write_token_env):
    """Guarantee a Maintainer write ticket never lingers in the shared process env.

    Worker subprocesses inherit ``os.environ`` and ``clean_environment()`` only strips
    names containing ``GITLAB``/``MM_``/``FEISHU``/``AGENTSTACK_TOKEN``; a write ticket
    named e.g. ``MR_OPS_WRITE_TOKEN`` would therefore leak to reviewers. This runs on
    the disabled and bad-config paths too (the raw config still carries the env name).
    """
    if write_token_env:
        os.environ.pop(write_token_env, None)


class GitLabOpsClient:
    """Minimal GitLab REST surface with ``PRIVATE-TOKEN`` auth and redacted errors."""

    def __init__(self, cfg):
        self.base = _base(cfg.gitlab_url)
        self.project = quote(cfg.project_path, safe='')
        self._cfg = cfg

    def _request(self, path, method='GET', body=None):
        token = _load_token(self._cfg)
        payload = json.dumps(body).encode('utf-8') if body is not None else None
        request = Request(self.base + '/api/v4' + path, data=payload, method=method,
                          headers={'PRIVATE-TOKEN': token,
                                   'Content-Type': 'application/json'})
        try:
            # Never follow redirects: the default opener forwards PRIVATE-TOKEN (the
            # Maintainer write ticket) to any 3xx target, so a hijacked/moved gateway
            # would leak it. _NoRedirect turns a 3xx into an HTTPError -> RemoteError.
            with build_opener(_NoRedirect()).open(request, timeout=20) as response:
                data = response.read()
                return json.loads(data) if data else None
        except HTTPError as exc:
            status = exc.code
            exc.close()
            raise RemoteError(status) from None
        except (URLError, OSError, ValueError):
            raise RemoteError() from None

    def _mr_path(self, iid):
        return '/projects/' + self.project + '/merge_requests/' + quote(str(iid), safe='')

    def mr(self, iid):
        return self._request(self._mr_path(iid))

    def changes(self, iid):
        data = self._request(self._mr_path(iid) + '/changes')
        changes = data.get('changes') if isinstance(data, dict) else None
        if not isinstance(changes, list):
            raise RemoteError()
        return [c.get('new_path') for c in changes if isinstance(c, dict) and c.get('new_path')]

    def pipeline(self, iid):
        # Target-project association list only: GitLab 14.9 keeps it empty for fork
        # MRs whose pipeline lives in source_project_id, so an empty list here is not
        # evidence that no pipeline exists. _gate_status prefers the MR payload.
        data = self._request(self._mr_path(iid) + '/pipelines?per_page=1')
        items = data if isinstance(data, list) else (data.get('pipelines') if isinstance(data, dict) else None)
        if not items:
            return None
        first = items[0] if isinstance(items[0], dict) else {}
        return {'status': first.get('status'), 'sha': first.get('sha')}

    def pipeline_jobs(self, project_id, pipeline_id):
        """Failed-job detail read in the pipeline's own project domain.

        Returns None when this identity cannot see that project (fork MRs 404 at
        the project layer). Callers treat None as a technical evidence gap, never
        as a reason to pass the gate.
        """
        if not isinstance(project_id, int) or not isinstance(pipeline_id, int):
            return None
        try:
            data = self._request('/projects/%d/pipelines/%d/jobs?per_page=100'
                                 % (project_id, pipeline_id))
        except RemoteError:
            return None
        return data if isinstance(data, list) else None

    def note(self, iid, text, key):
        marker = '[router-delivery:' + key + ']'
        existing = self._request(self._mr_path(iid) + '/notes?per_page=100')
        notes = existing if isinstance(existing, list) else []
        if any(isinstance(n, dict) and marker in (n.get('body') or '') for n in notes):
            return
        self._request(self._mr_path(iid) + '/notes', 'POST', {'body': text + '\n\n' + marker})

    def project_settings(self):
        """Live platform merge requirements for the target project (read-only)."""
        data = self._request('/projects/' + self.project)
        return data if isinstance(data, dict) else None

    def merge(self, iid, sha):
        # sha guard makes GitLab reject if the head drifted after our checks.
        return self._request(self._mr_path(iid) + '/merge', 'PUT',
                             {'sha': sha, 'should_remove_source_branch': False})

    def update_title(self, iid, title):
        # Restore the ingest-time title; used only by the pre-merge title guard.
        return self._request(self._mr_path(iid), 'PUT', {'title': title})


class OpsConfig:
    """Validated ``config.local.json`` ``gitlab_ops`` block plus per-app team routing."""

    def __init__(self, block, package_root=None):
        block = block or {}
        self.raw = block
        self.package_root = package_root
        self.enabled = block.get('enabled') is True
        self.feishu_gateway = block.get('feishu_gateway')
        self.baseline = block.get('baseline', 'dev')
        if type(self.baseline) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./-]{0,199}', self.baseline):
            raise ValueError('gitlab_ops.baseline must be a branch name')
        self.project_id = block.get('project_id')
        self.gitlab_url = block.get('gitlab_url', '')
        self.project_path = block.get('project_path', '')
        self.clone_ops = block.get('clone_ops')
        # Platform-neutral default; production configs always override wt_root.
        self.wt_root = block.get('wt_root', str(Path.home() / '.agentstack-mrwt'))
        self.env_cache_root = block.get('env_cache_root')
        self.cooldown_s = block.get('cooldown_s', 20)
        self.dev_pipeline_wait_s = block.get('dev_pipeline_wait_s', 300)
        self.read_token_env = block.get('read_token_env')
        self.write_token_env = block.get('write_token_env')
        self._write_token_secret = None
        read_file = block.get('read_token_file')
        self.read_token_file = None
        if read_file:
            rp = Path(read_file)
            self.read_token_file = str(rp if rp.is_absolute() else (Path(package_root) / rp))
        token_file = block.get('write_token_file')
        self.write_token_file = None
        if token_file:
            path = Path(token_file)
            self.write_token_file = str(path if path.is_absolute() else (Path(package_root) / path))
        self.app_teams = {}
        for app_key, team in (block.get('app_teams') or {}).items():
            if not isinstance(team, dict) or not team.get('team_id'):
                raise ValueError('gitlab_ops.app_teams entries need a team_id')
            self.app_teams[app_key] = dict(team)
        self.app_column = block.get('app_column', 1)
        self.path_column = block.get('path_column', 2)
        self._apps_entries = None
        apps_tsv = block.get('apps_tsv')
        self.apps_tsv = apps_tsv

    def apps_entries(self):
        if self._apps_entries is None:
            if self.apps_tsv and Path(self.apps_tsv).exists():
                text = Path(self.apps_tsv).read_text(encoding='utf-8-sig')
                self._apps_entries = app_registry.parse(text, self.app_column, self.path_column)
            else:
                # Fall back to the whitelisted dir_prefixes so a partial registry
                # still yields a single-app classification (multi/unbound => None).
                self._apps_entries = [(k, str(v.get('dir_prefix', '')).strip('/'))
                                      for k, v in self.app_teams.items() if v.get('dir_prefix')]
        return self._apps_entries


def classify_app(client, iid, cfg):
    """Return the whitelisted app_key when the MR touches exactly one registered
    app directory that is on the whitelist; otherwise ``(None, reason)``."""
    app_key, reason = app_registry.classify(client.changes(iid), cfg.apps_entries())
    if app_key is None:
        return None, reason
    if app_key not in cfg.app_teams:
        return None, 'non-whitelist'
    return app_key, None


class OpsRouter:
    """Facade the ingress uses to classify an inbound MR against the whitelist.

    Bundles the validated config and a read client; kept tiny so ``gitlab_ingress``
    depends only on ``enabled``/``project_id``/``baseline``/``classify``/``team_for``.
    """

    def __init__(self, cfg, client=None):
        self.cfg = cfg
        self.client = client or GitLabOpsClient(cfg)

    @property
    def enabled(self):
        return self.cfg.enabled

    @property
    def project_id(self):
        return self.cfg.project_id

    @property
    def baseline(self):
        return self.cfg.baseline

    def classify(self, iid):
        return classify_app(self.client, iid, self.cfg)

    def team_for(self, app_key):
        return self.cfg.app_teams.get(app_key)


PIPELINE_OWNER_TARGET = 'target'
PIPELINE_OWNER_FORK = 'fork'
PIPELINE_OWNER_UNKNOWN = 'unknown'
PIPELINE_EVIDENCE_GAP = ('→ 技术证据缺口：不得据此归因作者代码，更不得判 PASS，'
                         '需 job 明细只读授权或 owner 裁定')


def _pipeline_owner(mr, project_id):
    """Which project a pipeline demonstrably belongs to, from the MR payload alone."""
    if not isinstance(project_id, int):
        return PIPELINE_OWNER_UNKNOWN
    if project_id in {mr.get('project_id'), mr.get('target_project_id')}:
        return PIPELINE_OWNER_TARGET
    if project_id == mr.get('source_project_id'):
        return PIPELINE_OWNER_FORK
    return PIPELINE_OWNER_UNKNOWN


def _bound_pipeline(mr, iid):
    """The MR's own head_pipeline, carrying the project it really lives in.

    GitLab 14.9 answers ``/merge_requests/:iid/pipelines`` with ``[]`` for fork MRs
    while the same MR payload reports a real ``head_pipeline`` owned by
    ``source_project_id``, so the payload is the only same-identity read able to
    tell "no pipeline was created" apart from "it ran and failed elsewhere".
    """
    hp = mr.get('head_pipeline')
    if not isinstance(hp, dict) or not hp:
        return None
    return {'status': hp.get('status'), 'sha': hp.get('sha'),
            'project_id': hp.get('project_id'), 'pipeline_id': hp.get('id'),
            'pipeline_iid': hp.get('iid'), 'source': 'mr_payload.head_pipeline',
            'owner': _pipeline_owner(mr, hp.get('project_id'))}


def _pipeline_from_target_domain(client, iid):
    """Association list fallback: scoped to the configured project by construction.

    A 404/5xx here means "no usable pipeline evidence in that domain", which falls
    through to the missing-pipeline block; it is never read as a pass.
    """
    try:
        pipe = client.pipeline(iid)
    except (RemoteError, OSError, ValueError):
        return None
    if not isinstance(pipe, dict) or not pipe:
        return None
    return {'status': pipe.get('status'), 'sha': pipe.get('sha'), 'project_id': None,
            'pipeline_id': None, 'pipeline_iid': None, 'source': 'merge_request/pipelines',
            'owner': PIPELINE_OWNER_TARGET}


def _pipe_binding(mr, iid, provenance):
    """MR / head sha / owning project / global pipeline id / read origin."""
    mr = mr if isinstance(mr, dict) else {}
    bits = ['MR!' + str(iid), 'head=' + str(mr.get('sha') or '')[:12],
            '目标项目=' + str(mr.get('project_id')), '源项目=' + str(mr.get('source_project_id'))]
    if provenance is None:
        bits.append('head_pipeline=' + ('字段缺失' if 'head_pipeline' not in mr else
                                        ('null' if mr.get('head_pipeline') in (None, {}, []) else '不可解析')))
        return '，'.join(bits)
    bits.append('pipeline 属项目=' + str(provenance.get('project_id')))
    bits.append('全局 id=' + str(provenance.get('pipeline_id')))
    bits.append('iid=' + str(provenance.get('pipeline_iid')))
    bits.append('归属=' + str(provenance.get('owner')))
    bits.append('来源=' + str(provenance.get('source')))
    return '，'.join(bits)


def _failed_job_detail(client, provenance):
    """Say whether the failing job names are readable for this identity at all."""
    probe = getattr(client, 'pipeline_jobs', None)
    if probe is None:
        return '；failed job 明细未探测 ' + PIPELINE_EVIDENCE_GAP
    try:
        jobs = probe(provenance.get('project_id'), provenance.get('pipeline_id'))
    except (RemoteError, OSError, ValueError):
        jobs = None
    if jobs is None:
        return ('；failed job 明细对本身份不可读（跨项目不可见 / 404）'
                + ' ' + PIPELINE_EVIDENCE_GAP)
    failed = [str(j.get('name')) for j in jobs
              if isinstance(j, dict) and j.get('status') == 'failed']
    if not failed:
        return '；job 明细可读但无 failed job（状态口径不一致） ' + PIPELINE_EVIDENCE_GAP
    return '；failed job=' + ','.join(failed[:6])


def _gate_status(client, iid, cfg, local_gate=None):
    """Deterministic pre-merge gate. Returns (action, detail) with action in
    ``merge``/``block``/``defer``/``already``.

    Structural guards (MR state, target, head drift, conflict) always stand. A
    platform CI signal that is red, absent or unreadable no longer vetoes on its own
    when the Router carries a *verified* same-SHA local equivalent gate for the one
    scope the user authorised on 2026-11-24 (d365-nano / project 2080 / dev); every
    other app keeps the platform gate untouched, and a stale or ownership-unbound
    pipeline is never substituted."""
    mr = client.mr(iid)
    if not isinstance(mr, dict):
        return 'block', 'MR 状态无法读取'
    if mr.get('state') == 'merged':
        # Crash after our own PUT /merge (or a re-submitted MR): only treat as landed
        # when it merged the intended head into the baseline. Anything else (merged to
        # main, or a drifted head) is never claimed as an auto-merge success.
        if mr.get('target_branch') == cfg.baseline and mr.get('sha') == cfg_head(cfg):
            return 'already', '该 MR 已合并进 ' + cfg.baseline
        return 'block', '该 MR 已并入非本次 ' + cfg.baseline + ' 基线或 head 已漂移，不视为本次自动合并落定'
    if mr.get('state') != 'opened':
        return 'block', 'MR 不是打开状态（' + str(mr.get('state')) + '）'
    if mr.get('target_branch') != cfg.baseline:
        return 'block', '目标分支不是 ' + cfg.baseline + '，永不自动合并'
    if mr.get('sha') != cfg_head(cfg):
        return 'block', 'MR head 与事件 sha 不一致（漂移）'
    bound_author = getattr(cfg, '_intent_author', None)
    if bound_author:
        # A business authorization names the MR author it speaks for; anyone else's
        # MR (or an author drifted since admission) never merges on that grant.
        author = (mr.get('author') or {}).get('username') if isinstance(mr.get('author'), dict) else None
        if author != bound_author:
            return 'block', ('MR 作者与业务授权不一致（' + str(author) + ' ≠ ' + str(bound_author) + '）')
    merge_status = mr.get('merge_status')
    if merge_status in ('checking', 'unchecked', 'cannot_be_merged_recheck'):
        return 'defer', 'merge_status=' + str(merge_status) + '（平台复核暂态，等待）'
    if merge_status != 'can_be_merged':
        return 'block', '与基线存在冲突（merge_status=' + str(merge_status) + '）'
    pipe = _bound_pipeline(mr, iid)
    provenance = pipe or _pipeline_from_target_domain(client, iid)
    if provenance is None:
        # An MR with no pipeline at all on this head is only mergeable when the bound
        # project policy declares there is no CI gate AND the platform itself does not
        # require a successful pipeline. Both facts are read, never assumed; a red or
        # unreadable pipeline still goes to the substitution decision below.
        ci_policy = getattr(cfg, '_intent_ci_policy', None) or {}
        if ci_policy.get('required') is False and ci_policy.get('basis'):
            required = _platform_pipeline_required(client)
            if required is False:
                return 'merge', ('平台未要求流水线（only_allow_merge_if_pipeline_succeeds=false）；'
                                 '项目策略 ci_required=false（依据：' + str(ci_policy['basis'])[:160] + '）；'
                                 + _pipe_binding(mr, iid, None))
            return 'block', ('pipeline 缺失；项目策略声明无 CI 门，但平台要求流水线成功'
                             '（只读回读 only_allow_merge_if_pipeline_succeeds），不合并；'
                             + _pipe_binding(mr, iid, None))
        return _ci_or_local(local_gate, ('pipeline 缺失（本次 head 无 MR pipeline）；'
                                         + _pipe_binding(mr, iid, None)))
    owner = provenance.get('owner')
    if owner == 'unknown':
        return 'block', ('pipeline 归属项目无法绑定，安全阻断（既非目标项目也非 MR 源项目）：'
                         + _pipe_binding(mr, iid, provenance))
    if not provenance.get('sha'):
        return 'block', ('pipeline 未带 sha，无法与本次事件 head 绑定，安全阻断：'
                         + _pipe_binding(mr, iid, provenance))
    if provenance['sha'] != cfg_head(cfg):
        # A pipeline on another sha is never "unusable CI": it is evidence about a
        # different head, so no substitution can be read out of it.
        return 'block', ('pipeline SHA 与 MR head 不一致（过期 pipeline '
                         + str(provenance['sha'])[:12] + '≠' + str(cfg_head(cfg))[:12]
                         + '）：' + _pipe_binding(mr, iid, provenance))
    status = provenance.get('status')
    binding = _pipe_binding(mr, iid, provenance)
    if status == 'success':
        if owner != 'target':
            # A green pipeline inside someone else's fork carries no merge authority for
            # the target project, so it lands on the same substitution decision as a red one.
            return _ci_or_local(local_gate, ('fork 项目 pipeline=success 不作为目标项目合并门依据'
                                             '（不扩大代推/合并信任范围）：' + binding))
        return 'merge', 'pipeline=success ' + binding
    if status in ('running', 'pending', 'created', 'scheduled'):
        return 'defer', 'pipeline=' + str(status) + ' ' + binding
    if status in ('failed', 'canceled', 'skipped'):
        return _ci_or_local(local_gate, 'pipeline=' + str(status) + ' ' + binding +
                            _failed_job_detail(client, provenance))
    return _ci_or_local(local_gate, 'pipeline 状态未知（' + str(status) + '）：' + binding)


def _lg_scope_ok(intent, cfg):
    # Substitution scope comes off the pinned intent triple, never off role text.
    from .handoff import LOCAL_GATE_SCOPE
    spec = intent or {}
    triple = (spec.get('app_key'), spec.get('project_id'),
              spec.get('target') or cfg.baseline)
    return triple == LOCAL_GATE_SCOPE


def _lg_summary(lg):
    checks = lg.get('checks') or []
    codes = ', '.join('%s exit=%s' % (c['name'], c['exit_code']) for c in checks[:6])
    return ('本地等价门 %d 项；范围=%s；环境=%s；依赖=%s；后端合约=%s；e2e=%s；'
            '被替代的平台门=%s（%s）；%s'
            % (len(checks), lg.get('scope'), lg.get('environment'), lg.get('dependencies'),
               lg.get('backend_contract'), lg.get('e2e'), lg.get('substituted_ci_state'),
               lg.get('ci_basis'), codes))


def _trusted_local_gate(intent, cfg):
    """Re-check the Router-verified local evidence against *this* intent and head.

    Admission never trusts a stored claim: the evidence has to name the same iid, the
    exact current head SHA and the configured baseline, sit inside the authorised
    scope, and show every recorded check exiting 0 on that same head with the backend
    contract and e2e actually executed and the scope/environment/deps declared.
    Anything else returns None and the platform gate stands exactly as before."""
    lg = (intent or {}).get('local_gate')
    if not isinstance(lg, dict) or lg.get('verified') is not True:
        return None
    head = str(cfg_head(cfg) or (intent or {}).get('sha') or '').lower()
    if not head or str(lg.get('head_sha', '')).lower() != head:
        return None
    if lg.get('iid') != intent.get('iid') or intent.get('iid') != cfg._intent_iid:
        return None
    if str(lg.get('target') or cfg.baseline) != cfg.baseline:
        return None
    if not _lg_scope_ok(intent, cfg):
        return None
    if not lg.get('backend_contract') or not lg.get('e2e'):
        return None
    for field in ('scope', 'environment', 'dependencies'):
        if not str(lg.get(field, '')).strip():
            return None
    checks = lg.get('checks') or []
    if not checks or not lg.get('covered'):
        return None
    for c in checks:
        if not isinstance(c, dict) or c.get('exit_code') != 0:
            return None
        if str(c.get('sha', '')).lower() not in ('', head):
            return None
    return lg


def _platform_pipeline_required(client):
    """Live ``only_allow_merge_if_pipeline_succeeds``; None (unknown) fails closed."""
    settings = getattr(client, 'project_settings', None)
    if settings is None:
        return None
    try:
        data = settings()
    except RemoteError:
        return None
    value = data.get('only_allow_merge_if_pipeline_succeeds') if isinstance(data, dict) else None
    return value if isinstance(value, bool) else None


def _ci_or_local(local_gate, detail):
    """Substitute a verified same-SHA local equivalent gate for red/absent platform CI.

    Outside the authorised scope, or without complete evidence, this blocks with the
    platform detail unchanged plus what is still missing -- never a silent pass."""
    if local_gate:
        return 'merge', ('同 SHA 本地完整等价门替代平台 CI 门（用户裁定 2026-11-24，'
                         '仅 d365-nano/2080/dev）；平台侧如实记录：' + detail + ' ⇒ '
                         + _lg_summary(local_gate))
    return 'block', detail + ' ⇒ 未取得同 SHA 本地完整等价证据，不视为通过'


def cfg_head(cfg):
    # The intent sha is stashed on the config by the orchestrator per intent.
    return getattr(cfg, '_intent_head', None)


def _ancestor(clone, head, dev):
    """True when head is an ancestor of dev (i.e. already landed)."""
    if not clone or not Path(clone).exists():
        return False
    try:
        result = subprocess.run(['git', '-C', str(clone), 'merge-base', '--is-ancestor', head, dev],
                                capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def git_dev_head(clone, baseline):
    """Current tip of the baseline branch inside the ops clone, or ``None``. The local
    fallback compares the MR head against the *real* dev state, so an unknown baseline
    fails closed instead of vacuously matching ``head`` and passing."""
    if not clone or not Path(clone).exists():
        return None
    from .workspaces import git
    for ref in ('origin/' + str(baseline), str(baseline)):
        try:
            head = git(clone, 'rev-parse', '--verify', ref)
        except Exception:
            head = ''
        if re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', head or ''):
            return head
    return None


def local_test_gate(team_cfg, head_sha, baseline_sha, cfg, run=None):
    """Compare test failures between pure baseline and merge-preview worktrees.

    ``failing(merged) subset-of failing(baseline)`` means no new red. Any uncertainty
    (missing command, unparseable results, no tests, git/worktree failure) blocks --
    the connector never treats "untested" as "passed". ``run`` is injectable for tests.
    """
    test_command = team_cfg.get('test_command')
    if not isinstance(test_command, list) or not test_command or not all(isinstance(a, str) and a for a in test_command):
        return False, '未配置可执行的 test_command，无法证明无新增红'
    if not cfg.clone_ops or not Path(cfg.clone_ops).exists():
        return False, 'ops clone 不存在，无法建对比 worktree'
    runner = run or _default_test_runner(cfg)
    # Prefer the live dev tip in the ops clone; fall back to the caller-provided base.
    dev_head = git_dev_head(cfg.clone_ops, cfg.baseline) or baseline_sha
    if not dev_head or dev_head == head_sha:
        return False, '未能确定基线 head，无法做本地兜底对比（不得把未测当通过）'
    try:
        baseline_failures = runner(dev_head, dev_head)
        merged_failures = runner(dev_head, head_sha)
    except Exception as exc:
        return False, '本地测试执行失败：' + type(exc).__name__
    if baseline_failures is None or merged_failures is None:
        return False, '测试未产出可比较的失败集合'
    new_red = set(merged_failures) - set(baseline_failures)
    if new_red:
        return False, '本地测试新增 ' + str(len(new_red)) + ' 个失败用例'
    return True, '本地基线对比无新增红'


def _default_test_runner(cfg):
    from .workspaces import git  # reuse the credential-stripped git wrapper
    # The MR head lives only on its merge-request ref; a fresh ops clone has no such
    # object, so without fetching it the fallback would fail-closed forever.
    iid = getattr(cfg, '_intent_iid', None)

    def run(base_sha, head_sha):
        stamp = hashlib.sha256((base_sha + head_sha + str(time.time())).encode()).hexdigest()[:16]
        worktree = Path(cfg.wt_root) / ('wt-' + stamp)
        worktree.parent.mkdir(parents=True, exist_ok=True)
        created = False
        team_cfg = getattr(cfg, '_intent_team', {})
        command = team_cfg.get('test_command')
        try:
            git(cfg.clone_ops, 'fetch', '--no-tags', 'origin', cfg.baseline)
            if iid is not None:
                # Best-effort: if the MR ref is unavailable the worktree add below still
                # fails and the gate degrades to the safe blocked path (fail-closed).
                try:
                    git(cfg.clone_ops, 'fetch', '--no-tags', 'origin',
                        '+refs/merge-requests/%s/head:refs/mr-audit-head' % iid)
                except Exception:
                    pass
            git(cfg.clone_ops, 'worktree', 'add', '--detach', str(worktree), head_sha)
            created = True
            if base_sha != head_sha:
                git(str(worktree), 'merge', '--no-edit', base_sha)
            result = subprocess.run(command, cwd=str(worktree), shell=False,
                                    capture_output=True, text=True, encoding='utf-8', timeout=1800,
                                    env=_toolchain_env(team_cfg))
            return _parse_failures(result)
        finally:
            if created:
                try:
                    git(cfg.clone_ops, 'worktree', 'remove', '--force', str(worktree))
                except Exception:
                    logging.warning('local_test_gate worktree cleanup failed for %s', worktree)
    return run


def _toolchain_env(team_cfg):
    """Prepend the per-app native toolchain roots to PATH (node20/uv), reusing the
    persistent per-team cache rather than rebuilding it every run. No credential
    prefixes are carried in (the worker credential-stripping invariant is honored:
    this runs in the Router process, not the worker)."""
    toolchain = team_cfg.get('toolchain') or {}
    env = dict(os.environ)
    roots = [str(r) for r in ([toolchain.get('tool_root')] if toolchain.get('tool_root') else [])
             if r and Path(str(r)).exists()]
    if roots:
        env['PATH'] = os.pathsep.join(roots + [env.get('PATH', '')])
    for key, value in (toolchain.get('env') or {}).items():
        if isinstance(key, str) and isinstance(value, str):
            env[key] = value
    return env


def npm_lockfiles(workspace, dir_prefix, depth=3):
    """Bounded app-local discovery; preserve the caller's path spelling."""
    root = Path(workspace)
    prefix = Path(dir_prefix or '.')
    if prefix.is_absolute() or '..' in prefix.parts:
        raise ValueError('Dependency scope must stay inside the workspace')
    current = root
    for component in prefix.parts:
        current = current / component
        if current.is_symlink():raise ValueError('Dependency scope cannot redirect through a symlink')
    base = root / prefix
    if not base.resolve().is_relative_to(root.resolve()):
        raise ValueError('Dependency scope escapes workspace')
    found = []
    for directory, dirs, names in os.walk(base, followlinks=False):
        current = Path(directory)
        level = len(current.relative_to(base).parts)
        dirs[:] = [name for name in dirs if name not in ('node_modules', '.git')
                   and level < depth and not (current / name).is_symlink()]
        if 'package-lock.json' in names:
            lock = current / 'package-lock.json'
            if lock.is_symlink():raise ValueError('Dependency lockfile symlink unsupported')
            found.append(lock)
    return sorted(found)


def stage_lock_dependencies(cfg, team, workspace):
    """Preparation-phase npm dependency delivery for review/gate workspaces.

    ``npm ci`` runs once per lock SHA into ``env_cache_root``, then the cached tree is
    hardlinked into the workspace. The read-only review phase therefore finds
    node_modules already present and never installs into the protected sandbox
    (the missing step behind 'sandbox has no node_modules', gate exit 127).
    Always returns records; never raises, so a failed install degrades to the
    existing blocked path instead of a half-prepared workspace."""
    records = []
    try:
        cache_root = cfg.env_cache_root and Path(cfg.env_cache_root)
        if not cache_root:
            return [{'status': 'skipped', 'reason': 'env_cache_root unset'}]
        prefix = str(team.get('dir_prefix') or '').strip('/')
        toolchain = team.get('toolchain') or {}
        registry = toolchain.get('npm_registry') or 'https://registry.npmmirror.com'
        cache_root.mkdir(parents=True, exist_ok=True)
        env = _toolchain_env(team)
        for lock in npm_lockfiles(workspace, prefix):
            rel = str(lock.parent.relative_to(Path(workspace)))
            digest = hashlib.sha256(lock.read_bytes()).hexdigest()
            cached = cache_root / digest[:12] / 'node_modules'
            delivered = lock.parent / 'node_modules'
            record = {'path': rel, 'lock_sha256': digest, 'cached': str(cached),
                      'registry': registry, 'npm_ci': 'cache-hit', 'rc': 0}
            if not delivered.is_dir():
                if not cached.is_dir():
                    build = cache_root / (digest[:12] + '.build')
                    try:
                        cached.parent.mkdir(parents=True, exist_ok=True)
                        build.mkdir(parents=True, exist_ok=True)
                        for name in ('package.json', 'package-lock.json'):
                            src = lock.parent / name
                            if src.is_file():
                                shutil.copy2(src, build / name)
                        result = subprocess.run(
                            ['npm', 'ci', '--no-audit', '--no-fund', '--registry=' + registry],
                            cwd=str(build), shell=False, capture_output=True, text=True,
                            encoding='utf-8', env=env, timeout=1800)
                        record.update(npm_ci='installed', rc=result.returncode,
                                      output=(result.stdout or '')[-200:] + (result.stderr or '')[-200:])
                        if result.returncode == 0 and (build / 'node_modules').is_dir():
                            (build / 'node_modules').rename(cached)
                        else:
                            records.append(record)
                            continue
                    finally:
                        shutil.rmtree(build, ignore_errors=True)
                if cached.is_dir():
                    # Python preserves directory symlinks and works on BSD/macOS as well as Linux.
                    delivery = ['hardlink']
                    def link_or_copy(src, dst):
                        import errno
                        try:return os.link(src, dst)
                        except OSError as exc:
                            if exc.errno not in (errno.EXDEV, errno.ENOTSUP, errno.EPERM, errno.EACCES):raise
                            delivery[0] = 'copytree'
                            return shutil.copy2(src, dst)
                    for directory, dirs, files in os.walk(cached, followlinks=False):
                        for name in dirs + files:
                            path = Path(directory) / name
                            if path.is_symlink() and (os.path.isabs(os.readlink(path)) or not path.resolve().is_relative_to(cached.resolve())):
                                raise ValueError('Dependency cache symlink escapes cache')
                    import tempfile
                    staging = Path(tempfile.mkdtemp(prefix='.node_modules-delivery-', dir=delivered.parent))
                    try:
                        shutil.copytree(cached, staging, symlinks=True, copy_function=link_or_copy, dirs_exist_ok=True)
                        staging.rename(delivered)
                    finally:
                        shutil.rmtree(staging, ignore_errors=True)
                    record['delivery'] = delivery[0]
            records.append(record)
    except Exception as exc:
        return [{'status': 'error', 'reason': type(exc).__name__ + ': ' + str(exc)[:300]}]
    return records


def _parse_failures(result):
    """Best-effort comparable failure set. Prefer junit-style names, degrade to
    exit code only when the harness produced no structured names, and refuse to guess
    when output is unreadable (return None -> block)."""
    if result is None:
        return None
    text = (result.stdout or '') + '\n' + (result.stderr or '')
    names = re.findall(r'(?m)^\s*(?:FAILED|FAIL|✗|×)\s+(\S+)', text)
    if names:
        return sorted(set(names))
    if re.search(r'no tests ran|0 tests collected|collected 0 items', text):
        return None
    # Fall back to a single sentinel derived from the exit code so baseline vs merged
    # are still comparable; a nonzero exit that produced no named failure is new red.
    return [] if result.returncode == 0 else ['__exit_' + str(result.returncode)]


def _intent_key(source_key):
    return 'mrmerge.intents:' + source_key


def _mr_label(intent):
    """Title bracket for notices: an absent title must not render as 'None'."""
    title = str(intent.get('mr_title') or '').strip()
    return '\u300c' + title + '\u300d' if title else ''


def _report_note_missing(store, intent):
    """True while this head's report comment is not durable yet.

    Production order is comment -> merge -> one final notice. A merge that runs
    ahead of its report would either need a historical comment after the merge or
    leave the author without the report its verdict points at, so the merge waits
    a cooled round instead."""
    from . import report_publish
    if not report_publish.report_owned(store, intent):
        return False
    project = int(intent.get('project_id') or 0)
    return not store.meta(report_publish.note_key(project, int(intent['iid']),
                                                  str(intent['sha'])))


def _notify(store, intent, result, text):
    if intent.get('admission_version') == 1 and 'notify' not in intent.get('actions', []):
        return
    reply = intent.get('reply') or {}
    # A channel verdict broadcast stays rootless on the main timeline (existing
    # behaviour). A DM route keeps its thread root so the notice lands in the exact
    # thread the author reads, where the bound @mention is verifiable.
    route = {k: v for k, v in reply.items() if k != 'root_id' or reply.get('dm_user')}
    if not route.get('channel_id'):
        # The merge result is a business fact with a required destination; an intent
        # that carries no channel must not disappear silently into the log. Only the
        # explicit task-scoped path has an administrator to tell.
        if intent.get('admission_version') == 1 and intent.get('task_id'):
            try:
                from .admin_alert import enqueue_merge_route_missing
                enqueue_merge_route_missing(store, intent)
            except Exception:
                pass
        return
    from . import report_publish
    if report_publish.report_owned(store, intent):
        # The report owns this head's one final notice: the merge outcome becomes
        # part of it instead of a second, competing line.
        report_publish.record_merge_result(store, intent, result, text, route)
        return
    key = 'mr-merge:' + result + ':' + intent['source_key']
    store.enqueue_notice(route, text, key, intent.get('task_id'))


def _merge_outcome_uncertain(status):
    """True when a merge write may still have taken effect on the server.

    ``None`` means transport died before any status arrived (timeout / lost response);
    5xx means the server may have applied the merge and then failed to answer. Neither
    may be recorded as a deterministic "not merged" outcome, and neither may be blindly
    retried: the caller must re-read through the real recovery entry (``advance``) and
    keep the intent explicitly unconfirmed within the bounded rounds above.
    """
    return status is None or (isinstance(status, int) and status >= 500)


def _merge_write_uncertain(intent):
    """True when a merge write was already attempted and its outcome is still unbound.

    Two persisted shapes mean the same thing for recovery: the result was recorded as
    unknown, or the pending flag reserves a possibly sent request before a crash. Both
    must be settled by read-back only - nothing here proves PUT /merge is idempotent per
    request, so a second write would be a new, possibly duplicate side effect.
    """
    return bool(intent.get('merge_write_pending')) or intent.get('merge_outcome') == 'unknown'


def _enter_merging(intent, detail, store, source_key, now):
    """Move an intent to ``merging`` only when no other merge is mid-flight, so the
    dev baseline advances one MR at a time (the write itself re-checks this)."""
    if _active_merge_owner(store, source_key):
        intent.update(stage='deferred', reason='另一 MR 正在串行合并 dev，等待基线稳定', deferred_at=now)
    else:
        intent.update(stage='merging', reason=detail)


# The MR merge leg moves a defect row exactly like BugLoop's post-merge ``awaiting_table``
# step (bug_loop.py table_status / advance): the fix has landed in dev, so the row goes
# 修复中 -> 待复测 (pending retest). Any other current status is left untouched.
MERGE_DEFECT_EXPECTED = '修复中'
MERGE_DEFECT_TARGET = '待复测'
_DEFAULT_ISSUE_RE = r'#([0-9]+)'


def _issue_ids(text, regex):
    """Defect ids referenced in an MR title/description (BugLoop ``#<n>`` style)."""
    try:
        found = re.findall(regex or _DEFAULT_ISSUE_RE, text or '')
    except re.error:
        found = re.findall(_DEFAULT_ISSUE_RE, text or '')
    return sorted({m if isinstance(m, str) else m[0] for m in found})


def _feishu_table(cfg, team_cfg):
    """Build the shared ``bug_table.FeishuTable`` client from the app's defect-table
    connection settings (gateway + a ``fh_u_`` user token source). Reused verbatim so
    the merge leg and the bug leg obey the identical read-back + ownership rules."""
    from .bug_table import FeishuTable
    conn = team_cfg.get('defect_table_conn') or {}
    base = conn.get('gateway') or cfg.feishu_gateway
    if not base:
        raise ValueError('未配置缺陷表飞书网关')
    token_file = conn.get('token_file')
    if token_file and cfg.package_root and not Path(token_file).is_absolute():
        token_file = str(Path(cfg.package_root) / token_file)
    return FeishuTable(base, token_file=token_file, token_env=conn.get('token_env'),
                       allow_local=bool(conn.get('allow_local', False)))


def make_defect_updater(cfg, table_factory=None):
    """Return the production ``defect`` callable used by ``advance``.

    It mirrors ``bug_loop.BugLoop.table_status``: read the row back, require the local
    agentstack-owned table, transition only ``修复中 -> 待复测`` for issues the MR
    references, then verify identity + status. It never invents a row, never writes a
    table it does not own, and stays inert (a status string, no exception) until an app
    actually configures ``defect_binding`` + ``defect_table_conn``."""
    factory = table_factory or (lambda team_cfg: _feishu_table(cfg, team_cfg))

    def defect(intent, team_cfg, binding, client):
        source = binding.get('source') or {}
        table_cfg = binding.get('defect_table') or {}
        if source.get('provider') != 'local' or table_cfg.get('sync_owner') != 'agentstack':
            return 'skipped', '缺陷表非 agentstack 本地持有，合并腿不改他人表'
        if client is None:
            return 'pending', '缺少 MR 客户端，无法定位缺陷行'
        mr = client.mr(intent['iid'])
        text = ((mr.get('title') or '') + '\n' + (mr.get('description') or '')) if isinstance(mr, dict) else ''
        ids = _issue_ids(text, team_cfg.get('issue_regex'))
        if not ids:
            return 'skipped', '该 MR 未关联缺陷号，无可联动行'
        table = factory(team_cfg)
        changed = done = 0
        problems = []
        for issue_id in ids:
            issue = {'id': issue_id, 'description': text}
            try:
                record = table.record(issue, binding)
                status, rid = record['status'], record['record_id']
                if status == MERGE_DEFECT_TARGET:
                    done += 1
                    continue
                if status != MERGE_DEFECT_EXPECTED:
                    problems.append(str(issue_id) + '（当前状态 ' + str(status) + '）')
                    continue
                table.transition(issue, binding, MERGE_DEFECT_EXPECTED, MERGE_DEFECT_TARGET,
                                 expected_record_id=rid)
                verify = table.record(issue, binding)
                if verify.get('record_id') == rid and verify.get('status') == MERGE_DEFECT_TARGET:
                    changed += 1
                else:
                    problems.append(str(issue_id) + '（回读未确认）')
            except RemoteError as exc:
                problems.append(str(issue_id) + '（远端 ' + str(exc.status) + '）')
            except Exception as exc:
                problems.append(str(issue_id) + '（' + type(exc).__name__ + '）')
        if changed and not problems:
            return 'updated', '缺陷表已联动为「' + MERGE_DEFECT_TARGET + '」共 ' + str(changed) + ' 行'
        if changed:
            return 'partial', '已联动 ' + str(changed) + ' 行；未处理：' + '、'.join(problems)
        if done and not problems:
            return 'already', '关联缺陷行已是「' + MERGE_DEFECT_TARGET + '」'
        return 'failed', ('缺陷表未联动：' + '、'.join(problems) if problems else '关联缺陷行均无需变更')

    return defect


def _sync_defect(store, intent, cfg, defect, client=None):
    """Reuse the BugLoop defect-table semantics; inert when no binding is configured."""
    team_cfg = cfg.app_teams.get(intent['app_key'], {})
    binding = team_cfg.get('defect_binding')
    if not binding:
        return 'skipped', 'app 未配置缺陷表绑定'
    if defect is None:
        return 'pending', '缺陷表客户端未就绪'
    try:
        return defect(intent, team_cfg, binding, client)
    except Exception as exc:
        return 'failed', '缺陷表联动失败：' + type(exc).__name__


def advance(store, source_key, intent, cfg, client, gate=None, defect=None):
    """Advance one intent a single step. Returns the (possibly updated) intent dict.

    ``gate`` and ``defect`` are injectable seams (production uses local_test_gate /
    a FeishuTable-backed callable). The repository/target reservation includes
    both in-flight and unresolved writes, including manual reconciliation holds.
    """
    cfg._intent_head = intent['sha']
    cfg._intent_iid = intent.get('iid')
    cfg._intent_team = cfg.app_teams.get(intent['app_key'], {})
    cfg._intent_author = intent.get('author')
    cfg._intent_ci_policy = intent.get('ci_policy') or {}
    stage = intent['stage']
    now = int(time.time() * 1000)
    # The fixed-JSON local evidence and its check scope reach admission as data, not prose.
    local_gate = _trusted_local_gate(intent, cfg)

    if _merge_write_uncertain(intent) and stage in ('queued', 'merging', 'awaiting_dev_pipeline', 'deferred'):
        # Pending records include crashes after reservation but before sending. Neither
        # that window nor an opened readback authorizes another write.
        intent.update(merge_outcome='unknown', merge_write_pending=None)
        if stage != 'deferred' or now - int(intent.get('deferred_at', 0)) >= max(cfg.cooldown_s, 15) * 1000:
            rounds = int(intent.get('merge_uncertain_rounds') or 0) + 1
            intent['merge_uncertain_rounds'] = rounds
            try:
                mr = client.mr(intent['iid'])
            except RemoteError as exc:
                mr = None
                detail = '回读暂时失败（' + str(exc.status) + '）'
            else:
                detail = '回读尚未确认同一 head/target 已合并'
            mismatch = isinstance(mr, dict) and (
                mr.get('sha') != intent['sha'] or mr.get('target_branch') != intent['target']
                or intent['target'] != cfg.baseline
                or ('iid' in mr and str(mr['iid']) != str(intent['iid']))
                or ('project_id' in mr and str(mr['project_id']) != str(intent['project_id'])))
            if isinstance(mr, dict) and not mismatch and mr.get('state') == 'merged':
                intent.update(stage='landed_verified', merge_outcome=None,
                              reason='回读确认同 head/target 已并入 ' + cfg.baseline)
            elif mismatch or rounds >= MERGE_UNCERTAIN_MAX_ROUNDS:
                intent.update(stage='blocked',
                              reason='合并结果未确认：' + ('回读绑定漂移' if mismatch else detail) +
                              '；需人工核对，保留目标分支合并占用，不自动重发')
            else:
                intent.update(stage='deferred', deferred_at=now,
                              reason='合并结果未确认：' + detail + '；仅只读复核 ' +
                              str(rounds) + '/' + str(MERGE_UNCERTAIN_MAX_ROUNDS))
        intent['updated_at'] = now

    elif stage == 'queued':
        if _report_note_missing(store, intent):
            # The comment is the artifact the final notice links to; the merge is
            # never allowed to overtake it.
            intent.update(stage='deferred', reason=REPORT_NOTE_WAIT_REASON,
                          deferred_at=now)
            intent['updated_at'] = now
            store.set_meta(_intent_key(source_key), intent)
            return intent
        action, detail = _gate_status(client, intent['iid'], cfg, local_gate=local_gate)
        if action == 'defer':
            intent.update(stage='deferred', reason=detail, deferred_at=now)
        elif action == 'block':
            intent.update(stage='blocked', reason=detail)
        elif action == 'already':
            intent.update(stage='awaiting_dev_pipeline', merge_started_at=now, reason=detail)
        elif action == 'merge':
            _enter_merging(intent, detail, store, source_key, now)
        intent['updated_at'] = now

    elif stage == 'merging':
        # Serial guard: never start a merge while another intent is mid-flight.
        if _active_merge_owner(store, source_key):
            intent.update(stage='deferred', reason='另一 MR 正在串行合并 dev，等待基线稳定', deferred_at=now)
        else:
            # Re-read immediately before the privileged write; drift blocks.
            action, detail = _gate_status(client, intent['iid'], cfg, local_gate=local_gate)
            if action == 'already':
                # Crash/duplicate safety: the exact head is already merged, so skip the
                # write and go straight to verification.
                intent.update(stage='awaiting_dev_pipeline', merge_started_at=now, reason=detail)
            elif action != 'merge':
                intent.update(stage='blocked' if action == 'block' else 'deferred',
                              reason='合并前回读复核未通过：' + detail,
                              deferred_at=now if action != 'block' else None)
            if action == 'merge' and not intent.get('web_url'):
                # The link is what makes a notice actionable. Take it from the MR the
                # guard is about to read; never from prose, never from another MR.
                try:
                    live_link = str((client.mr(intent['iid']) or {}).get('web_url') or '')
                except RemoteError:
                    live_link = ''
                if (not live_link.startswith(('http://', 'https://'))
                        or not live_link.endswith('/merge_requests/' + str(intent['iid']))
                        or len(live_link) > 300):
                    live_link = ''
                if live_link:
                    intent['web_url'] = live_link
            if action == 'merge':
                # Title guard: the webhook-ingest snapshot is authoritative. If an
                # external actor renamed the MR after ingest while the sha stayed put
                # (a smoke-test side effect, a manual typo, another agent's probe),
                # restore the original title just before the write so GitLab history,
                # merge notes, and downstream notifications all inherit the true title.
                expected_title = str(intent.get('mr_title') or '')
                if not expected_title:
                    # An operator submit binds iid+head only, so an explicit-path intent
                    # ships without a title. Adopt the live one before the privileged
                    # write: the guard below and the final notice both read
                    # intent['mr_title'], and an empty value both disables the guard and
                    # renders as 'None' in the notification.
                    try:
                        live = client.mr(intent['iid'])
                    except RemoteError:
                        live = None
                    live_title = str(live.get('title') or '') if isinstance(live, dict) else ''
                    if live_title:
                        expected_title = intent['mr_title'] = live_title[:200]
                if expected_title and (intent.get('admission_version')!=1 or 'update_mr' in intent.get('actions',[])):
                    try:
                        live_mr = client.mr(intent['iid'])
                        live_title = str((live_mr or {}).get('title') or '') if isinstance(live_mr, dict) else ''
                        if live_title and live_title != expected_title:
                            client.update_title(intent['iid'], expected_title)
                            if intent.get('admission_version')!=1 or 'notify' in intent.get('actions',[]):client.note(intent['iid'],
                                        '检测到 MR title 与 webhook 入库快照不一致（sha 未变，视为外部改名），'
                                        '已在合并前恢复原 title：' + expected_title,
                                        'mr-title-guard:' + source_key)
                    except RemoteError:
                        # Title restore is best-effort; a transient 5xx must not
                        # strand the intent in a state where merge never happens.
                        pass
                if intent.get('admission_version')!=1 or 'notify' in intent.get('actions',[]):client.note(intent['iid'],
                            'AgentStack 自动门通过，准备合并进 ' + cfg.baseline + '：head=' + intent['sha'][:12] +
                            '，依据：' + intent.get('reason', ''), 'mr-merge-attempt:' + source_key)
                # 记账只在这一个位置发生：先把"写已发起、结果未定"持久落盘再发请求，
                # 崩溃落在请求与结果之间时新进程仍能看到历史，写次数上限不会退化成内存计数。
                intent['merge_writes'] = int(intent.get('merge_writes') or 0) + 1
                intent['merge_write_pending'] = True
                intent['updated_at'] = now
                store.set_meta(_intent_key(source_key), intent)
                try:
                    client.merge(intent['iid'], intent['sha'])
                    intent.update(stage='awaiting_dev_pipeline', merge_started_at=now,
                                  merge_outcome=None, merge_write_pending=None)
                except RemoteError as exc:
                    if exc.status in (400, 405, 406, 409):
                        # Likely already merged; verify by ancestry before declaring success.
                        intent.update(stage='awaiting_dev_pipeline', merge_started_at=now,
                                      merge_outcome='rejected-recheck', merge_write_pending=None,
                                      reason='merge 调用返回 ' + str(exc.status) + '，回读确认是否已落定')
                    elif _merge_outcome_uncertain(exc.status):
                        # 副作用未知：持久记录并转只读回读确认，绝不写成确定失败终态。
                        intent.update(stage='awaiting_dev_pipeline', merge_started_at=now,
                                      merge_outcome='unknown', merge_write_pending=None,
                                      merge_uncertain_rounds=int(intent.get('merge_uncertain_rounds') or 0),
                                      reason='合并结果未知（' +
                                             ('连接超时/响应丢失' if exc.status is None else 'HTTP ' + str(exc.status)) +
                                             '），服务端可能已合并，转只读回读确认，不重复写合并')
                    else:
                        # 确定拒绝（权限/策略/404 等）：仍按原行为阻塞，不盲目重试。
                        intent.update(stage='blocked', merge_outcome='rejected', merge_write_pending=None,
                                      reason='合并请求被确定拒绝（' + str(exc.status) + '）')
        intent['updated_at'] = now

    elif stage == 'awaiting_dev_pipeline':
        mr = client.mr(intent['iid'])
        if isinstance(mr, dict) and mr.get('state') == 'merged':
            # Success is only claimed from a GET that confirms the same head and target.
            # Ancestry alone is never sufficient.
            if mr.get('target_branch') == cfg.baseline and mr.get('sha') == intent['sha']:
                intent.update(stage='landed_verified')
            else:
                intent.update(stage='blocked',
                              reason='merge 后回读 target/sha 与 intent 不一致，不认定落定')
        elif now - intent.get('merge_started_at', now) > cfg.dev_pipeline_wait_s * 1000:
            intent.update(stage='deferred', reason='等待 dev pipeline/落定超时，稍后复核', deferred_at=now)
        intent['updated_at'] = now

    elif stage == 'landed_verified':
        status, detail = _sync_defect(store, intent, cfg, defect, client)
        intent.update(stage='defect_table_updated', defect_status=status, defect_detail=detail)
        intent['updated_at'] = now

    elif stage == 'defect_table_updated':
        intent.update(stage='done')
        dstatus = intent.get('defect_status')
        if dstatus in ('updated', 'already'):
            tail = '，缺陷表已联动（' + str(intent.get('defect_detail')) + '）'
        elif dstatus == 'partial':
            tail = '，缺陷表部分联动（' + str(intent.get('defect_detail')) + '）'
        elif dstatus == 'skipped':
            tail = ''
        else:
            tail = '，⚠️ 缺陷表未联动（' + str(intent.get('defect_detail')) + '）'
        merged_text = ('✅ MR !' + str(intent['iid']) + _mr_label(intent)
                       + '已合并进 ' + cfg.baseline + tail)
        if intent.get('web_url'):
            merged_text += '\n' + str(intent['web_url'])
        _notify(store, intent, 'merged', merged_text)
        # Auto-sync task status: merge succeeded, promote failed→succeeded.
        tid = intent.get('task_id')
        if tid:
            task = store.get(tid)
            if task and task['status'] == 'failed':
                store.db.execute("UPDATE tasks SET status='succeeded',summary=? "
                                  "WHERE id=? AND status='failed'",
                                  ('合并完成，自动升级', tid))
                # Suppress the earlier verbose failed notification.
                store.db.execute("UPDATE outbox SET sent=1 WHERE task_id=? AND sent=0", (tid,))
        intent['updated_at'] = now

    elif stage == 'deferred':
        # ``deferred`` must be self-healing, not terminal: once the pipeline/serial
        # contention settles (backoff elapsed) re-run the deterministic gate.
        if now - int(intent.get('deferred_at', 0)) >= max(cfg.cooldown_s, 15) * 1000:
            intent.update(stage='queued', reason='deferred 冷却结束，重新过门', updated_at=now)
        elif str(intent.get('reason') or '') == REPORT_NOTE_WAIT_REASON \
                and not _report_note_missing(store, intent):
            # The single condition this deferral waited on is now durable; idling out
            # the generic cooldown would guard nothing. The re-entry is still safe:
            # the queued branch re-reads the MR head/pipeline before any write.
            intent.update(stage='queued', reason='报告评论已落库，重新过门', updated_at=now)
        else:
            intent['updated_at'] = now

    # Report a blocked item exactly once, at the moment it transitions to blocked.
    # ``run_ops`` treats ``blocked`` as terminal (it is skipped), so notifying only on
    # entry both guarantees the owner is told and avoids re-pinging every round.
    if intent['stage'] == 'blocked' and stage != 'blocked':
        # 「副作用未知」超上限时只能报未确认，不能误报未合并（也不报成功）。
        head = '合并结果未确认' if _merge_write_uncertain(intent) else '未合并'
        _notify(store, intent, 'blocked',
                '🛑 MR !' + str(intent['iid']) + _mr_label(intent) + head + '：'
                + str(intent.get('reason', '未通过确定性门')) +
                ('，请管理员核对原请求结果，禁止直接重投。' if _merge_write_uncertain(intent)
                 else '，需作者处理后重投。'))

    store.set_meta(_intent_key(source_key), intent)
    store.event(intent.get('task_id'), 'mr_merge_' + intent['stage'],
                {'iid': intent['iid'], 'sha': intent['sha'][:12], 'reason': intent.get('reason'),
                 'defect': intent.get('defect_status')})
    return intent


def _active_merge_owner(store, source_key):
    current = store.meta(_intent_key(source_key)) or {}
    for intent in iter_intents(store):
        if intent['source_key'] == source_key:
            continue
        # An unresolved write keeps its reservation even during backoff or manual
        # handoff. Other repositories/target branches can continue independently.
        if any(current.get(k) is not None and intent.get(k) is not None
               and str(current[k]) != str(intent[k]) for k in ('project_id', 'target')):
            continue
        if intent['stage'] in ('merging', 'awaiting_dev_pipeline') or _merge_write_uncertain(intent):
            return intent['source_key']
    return None


def iter_intents(store):
    result = []
    with store.lock:
        rows = store.db.execute("SELECT key, value FROM metadata WHERE key LIKE 'mrmerge.intents:%'").fetchall()
    for row in rows:
        intent = json.loads(row[1])
        intent.setdefault('source_key', row[0].split('mrmerge.intents:', 1)[1])
        result.append(intent)
    return sorted(result, key=lambda i: i.get('updated_at', 0))


def submit_intent(store, source_key, intent):
    """Idempotently record a merge intent (called from review-finish, never merges here)."""
    with store.transaction():
        key = _intent_key(source_key)
        if store.meta(key):
            return store.meta(key)
        record = dict(intent, source_key=source_key, stage='queued',
                      updated_at=int(time.time() * 1000))
        store.set_meta(key, record)
        store.event(record.get('task_id'), 'mr_merge_queued', {'iid': record['iid'], 'sha': record['sha'][:12]})
        return record


def _run_round(store, cfg, client, stopping, gate=None, defect=None):
    """Advance each non-terminal intent one step, serializing each repository/target.

    Returns True when any intent changed stage (so the caller idles when there is
    nothing to do). Split from ``run_ops`` so the serialization is unit-testable in a
    single deterministic round without spinning the loop thread.

    A single failing intent must not starve the rest of the round, so each ``advance``
    is isolated; the first error of the round is surfaced through ``mrmerge_health``.
    """
    progressed = False
    now = int(time.time() * 1000)
    try:
        intents = list(iter_intents(store))
    except Exception as exc:
        logging.warning('GitLab MR merge round listing failed (%s)', type(exc).__name__)
        store.set_meta('mrmerge_health', 'error:' + type(exc).__name__)
        return progressed
    failures = []
    for intent in intents:
        if stopping.is_set():
            break
        if intent['stage'] in ('done', 'blocked'):
            continue
        # Leave a deferred intent untouched until its backoff elapses (avoids churn).
        if intent['stage'] == 'deferred' and now - int(intent.get('deferred_at', 0)) < max(cfg.cooldown_s, 15) * 1000:
            continue
        before = intent['stage']
        try:
            from .mr_manager import MRManager
            task=store.get(intent.get('task_id',''))
            if not task:
                raise ValueError('Legacy intent has no task-bound admission; reconcile manually')
            advanced = MRManager(store).advance_merge(task, intent['source_key'], dict(intent), cfg, client, gate=gate, defect=defect)
        except Exception as exc:
            # Isolate a poisoned intent (bad data shape, revoked note permission, 4xx) so
            # it cannot stop every other whitelisted MR from advancing this round.
            failures.append(exc)
            logging.warning('GitLab MR merge advance failed for %s (%s)',
                            intent.get('source_key'), type(exc).__name__)
            continue
        if advanced['stage'] != before:
            progressed = True
        # Cooldown after any actual merge attempt (serial baseline stability).
        if advanced['stage'] in ('awaiting_dev_pipeline', 'landed_verified', 'defect_table_updated', 'done'):
            stopping.wait(min(cfg.cooldown_s, 300))
        # advance enforces the repository/target reservation for each intent.
        # Keep visiting other scopes even when this one is waiting on a hold.
    if failures:
        first = failures[0]
        if isinstance(first, RemoteError):
            store.set_meta('mrmerge_health', 'error:' + str(first.status))
        else:
            store.set_meta('mrmerge_health', 'error:' + type(first).__name__)
    else:
        store.set_meta('mrmerge_health', 'connected')
    return progressed


def run_ops(store, cfg, stopping, client_factory=None, gate=None, defect=None):
    """Serialized merge orchestration loop; advances one step per intent per round."""
    client = client_factory(cfg) if client_factory else GitLabOpsClient(cfg)
    while not stopping.is_set():
        if not _run_round(store, cfg, client, stopping, gate=gate, defect=defect):
            stopping.wait(5)
