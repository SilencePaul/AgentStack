"""Operator-owned project policy, shared by routing and MR admission."""
import copy
import json
import time
from datetime import datetime
from pathlib import Path
from .execution import PolicyError
from .mr_manager import ACTIONS
from .runner_rpc import RunnerClient

def apply_standing_pauses(store, registry, project_ids=None):
    """A standing policy pause must stop dispatch before a claim.

    ``prepare`` refuses a paused project, but by then the task is already marked
    running; the refusal becomes a failure and, with no worker factory, a
    persistent ``execution_hold``. Mirror the standing policy into the
    ``project_paused:<id>`` metadata that ``claim`` already honours, and clear only
    the marker this function wrote (a failure pause carries a task id and stays).
    """
    ids = project_ids if project_ids is not None else sorted(
        (registry.data.get('projects') if hasattr(registry, 'data') else {}) or {})
    for pid in ids:
        try:
            paused = bool((registry.current_policy(pid) or {}).get('paused'))
        except Exception:                        # noqa: BLE001 - do not invent a policy
            continue
        key = 'project_paused:' + pid
        current = store.meta(key)
        if paused and not isinstance(current, dict):
            store.set_meta(key, {'reason': 'standing policy paused'})
        elif (not paused and isinstance(current, dict)
              and current.get('reason') == 'standing policy paused'):
            store.set_meta(key, None)


# The Router composes the execution envelope from the registry's execution block.
# A missing key there used to surface as a bare KeyError ("'skills'") after the
# workspace was already prepared; name the gap before any task is claimed.
EXECUTION_REQUIRED = ('socket', 'config_version', 'skill_version', 'skills', 'image')


def gate_policy(policy):
    """The gate half of a project policy, safe for verdict validation.

    ``scope`` authorises business execution; it is not a handoff contract key and
    handing it to ``handoff.consume`` voids the block. Authorization reads the
    scope from the registration, so the snapshot only carries the gate policy."""
    if not isinstance(policy, dict):
        return policy
    return {k: v for k, v in policy.items() if k != 'scope'}


def validate_execution(execution):
    missing = [key for key in EXECUTION_REQUIRED
               if not str((execution or {}).get(key) or '').strip()]
    if missing:
        raise PolicyError('Runner execution configuration is missing: ' + ', '.join(missing))
    return execution


class PreparationFailure(PolicyError):
    """A preparation failure that may still own a live Runner execution.

    ``hold=False`` is a claim the caller can prove: nothing was created, so the
    normal state machine (cli retry with a live read-only GET) owns recovery.
    ``hold=True`` means an execution was started or a cancel was only requested,
    so its cleanup is unproven and dispatch must stop until it is reconciled.
    """

    def __init__(self, message, hold=False, evidence=None):
        super().__init__(message)
        self.hold = bool(hold)
        self.evidence = list(evidence or [])


class ProjectRegistry:
    def __init__(self,data,learning=None,config_path=None,store=None):
        if data.get('version')!=1 or not isinstance(data.get('projects'),dict):
            raise PolicyError('Version-1 project registry required')
        self.data=copy.deepcopy(data);self.learning=learning;self.config_path=config_path;self.store=store
        self.client=RunnerClient(data['runner_socket'])
        for name,entry in self.data['projects'].items():
            p=entry.get('policy',{})
            if p.get('version')!=1 or not set(p.get('actions',[]))<=ACTIONS:
                raise PolicyError('Invalid project policy: '+name)
            if type(p.get('require_tests',True)) is not bool:raise PolicyError('require_tests must be boolean')
            # What a project requires is declared here, next to the actions it grants,
            # so a reviewer cannot decide it and an HR policy can never leak into D365.
            for key in ('ci_required','allow_local_gate'):
                if key in p and type(p[key]) is not bool:raise PolicyError(key+' must be boolean')
            if p.get('ci_required') is False and not str(p.get('ci_basis') or '').strip():
                raise PolicyError('ci_required=false requires the read ci_basis')
            for key in ('required_checks','ci_jobs'):
                value=p.get(key,[])
                if not isinstance(value,list) or not all(isinstance(x,str) and x.strip() for x in value):
                    raise PolicyError(key+' must be a list of names')
            if entry.get('notice') is not None:
                from .business_grant import validate_notice
                entry['notice']=validate_notice(entry['notice'])
            if name=='d365-nano':p['paused']=True
    def entry(self,project):
        try:return copy.deepcopy(self.data['projects'][project])
        except KeyError as exc:raise PolicyError('Project not registered') from exc
    def prepare(self,task):
        continuation=task.get('continuation') or {}
        if continuation and (continuation.get('version')!=2 or not continuation.get('runner_checkpoint')):
            raise PolicyError('Runner checkpoint import required; refusing an unbound legacy checkpoint')
        entry=self.entry(task['project_id'])
        if entry.get('workflow')=='maintenance':
            admission=self.store.meta('maintenance.admission:'+task['id']) if self.store else None
            routes=getattr(self.store,'maintenance_routes',[])
            event=(admission or {}).get('event',{})
            if (not admission or admission['project_id']!=task['project_id'] or admission['source_key']!=task.get('source_key')
                or not any(c['project_id']==task['project_id'] and c['host_id']==admission['host_id']
                    and c['channel_id']==event.get('channel_id') and c['root_id']==event.get('root_id')
                    and event.get('user_id') in c['users'] for c in routes)):
                raise PolicyError('Maintenance intake admission missing or revoked')
            task=copy.deepcopy(task)
            task['project']['readonly_execution']=admission['operation']=='diagnose'
            task['project']['maintenance_context']={'operation':admission['operation'],'host_id':admission['host_id'],'source_event_id':event['id']}
        if entry['policy'].get('paused'):raise PolicyError('Project paused by standing instruction')
        project=copy.deepcopy(task['project']);spec=project.get('mr_review') or {}
        head=spec.get('head') or project.get('base_sha') or entry.get('head')
        if not head:raise PolicyError('Fixed source SHA required before preparation')
        observation=None
        if entry.get('workflow')=='maintenance':
            expected=entry.get('maintenance_context',{}).get('expected_hostname')
            if not expected:raise PolicyError('Maintenance expected hostname required')
            observation=self.client.call('diagnostic',project_id=task['project_id'])
            if observation.get('host_id')!=expected:raise PolicyError('Maintenance host identity mismatch')
        # Each new attempt gets a fresh workspace; legacy checkpoints require explicit import.
        execution = entry.get('execution') or {}
        if execution.get('backend') == 'local-isolated':
            # This backend never asks the Runner to prepare: the tree, the input
            # diff and the mount symlink are local, and the first Runner resource
            # is only created later in the handoff step. A failure here is thus
            # provably pre-execution, but it is still typed instead of leaking an
            # unclassified exception into the scheduler.
            try:
                return self._staged_project(task, entry, head)
            except (PreparationFailure, PolicyError):
                raise
            except Exception as exc:
                raise PreparationFailure('Local preparation failed: %s: %s'
                                         % (type(exc).__name__, exc), hold=False,
                                         evidence=['staging-stage']) from exc
        project = self._prepare_runner(task, entry, head, spec, project, continuation, observation)
        validate_execution(project.get('execution'))
        return project

    def _prepare_runner(self, task, entry, head, spec, project, continuation, observation):
        """Ask the Runner to prepare; from this point an execution may already exist.

        ``client.call('prepare')`` can create the execution before it returns or
        raise, and ``collect`` can fail while the execution is still alive. Every
        exception from here is therefore held strictly: only the scheduler's own
        release proof - no bound execution and no envelope for this task - may
        clear it.
        """
        try:
            result=self.client.call('prepare',project_id=task['project_id'],task_id=task['id'],attempt=task['attempt'],head=head,target=spec.get('target') or entry.get('target_branch'),checkpoint=continuation.get('runner_checkpoint'))
            if result.get('remote')!=entry.get('remote'):
                self.client.call('cancel',execution_id=result['execution_id'])
                # The cancel was only requested; its cleanup receipt is unproven.
                raise PreparationFailure('Runner source remote differs from project registry', hold=True)
            deadline=time.monotonic()+600
            while True:
                state=self.client.call('collect',execution_id=result['execution_id'])
                if state is not None:break
                if time.monotonic()>deadline:
                    self.client.call('cancel',execution_id=result['execution_id'])
                    raise PreparationFailure('Workspace preparation timeout', hold=True)
                time.sleep(.2)
            if state['status']!='reported_unverified' or not state['cleanup_confirmed'] or not state.get('background_complete'):
                raise PreparationFailure('Workspace preparation failed: '+state.get('reason',state['status']),
                                         hold=True, evidence=state.get('evidence'))
            project.update(path=result['workspace'],checkout_root=result['workspace'],source_path=entry.get('remote','registered-remote'),
                           source_scope=entry.get('source_scope','.'),base_sha=head,task_id=task['id'],workspace_mode='git',policy=gate_policy(entry['policy']),
                           effective_rules=self.data.get('common_rules','')+'\n'+entry.get('rules',''),
                           workflow=entry.get('workflow','team'),execution={**entry['execution'],'socket':self.data['runner_socket']})
            if entry.get('workflow')=='maintenance':
                project['task_kind']='maintenance'
                from .maintenance_runner import maintenance_context
                project['maintenance_context']=maintenance_context(entry,project.get('maintenance_context',{}),head,
                    observation)
            if self.learning:
                project['learning_snapshot']=self.learning.snapshot(task['project_id'],entry['execution']['config_version'])
            project['learning_replay']=entry.get('learning_replay',[])
            project['learning_baseline']=entry.get('learning_baseline',[])
            project['verified_toolchain']=entry.get('verified_toolchain',{})
            validate_execution(project.get('execution'))
            return project
        except PreparationFailure:
            raise
        except Exception as exc:
            raise PreparationFailure('Runner preparation failed: %s: %s'
                                     % (type(exc).__name__, exc), hold=True) from exc

    def _ops_router(self):
        if not self.config_path:
            raise PolicyError('MR readback requires the project config path')
        from .gitlab_ingress import _load_ops
        ops = _load_ops(self.config_path)
        if ops is None:
            raise PolicyError('MR readback requires gitlab_ops enabled')
        return ops

    def _read_pinned_mr(self, spec, claimed=None):
        """Read the pinned MR once, read-only, and prove it is still the bound one.

        Both entrances use it: a fresh auto-stage and a retry that reuses a staged
        checkout. It supplies the facts an ingress event never carries - the pinned
        base SHA, the author identity and the creation time - and refuses every
        drift a task snapshot cannot see: closed, draft, another project, another
        head, another target, a missing base, or a base the snapshot/evidence did
        not record.
        """
        iid = spec.get('iid')
        head = str(spec.get('head') or '').lower()
        if not iid or not head:
            raise PolicyError('Automatic preparation requires a pinned MR binding')
        try:
            mr = self._ops_router().client.mr(int(iid))
        except PolicyError:
            raise
        except Exception as exc:
            raise PolicyError('MR readback failed: ' + type(exc).__name__) from exc
        if not isinstance(mr, dict):
            raise PolicyError('MR readback returned no merge request')
        project_id = mr.get('project_id')
        if project_id not in (None, '') and str(project_id) != str(spec.get('project_id')):
            raise PolicyError('MR readback names another GitLab project')
        if mr.get('state') != 'opened':
            raise PolicyError('MR is no longer open; automatic preparation refused')
        if mr.get('draft') is True or mr.get('work_in_progress') is True:
            raise PolicyError('MR is a draft; automatic preparation refused')
        if str(mr.get('sha') or '').lower() != head:
            raise PolicyError('MR head advanced before preparation; this attempt is superseded')
        target = str(mr.get('target_branch') or '').lower()
        if str(spec.get('target') or '').lower() != target:
            raise PolicyError('MR target branch differs from the bound target')
        base = str(((mr.get('diff_refs') or {}).get('base_sha')) or '').lower()
        if len(base) != 40:
            raise PolicyError('MR readback has no pinned base SHA')
        for label, claimed_base in (claimed or {}).items():
            # A snapshot or evidence file may not pin a base the MR no longer has:
            # the diff under review would silently become another change set.
            if claimed_base and str(claimed_base).lower() != base:
                raise PolicyError('MR base drifted from the ' + label)
        author = mr.get('author') or {}
        return {'base': base, 'title': str(mr.get('title') or '')[:200],
                'web_url': str(mr.get('web_url') or ''),
                'author': str(author.get('username') or ''),
                'author_id': int(author.get('id') or 0),
                'created_at': str(mr.get('created_at') or '')}

    def _auto_stage(self, task, entry):
        """Derive the staged pair from the pinned MR identity, read-only.

        The MR is read back once: it must still be open, still at the pinned head
        and still target the bound branch, and it supplies the base SHA the ingress
        event does not carry. The worktree is isolated per head; the mount swap and
        evidence file are proved by stage_isolated.
        """
        cfg = entry.get('staging') or {}
        if cfg.get('enabled') is not True:
            raise PolicyError('Staged checkout requires path and evidence')
        raw = dict(task['project'].get('mr_review') or {})
        spec = dict(raw)
        # The registry row may supply the project/target a task is allowed to name;
        # the MR identity itself (iid, head) must already be pinned in the snapshot.
        for key in ('project_id', 'target'):
            if spec.get(key) in (None, ''):
                spec[key] = (entry.get('mr_review') or {}).get(key)
        facts = self._read_pinned_mr(spec)
        head = str(spec.get('head') or '').lower()
        title, web_url, base = facts['title'], facts['web_url'], facts['base']
        from .explicit_task import stage_isolated, validate_binding
        binding = validate_binding({'project_id': spec.get('project_id'),
                                    'iid': int(spec['iid']), 'head': head, 'base': base,
                                    'target': str(spec.get('target') or '').lower(),
                                    'title': title, 'web_url': web_url})
        # Business facts travel with the task: the notice needs the real title/link.
        merged = dict(raw)
        merged.setdefault('mr_title', title)
        merged.setdefault('web_url', web_url)
        merged['base'] = base
        for key in ('project_id', 'target'):
            if merged.get(key) in (None, ''):
                merged[key] = spec[key]
        task['project']['mr_review'] = merged
        staged = stage_isolated(binding, cfg['repo'], cfg['root'], cfg['mount'], cfg['input'])
        staged['binding'] = facts
        return staged

    def _authority_scope(self, entry, spec, staged, paths):
        """The approved policy's own limits, read from the registration only.

        Author, T0, GitLab project, target branch and the changed-path prefix are
        the four facts the operator approved; a task snapshot cannot widen them.
        Every limit is mandatory once the policy authorises business execution, so
        a missing scope is a normal-entrance refusal with one admin alert, never a
        silent downgrade to read-only and never a permanent pending.
        """
        policy = entry.get('policy') or {}
        actions = [a for a in (policy.get('actions') or []) if a in ('merge_mr', 'notify')]
        if 'merge_mr' not in actions or 'notify' not in actions:
            return None
        scope = policy.get('scope')
        if not isinstance(scope, dict):
            raise PolicyError('Authorising policy requires its authority scope '
                              '(authors, created_after, target, project_id, path_prefix)')
        binding = staged.get('binding') or {}
        author = str(binding.get('author') or '')
        authors = [str(a) for a in (scope.get('authors') or [])]
        wildcard = '*' in authors
        if not authors or (author not in authors and not wildcard):
            raise PolicyError('MR author %r is outside the approved author scope' % author)
        author_ids = [int(a) for a in (scope.get('author_ids') or [])]
        if author_ids and int(binding.get('author_id') or 0) not in author_ids:
            raise PolicyError('MR author id is outside the approved author scope')
        notice = entry.get('notice')
        if not isinstance(notice, dict):
            raise PolicyError('Derived authorization requires the registered business channel')
        if author not in (notice.get('authors') or {}) and not wildcard:
            raise PolicyError('No verified MM identity registered for author ' + author)
        if str(spec.get('project_id')) != str(scope.get('project_id')):
            raise PolicyError('Pinned GitLab project is outside the approved scope')
        if str(spec.get('target') or '') != str(scope.get('target') or ''):
            raise PolicyError('Pinned target branch is outside the approved scope')
        created = str(binding.get('created_at') or '')
        floor = str(scope.get('created_after') or '')
        if not created or not floor:
            raise PolicyError('Approved scope requires the MR creation time and the T0 floor')
        try:
            made = datetime.fromisoformat(created.replace('Z', '+00:00'))
            since = datetime.fromisoformat(floor.replace('Z', '+00:00'))
        except ValueError as exc:
            raise PolicyError('Approved scope time is not ISO-8601') from exc
        if made < since:
            raise PolicyError('MR predates the approved T0; the authority does not reach it')
        prefix = str(scope.get('path_prefix') or '')
        if not prefix:
            raise PolicyError('Approved scope requires a changed-path prefix')
        outside = [p for p in paths if not str(p).startswith(prefix)]
        if outside:
            raise PolicyError('Changed path outside the approved scope: ' + str(outside[0]))
        return scope

    def _derived_grant(self, task, entry, spec, base, staged, paths):
        """This task's minimal grant, derived or already carried and re-proved.

        Derivation needs only operator-owned data: the registered business channel
        (including its author mapping) and the approved standing policy. A task
        snapshot that already carries a grant is re-validated against the pinned
        MR and the current scope, so an edited snapshot can never widen its own
        scope and a withdrawn policy drops the grant immediately.
        """
        from .business_grant import derive, validate as validate_grant
        try:
            scope = self._authority_scope(entry, spec, staged, paths)
        except PolicyError as exc:
            self._report_authority(exc, task)
            raise
        if scope is None:
            return None, None
        notice = entry.get('notice')
        binding = {'project_id': spec.get('project_id'), 'iid': int(spec['iid']),
                   'target': str(spec.get('target') or '').lower(),
                   'head': str(spec.get('head') or '').lower(), 'base': base}
        # The MR readback is the only source for the author identity: a grant the
        # snapshot still carries must name that same author, or it is not this MR's.
        author = str((staged.get('binding') or {}).get('author') or '')
        existing = task['project'].get('business_authorization')
        if isinstance(existing, dict) and str(existing.get('author') or '') == author:
            try:
                return validate_grant(existing, binding, notice=notice), notice
            except PolicyError:
                pass                     # drifted or forged: re-derive below
        try:
            grant = derive(binding, author, notice, entry.get('policy') or {})
        except PolicyError as exc:
            self._report_authority(exc, task)
            raise
        return grant, notice

    def _report_authority(self, exc, task):
        """Report one refused derivation on the normal entrance; never swallow it."""
        if self.store is None:
            return
        try:
            from .admin_alert import _task_context, classify, enqueue
            enqueue(self.store, _task_context(task), stage='authorization_derivation',
                    problem=classify(exc), error=exc)
        except Exception:            # noqa: BLE001 - the refusal itself stands
            pass

    def _staged_project(self, task, entry, head):
        """Bind a pre-staged, operator-verified checkout instead of cloning.

        The local-isolated stack has no source-transport step, so it never runs a
        preparation execution. The operator stages the exact commit and records one
        evidence file; the Router refuses unless that evidence names this tree, this
        pinned head and a clean tree. No other interpretation is accepted.
        """
        bound = task['project'].get('staged_checkout') or {}
        # Never trust a binding copied into the snapshot: the MR readback below is
        # the only source for the author identity, so work on a copy and overwrite.
        staged = dict(bound or (entry.get('staged_checkout') or {}))
        if not (staged.get('path') and staged.get('evidence')):
            # No operator-staged pair: derive it from the pinned MR identity
            # (read-only readback -> isolated worktree -> evidence -> mount swap).
            staged = self._auto_stage(task, entry)
        path = staged.get('path')
        evidence = staged.get('evidence')
        if not path or not evidence:
            raise PolicyError('Staged checkout requires path and evidence')
        try:
            value = json.loads(Path(evidence).read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise PolicyError('Staged checkout evidence is missing or unreadable') from exc
        if not isinstance(value, dict) or value.get('version') != 1 or value.get('clean') is not True:
            raise PolicyError('Staged checkout evidence does not prove a clean tree')
        if str(value.get('head') or '').lower() != str(head).lower():
            raise PolicyError('Staged checkout head differs from the pinned head')
        try:
            stated = Path(str(value.get('path') or '')).resolve()
            tree = Path(path).resolve(strict=True)
        except (OSError, ValueError) as exc:
            raise PolicyError('Staged checkout path is missing') from exc
        if not tree.is_dir() or stated != tree:
            raise PolicyError('Staged checkout evidence names another tree')
        spec = {**(entry.get('mr_review') or {})}
        # Per-task binding: the task names its own MR and tree; the registry entry only
        # supplies the scope a task is allowed to name, so one resident process serves
        # successive MRs without a shared-registry edit or a restart.
        bound_spec = task['project'].get('mr_review') or {}
        for key in ('project_id','iid','head','base','target'):
            if bound_spec.get(key) not in (None,''):spec[key]=bound_spec[key]
        # The MR's own title and link are per-task facts: the registry supplies the
        # scope a task may name, not what that MR is called. Dropping them here made
        # every rebuilt snapshot notify with an empty title (rendered as 'None').
        for key in ('mr_title','web_url'):
            carried = bound_spec.get(key)
            if carried in (None,''):continue
            if not isinstance(carried,str):raise PolicyError(key+' must be a string')
            spec[key]=carried
        spec['head'] = str(head).lower()
        if not spec.get('project_id') or not spec.get('iid'):
            raise PolicyError('Staged review requires a pinned MR binding')
        registered = entry.get('mr_review') or {}
        if registered.get('project_id') and str(spec['project_id']) != str(registered['project_id']):
            raise PolicyError('Explicit binding widens the registered GitLab project')
        if registered.get('target') and str(spec.get('target')) != str(registered['target']):
            raise PolicyError('Explicit binding widens the registered target branch')
        # A reused checkout is still reviewed against the MR as it is now: read it
        # back read-only, take the author identity and base from GitLab, and refuse
        # a closed/draft/superseded MR, another target, or a base that the snapshot
        # or the evidence file pinned differently. The evidence has to record that
        # base, otherwise the tree cannot be re-proved against the MR at all.
        evidence_base = str(value.get('base') or '').lower()
        if len(evidence_base) != 40:
            raise PolicyError('Staged checkout evidence has no pinned base SHA')
        facts = self._read_pinned_mr(spec, claimed={
            'task snapshot': str(bound_spec.get('base') or ''),
            'staged evidence': str(value.get('base') or '')})
        staged['binding'] = facts
        # Re-prove the tree itself: the evidence file's own ``clean`` claim is not
        # trusted, and an empty diff is not a review.
        from .explicit_task import _tree_problem, changed_paths
        problem = _tree_problem(tree, str(head).lower())
        if problem:
            raise PolicyError('Staged checkout is not a clean tree at the pinned head: ' + problem)
        base = facts['base']
        spec['base'] = base
        paths = changed_paths(tree, base, str(head).lower())
        claimed_paths = value.get('changed_paths')
        if isinstance(claimed_paths, list) and sorted(str(p) for p in claimed_paths) != sorted(paths):
            raise PolicyError('Staged checkout evidence names another change set than the tree')
        if not str(spec.get('mr_title') or '').strip():
            spec['mr_title'] = facts['title']
        if not str(spec.get('web_url') or '').strip():
            spec['web_url'] = facts['web_url']
        # Per-task authorization: derived from the registered business channel and
        # the approved standing policy for exactly this bound MR. There is no
        # project-wide merge bit; a policy without merge never derives a grant.
        grant, notice = self._derived_grant(task, entry, spec, base, staged, paths)
        project = copy.deepcopy(task['project'])
        project.update(path=str(tree), checkout_root=str(tree), source_path='staged:' + str(head).lower(),
                       source_scope='.', base_sha=head, task_id=task['id'], workspace_mode='staged',
                       staged_checkout={'path': str(tree), 'evidence': str(evidence)},
                       policy=gate_policy(entry['policy']), mr_review=spec, changed_paths=paths,
                       effective_rules=self.data.get('common_rules', '') + '\n' + entry.get('rules', ''),
                       workflow=entry.get('workflow', 'single'),
                       execution={**entry['execution'], 'socket': self.data['runner_socket']})
        if grant:
            from .business_grant import route
            project['business_authorization'] = grant
            project['business_notice'] = notice
            project['mr_review'] = {**spec, 'merge_eligible': True,
                                    'business_authorization': grant}
            project['mr_route'] = route(grant, notice)
        else:
            # A withdrawn policy must drop a grant the snapshot still carries.
            for key in ('business_authorization', 'business_notice', 'mr_route'):
                project.pop(key, None)
        validate_execution(project.get('execution'))
        return project

    def current_policy(self,project_id):
        if self.config_path:
            import json
            from pathlib import Path
            path=Path(self.config_path)
            if path.stat().st_mode & 0o022:raise PolicyError('Project registry must not be group/world writable')
            data=json.loads(path.read_text())['project_registry']['projects']
            policy=copy.deepcopy(data[project_id]['policy'])
        else:policy=self.entry(project_id)['policy']
        if project_id=='d365-nano':policy['paused']=True
        return policy
