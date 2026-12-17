"""Local-isolated execution backend.

Drives the already verified r5c stack (systemd --user unit + user/mount/net
namespaces + SNI host relay) through the same Runner contract the container
backend implements. It is not a container runtime and it has no host Bash or
legacy Team fallback: an unknown kind, a missing stack file or a failed
preflight is a PolicyError, never a silent downgrade.

Proof model (mirrors the r5c round):
  * preflight  : explicit backend config, stack digest match, the staged handoff
                 contract (both validator files and their single-source digest),
                 egress policy equality with the pinned allowlist, unit free,
                 budgets free, unprivileged userns + slirp4netns available;
  * create     : prompt/envelope/registry written outside the run tree;
  * start      : one bounded orchestrator process (`sbp9_final.py run`) with a
                 per-execution unit and run directory; spawn happens once because
                 the Runner keeps a durable execution row first;
  * inspect    : orchestrator liveness plus unit state, exit code from the
                 orchestrator's own rc file / summary;
  * logs       : the materialised stream (stdout.jsonl, else cli.log);
  * cleanup    : live unit/cgroup/process/cfg proof AND, when the run finished,
                 the stack's own `cleanup.status == clean` summary; any unreadable
                 or missing proof is False (cleanup_unproven), never True.
"""
import json
import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from . import budget_archive
from .execution import PolicyError
from .host_budget import HostEvidenceBudget
from .model_policy import for_role
from .handoff import normalise_policy
# The stack tuple and its digest live with the admission contract, so the field
# probe and the envelope binding can never disagree about which files count.
from .same_uid import STACK_FILES, stack_image

CLEANUP_BLOCKERS = ('cleanup_unproven', 'cleanup_failed', 'cleanup_unknown')
# The validator and the contract module it imports must be proven before a load:
# staged.json records both digests, the Router-module equality and the self-test.
CONTRACT_FILES = ('handoff.py', 'sbp9_handoff.py')
ACTIVE_STATES = ('active', 'activating', 'reloading', 'deactivating')


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def write_json(path, value, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True),
                   encoding='utf-8')
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def sha256_file(path):
    import hashlib
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _unit_name(execution_id):
    suffix = re.sub(r'[^a-z0-9]', '', str(execution_id).lower())[-12:] or 'unknown'
    return 'asbp9-' + suffix


def mr_identity_problem(envelope):
    """Why this review envelope cannot be bound to a pinned MR, or '' when it can.

    A review load without the Router-bound identity would silently fall back to
    whatever the stack image was last pinned to, so it is refused before any load.
    """
    mr = dict(getattr(envelope, 'mr', None) or {})
    try:
        ok = (re.fullmatch(r'[0-9a-f]{40,64}', str(mr.get('base') or ''))
              and mr.get('head') == envelope.head
              and int(mr.get('iid') or 0) > 0
              and int(mr.get('project_id') or 0) > 0
              and bool(str(mr.get('target') or '').strip()))
    except (TypeError, ValueError):
        ok = False
    return '' if ok else 'MR review envelope is missing its pinned MR identity'


def mr_argv(mr):
    """The stack arguments that carry one bound MR identity; empty when unbound.

    Half a binding is never passed on: a record missing any field would raise inside
    the stack's own parsing instead of failing here, and a head without its base is
    exactly the fallback this pipeline exists to prevent.
    """
    mr = dict(mr or {})
    try:
        complete = (re.fullmatch(r'[0-9a-f]{40,64}', str(mr.get('base') or ''))
                    and re.fullmatch(r'[0-9a-f]{40,64}', str(mr.get('head') or ''))
                    and int(mr.get('iid') or 0) > 0
                    and int(mr.get('project_id') or 0) > 0
                    and bool(str(mr.get('target') or '').strip()))
    except (TypeError, ValueError):
        complete = False
    if not complete:
        return []
    return ['--mr-base', str(mr['base']), '--mr-head', str(mr['head']),
            '--mr-iid', str(mr['iid']), '--mr-project-id', str(mr['project_id']),
            '--mr-target', str(mr['target'])]


class LocalIsolatedBackend:
    def __init__(self, config, evidence_root):
        self.config = dict(config)
        self.config.setdefault('projects', {})
        opts = config.get('local_isolated') or {}
        if config.get('backend') != 'local-isolated':
            raise ValueError('LocalIsolatedBackend requires backend=local-isolated')
        for key in ('iso_root', 'backend_root'):
            if not opts.get(key):
                raise ValueError('local_isolated.%s is required' % key)
        self.iso_root = Path(opts['iso_root']).resolve(strict=True)
        self.backend_root = Path(opts['backend_root']).resolve()
        self.bin = self.iso_root / 'bin'
        for name in STACK_FILES:
            if not (self.bin / name).is_file():
                raise ValueError('Isolation stack file missing: ' + name)
        self.payload = opts.get('payload', 'cli')
        # Only forwarded when configured: the default stack behaviour is unchanged.
        self.fake_mode = str(opts.get('fake_mode') or '')
        # The stub payload requires the stack's matching domain fixture (method
        # ``stub-domain-check``), otherwise the sandbox domain gate refuses the
        # payload and the load ends without ever starting it. Empty stays empty so
        # the cli payload keeps the real gate.
        self.domain_fixture = str(opts.get('domain_fixture') or '')
        self.allowed_hosts = list(opts.get('allowed_hosts') or [])
        self.tools = list(opts.get('tools') or [])
        self.remote = opts.get('remote')
        self.workspace = Path(opts.get('workspace') or (self.iso_root / 'src' / 'repo'))
        # The pinned mount may be a symlink to one per-head worktree; only trees
        # under this root may be swapped behind it (explicit_task.stage_isolated).
        self.workspace_root = Path(opts.get('workspace_root')
                                   or (self.iso_root / 'src')).resolve()
        self.skills = Path(opts.get('skills') or (self.iso_root / 'cfg-src' / 'skills'))
        for path in (self.backend_root / 'registry', self.backend_root / 'prompts',
                     self.backend_root / 'logs', self.backend_root / 'summary',
                     self.backend_root / 'cleanup', self.backend_root / 'envelopes'):
            path.mkdir(parents=True, exist_ok=True)
        # Every control-plane file goes through the budget of the attempt it
        # belongs to; one shared instance would charge the newest attempt for an
        # older one's writes, which is exactly the cross-accounting this removes.
        self.state_root = Path(config['state_root']) if config.get('state_root') else None
        self._budgets = {}
        self._budget_lock = threading.Lock()
        self._lock = threading.RLock()
        # Monitor threads are kept so a caller can join them; an exception inside one
        # of them is recorded instead of dying silently in a daemon thread.
        self._watchers = {}
        self._monitor_failures = []

    # ---- per-attempt budget ------------------------------------------------
    def _state_root(self):
        if self.state_root is None:
            raise PolicyError('state_root must be declared for per-attempt evidence accounting')
        return self.state_root

    def _budget_for(self, cid):
        """The ledger of this execution identity, bound to its own attempt file."""
        with self._budget_lock:
            budget = self._budgets.get(cid)
            if budget is not None:
                return budget
            reg = self._reg(cid)
            if not isinstance(reg, dict) or not reg.get('ledger'):
                raise PolicyError('Execution %s has no per-attempt ledger' % cid)
            budget = HostEvidenceBudget(self.iso_root)
            bound = str(budget.bind_state(reg['ledger']))
            if bound != str(reg['ledger']):
                raise PolicyError('Per-attempt ledger does not match the recorded identity')
            self._budgets[cid] = budget
            return budget

    def _ledger_for(self, reg):
        """Re-derive the ledger from the durable row, never from this process."""
        recorded = str(reg.get('ledger') or '')
        if not recorded:
            raise PolicyError('Execution has no per-attempt ledger recorded')
        expected = str(budget_archive.attempt_ledger(self._state_root(),
                                                     reg['task_id'], reg['attempt']))
        if recorded != expected:
            raise PolicyError('Per-attempt ledger does not match the recorded execution identity')
        return recorded

    # ---- budgeted control-plane writes --------------------------------------
    def _budget_json(self, cid, path, value, name, mode=0o600):
        data = json.dumps(value, ensure_ascii=False, indent=2,
                          sort_keys=True).encode('utf-8')
        return self._budget_for(cid).write(path, data, name, mode=mode)

    # ---- registry -----------------------------------------------------------
    def _reg_path(self, cid):
        return self.backend_root / 'registry' / (cid + '.json')

    def _reg(self, cid):
        value = read_json(self._reg_path(cid))
        return value if isinstance(value, dict) else None

    def _update(self, cid, **fields):
        with self._lock:
            path = self._reg_path(cid)
            value = self._reg(cid) or {'cid': cid}
            # A repeated inspect must not buy the same bytes again: only a real
            # field change is a new version that has to be paid for.
            if path.exists() and all(value.get(k) == v for k, v in fields.items()):
                return value
            value.update(fields)
            self._budget_json(cid, path, value, 'backend/registry/' + cid)
            return value

    def _summary(self, cid):
        value = read_json(self.backend_root / 'summary' / (cid + '.json'))
        return value if isinstance(value, dict) else None

    def _copy_summary(self, cid):
        value = read_json(self.iso_root / 'results' / 'summary.json')
        if not (isinstance(value, dict) and value.get('run') == cid):
            return None
        target = self.backend_root / 'summary' / (cid + '.json')
        if read_json(target) == value:
            return value
        self._budget_json(cid, target, value, 'backend/summary/' + cid)
        return value

    # ---- systemd / proc helpers --------------------------------------------
    def _systemctl(self, *args, timeout=10):
        cmd = ['systemctl', '--user'] + list(args)
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return subprocess.CompletedProcess(cmd, -1, '', type(exc).__name__)

    @staticmethod
    def _timeout_left(deadline, default):
        """A child command may only use what the shared cancel deadline has left."""
        if deadline is None:
            return default
        return max(0.0, min(float(default), float(deadline) - time.monotonic()))

    @staticmethod
    def _deadline_spent(deadline):
        return deadline is not None and time.monotonic() >= float(deadline)

    def _unit_state(self, unit, deadline=None):
        result = self._systemctl('show', unit + '.service',
                                 '--property=LoadState', '--property=ActiveState',
                                 '--property=InvocationID', '--property=ControlGroup',
                                 timeout=self._timeout_left(deadline, 10))
        if result.returncode != 0:
            return {'error': (result.stderr or '').strip()[-200:] or 'systemctl failed',
                    'ActiveState': 'unknown', 'LoadState': 'unknown'}
        state = {}
        for line in (result.stdout or '').strip().splitlines():
            if '=' in line:
                key, value = line.split('=', 1)
                state[key] = value.strip()
        return state

    def _unit_cg(self, unit, props=('ControlGroup', 'InvocationID', 'MainPID', 'ActiveState'),
                 deadline=None):
        result = self._systemctl('show', unit + '.service',
                                 *['--property=' + p for p in props],
                                 timeout=self._timeout_left(deadline, 10))
        out = {}
        for line in (result.stdout or '').strip().splitlines():
            if '=' in line:
                key, value = line.split('=', 1)
                out[key] = value.strip()
        return out

    def _pid_matches(self, pid, needle):
        try:
            cmdline = Path('/proc/%d/cmdline' % int(pid)).read_bytes().decode('utf-8', 'replace')
        except (OSError, ValueError):
            return False
        return needle in cmdline

    def _procs_referencing(self, needle):
        found = []
        own = os.getpid()
        for entry in os.listdir('/proc'):
            if not entry.isdigit() or int(entry) == own:
                continue
            try:
                cmdline = Path('/proc/' + entry + '/cmdline').read_bytes()
            except OSError:
                continue
            if not cmdline:
                continue
            if needle.encode() in cmdline:
                found.append(int(entry))
        return found

    def _cgroup_evidence(self, cg):
        if not cg:
            return None
        directory = Path('/sys/fs/cgroup' + cg)
        if not directory.is_dir():
            return {'exists': False}
        try:
            procs = (directory / 'cgroup.procs').read_text().split()
        except OSError:
            procs = None
        events = {}
        try:
            for line in (directory / 'cgroup.events').read_text().splitlines():
                key, value = line.split()
                events[key] = value
        except (OSError, ValueError):
            events = None
        return {'exists': True, 'procs': procs, 'events': events}

    def _active_blockers(self):
        value = read_json(self.iso_root / 'state' / 'blockers.json') or {}
        return [b for b in value.get('blockers') or []
                if b.get('active') and b.get('code') in CLEANUP_BLOCKERS]

    # ---- preflight ----------------------------------------------------------
    def _workspace_head(self, tree):
        """HEAD of the tree actually mounted as /src, or '' when unreadable."""
        try:
            proc = subprocess.run(['git', '-C', str(tree), 'rev-parse', 'HEAD'],
                                  capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return ''
        return proc.stdout.strip().lower() if proc.returncode == 0 else ''

    def _host_budget(self):
        available = None
        try:
            for line in Path('/proc/meminfo').read_text().splitlines():
                if line.startswith('MemAvailable:'):
                    available = int(line.split()[1]) // 1024
                    break
        except (OSError, ValueError):
            available = None
        disk = shutil.disk_usage(str(self.iso_root)).free // (1024 * 1024)
        return available, disk

    def _userns_ok(self):
        if not shutil.which('unshare') or not shutil.which('slirp4netns'):
            return False
        try:
            probe = subprocess.run(['unshare', '-Urn', '/bin/true'],
                                   capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return probe.returncode == 0

    def _staged_contract(self):
        """The staged root must carry one handoff standard, before any load starts.

        state/staged.json is the operator's staging record: the digest of both
        contract files, that bin/handoff.py is byte-identical to this Router's own
        module, and that the staged validator passed its self-test. A missing,
        older or divergent root is refused here -- a dispatch never starts on top
        of a second, unverified standard.
        """
        staged = read_json(self.iso_root / 'state' / 'staged.json')
        if not isinstance(staged, dict):
            raise PolicyError('Staged contract evidence is missing: state/staged.json')
        contract = staged.get('contract')
        if not isinstance(contract, dict) or contract.get('version') != 1:
            raise PolicyError('Staged contract block is missing or not version 1')
        files = contract.get('files')
        files = files if isinstance(files, dict) else {}
        actual = {name: sha256_file(self.bin / name) for name in CONTRACT_FILES}
        for name in CONTRACT_FILES:
            if (files.get(name) or {}).get('sha256') != actual[name]:
                raise PolicyError('Staged %s digest differs from its contract' % name)
        from . import handoff as router_handoff
        source = getattr(router_handoff, '__file__', None)
        if not source or not Path(source).is_file():
            raise PolicyError('Router handoff module has no readable source')
        router_sha = sha256_file(source)
        if actual['handoff.py'] != router_sha:
            raise PolicyError('Staged handoff.py is not this Router contract module')
        if contract.get('same_source') is not True \
                or contract.get('router_handoff_sha256') != router_sha:
            raise PolicyError('Staged contract does not prove one handoff standard')
        selftest = contract.get('validator_selftest')
        if not isinstance(selftest, dict) or selftest.get('ok') is not True:
            raise PolicyError('Staged handoff validator self-test did not pass')
        if contract.get('stack_image') != stack_image(self.iso_root):
            raise PolicyError('Staged contract is bound to another stack image')
        return contract

    def _workspace_problem(self, envelope):
        """Bind the envelope to the pinned mount and to the tree it resolves to.

        The pinned mount may be a symlink to one per-head worktree, so both sides
        are resolved: the tree must live under the declared workspace root and its
        HEAD is re-proved from git here, not trusted from the evidence file or the
        caller. Returns the refusal message, or None when the binding holds.
        """
        try:
            workspace = Path(envelope.workspace).resolve()
            skills = Path(envelope.skills).resolve()
        except (OSError, ValueError):
            return 'Envelope workspace/skills are unreadable'
        if workspace != self.workspace.resolve() or skills != self.skills.resolve():
            return 'Envelope workspace/skills do not map to the pinned mounts'
        if workspace != self.workspace_root and self.workspace_root not in workspace.parents:
            return 'Envelope workspace is outside the declared workspace root'
        head = self._workspace_head(workspace)
        if not head or head != str(getattr(envelope, 'head', '') or '').lower():
            return 'Workspace head does not match the pinned review commit'
        return None

    def preflight(self, envelope):
        proof = {'rootless': False, 'cgroup': False, 'quota': False, 'network': False}
        if envelope.kind != 'mr_review':
            raise PolicyError('Local-isolated backend only serves mr_review; no other entry exists')
        if list(envelope.authorization) != ['read']:
            raise PolicyError('Local-isolated review must stay read-only')
        # A review load without the Router-bound MR identity would silently fall
        # back to whatever the stack image was last pinned to. Refuse it instead.
        problem = mr_identity_problem(envelope)
        if problem:
            raise PolicyError(problem)
        if envelope.image != stack_image(self.iso_root):
            raise PolicyError('Isolation stack digest mismatch; dispatch is bound to another stack')
        self._staged_contract()
        problem = self._workspace_problem(envelope)
        if problem:
            raise PolicyError(problem)
        blockers = self._active_blockers()
        if blockers:
            raise PolicyError('Active cleanup blocker: %s' % blockers[0].get('code'))
        policy = read_json(self.bin / 'egress-policy.json') or {}
        hosts = policy.get('hosts') or []
        proof['network'] = (policy.get('method') == 'sni-host-relay/1'
                            and policy.get('scope') == 'real'
                            and policy.get('tls_verify') is True
                            and sorted(hosts) == sorted(self.allowed_hosts)
                            and sorted(envelope.allowed_hosts) == sorted(hosts)
                            and policy.get('ports') == [443]
                            and all((self.bin / name).is_file() for name in
                                    ('sbp9_egress.py', 'sbp9_egress_relay.py', 'sbp9_netns.py')))
        env_text = (self.bin / 'sbp9_env.sh').read_text(encoding='utf-8', errors='replace')
        proof['quota'] = all(key in env_text for key in
                             ('SBP9_CPU_QUOTA=', 'SBP9_MEM_MAX=', 'SBP9_TASKS_MAX=',
                              'SBP9_RUNTIME_MAX=', 'SBP9_PROPS='))
        if proof['quota']:
            match = re.search(r'^SBP9_TOOLS="([^"]*)"', env_text, re.M)
            proof['quota'] = bool(match) and match.group(1).split(',') == self.tools
        # The stack's own single model source must equal the Router's model for
        # the reviewer role; a diverged env is a refused load, not a fallback.
        model_match = re.search(r'^SBP9_MODEL=([^\s#]+)', env_text, re.M)
        proof['model'] = bool(model_match) and \
            model_match.group(1).strip('\"') == for_role('reviewer')
        # The Router-bound policy arrives inside the envelope; the stack only checks
        # its shape here, so an unexplained "no CI" or an unknown key never reaches a
        # load as a quietly relaxed gate.
        try:
            policy = normalise_policy(envelope.policy)
        except ValueError as exc:
            raise PolicyError('Envelope project policy rejected: ' + str(exc)) from exc
        if policy['allow_local_gate']:
            # The substitution scope is a Router-side (app, project, branch) decision and
            # this stack never receives the app key, so it could only guess. Refuse the
            # load instead of failing a substitution the Router already granted.
            raise PolicyError('Project policy allows a local gate this backend cannot '
                              'scope; a substitution run must not start here')
        state = self._unit_state(_unit_name(envelope.execution_id))
        proof['cgroup'] = ('ActiveState' in state
                           and state.get('ActiveState') not in ACTIVE_STATES
                           and self._systemctl('show-environment').returncode == 0)
        proof['rootless'] = self._userns_ok()
        available, disk = self._host_budget()
        if not (available and available >= 8192 and disk >= 2048):
            proof['quota'] = False
        if not all(proof.values()):
            raise PolicyError('Execution protection unavailable: ' + json.dumps(proof, sort_keys=True))
        return proof

    # ---- backend operations -------------------------------------------------
    def create(self, envelope, prompt):
        if self._active_blockers():
            raise PolicyError('Active cleanup blocker refuses a new load')
        identity = envelope.execution_id
        cid = 'asl-' + identity[3:]
        run_dir = self.iso_root / 'evidence' / 'runs' / cid
        if run_dir.exists():
            raise PolicyError('Run directory already exists for this execution identity')
        if self._reg(cid):
            raise PolicyError('Execution registry entry already exists')
        # One ledger per attempt, kept in the Router-side state root and handed to
        # the stack at start: these control-plane writes and the payload's own
        # reservations land in the same account for this attempt only.
        ledger = budget_archive.attempt_ledger(self._state_root(), envelope.task_id,
                                               envelope.attempt)
        budget = HostEvidenceBudget(self.iso_root)
        budget.bind_state(ledger)
        with self._budget_lock:
            self._budgets[cid] = budget
        prompt_path = self.backend_root / 'prompts' / (cid + '.md')
        budget.write(prompt_path, prompt.encode('utf-8'), 'backend/prompts/' + cid)
        # The stack's strict account walks the whole isolation root, so the two
        # staging declarations the candidate itself placed there (the staged
        # handoff record and the sandbox evidence admission was bound to) must be
        # explained by this attempt's ledger too. They are adopted by rewriting the
        # exact bytes through the same write-ahead budget: nothing the operator
        # staged is silently rewritten, and a later change is charged again and
        # then caught by the size comparison instead of hiding outside the account.
        for name, rel in (('stage:state/staged.json', 'state/staged.json'),
                          ('stage:iso/sandbox-evidence.json', 'sandbox-evidence.json')):
            staged_file = self.iso_root / rel
            if staged_file.is_file():
                budget.write(staged_file, staged_file.read_bytes(), name)
        self._budget_json(cid, self.backend_root / 'envelopes' / (cid + '.json'), {
            'execution_id': identity, 'envelope': envelope.to_dict(),
            'prompt_sha256': __import__('hashlib').sha256(prompt.encode()).hexdigest(),
            'created': time.time()}, 'backend/envelopes/' + cid)
        self._update(cid, execution_id=identity, task_id=envelope.task_id,
                     attempt=envelope.attempt, kind=envelope.kind, image=envelope.image,
                     head=envelope.head, mr=dict(envelope.mr or {}), unit=_unit_name(identity),
                     run_dir=str(run_dir), prompt_file=str(prompt_path),
                     ledger=str(ledger), state='created', created=time.time())
        self._declare_evidence_root()
        return cid

    def _declare_evidence_root(self):
        """Tell the dispatch gate where this backend actually writes evidence.

        Without it the cumulative cap only ever sees finished attempts, so a
        resident process could start new ones indefinitely without tripping it.
        """
        path = self._state_root() / 'evidence-roots.json'
        value = {'roots': [str((self.iso_root / 'evidence' / 'runs').resolve())]}
        if read_json(path) != value:
            write_json(path, value, mode=0o600)

    def start(self, cid):
        reg = self._reg(cid)
        if not reg:
            raise PolicyError('Unknown execution identity')
        if reg.get('started'):
            return
        stored = read_json(self.backend_root / 'envelopes' / (cid + '.json')) or {}
        policy = (stored.get('envelope') or {}).get('policy') or {}
        try:
            normalise_policy(policy)
        except ValueError as exc:
            raise PolicyError('Project policy rejected before start: ' + str(exc)) from exc
        argv = [sys.executable or 'python3', str(self.bin / 'sbp9_final.py'), 'run',
                '--run-dir', reg['run_dir'], '--unit', reg['unit'],
                '--prompt', reg['prompt_file'], '--payload', self.payload,
                '--task-id', reg['task_id'], '--handoff-task-id', reg['task_id'],
                '--attempt', str(reg['attempt']),
                '--budget-state', self._ledger_for(reg),
                '--tree', str(self.workspace),
                '--policy-json', json.dumps(policy, ensure_ascii=False, sort_keys=True)]
        argv += mr_argv(reg.get('mr') or {})
        if self.fake_mode:
            argv += ['--fake-mode', self.fake_mode]
        if self.domain_fixture:
            argv += ['--domain-fixture', self.domain_fixture]
        log_path = self.backend_root / 'logs' / (cid + '.orchestrator.log')
        self._budget_for(cid).append(log_path, ('orchestrator start cid=%s unit=%s\n'
                                                % (cid, reg['unit'])).encode('utf-8'),
                                     'backend/logs/' + cid)
        read_fd, write_fd = os.pipe()
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=write_fd,
                                    stderr=subprocess.STDOUT, start_new_session=True,
                                    close_fds=True)
        except OSError:
            os.close(read_fd)
            raise
        finally:
            os.close(write_fd)
        self._update(cid, started=time.time(), pid=proc.pid, state='starting')
        watcher = threading.Thread(target=self._monitor, args=(cid, proc, read_fd),
                                   name='local-iso-' + cid[-8:], daemon=True)
        self._watchers[cid] = watcher
        watcher.start()

    def join_monitors(self, timeout=5.0):
        """Wait for this backend's monitor threads; returns the cids still alive."""
        deadline = time.monotonic() + float(timeout)
        for thread in list(self._watchers.values()):
            thread.join(max(0.0, deadline - time.monotonic()))
        return [cid for cid, thread in self._watchers.items() if thread.is_alive()]

    def monitor_failures(self):
        """Tracebacks raised inside monitor threads (empty means none were lost)."""
        return list(self._monitor_failures)

    def _note(self, cid, text):
        try:
            self._budget_for(cid).append(
                self.backend_root / 'logs' / (cid + '.orchestrator.log'),
                (text + '\n').encode('utf-8'), 'backend/logs/' + cid)
        except PolicyError:
            pass

    def _drain_log(self, cid, read_fd):
        """One non-blocking pass: move what the child wrote into the budgeted log."""
        try:
            chunk = os.read(read_fd, 65536)
        except (BlockingIOError, InterruptedError):
            return True
        if not chunk:
            return False
        log_path = self.backend_root / 'logs' / (cid + '.orchestrator.log')
        try:
            self._budget_for(cid).append(log_path, chunk, 'backend/logs/' + cid)
        except PolicyError:
            # A refused log chunk must never block the child on a full pipe: the
            # denial is already in the ledger, and continued chunks are drained
            # without being written. The run itself keeps its own status path.
            pass
        return True

    def _monitor(self, cid, proc, read_fd):
        """Run the drain loop; a failure is recorded and surfaced, never swallowed.

        A broken monitor used to leave the registry at 'starting' with the traceback
        printed only to unittest's stderr, so a suite could be green while the drain
        loop never ran. Failures are now attached to the backend and the run row.
        """
        try:
            self._monitor_body(cid, proc, read_fd)
        except Exception as exc:  # noqa: BLE001 - recorded for the caller to assert on
            entry = {'cid': cid, 'error': '%s: %s' % (type(exc).__name__, exc),
                     'traceback': traceback.format_exc()}
            self._monitor_failures.append(entry)
            try:
                self._update(cid, state='monitor_failed', monitor_error=entry['error'])
            except Exception:
                pass
            self._note(cid, 'monitor failed: ' + entry['error'])
        finally:
            try:
                os.close(read_fd)
            except OSError:
                pass

    def _monitor_body(self, cid, proc, read_fd):
        cg = {'ControlGroup': '', 'InvocationID': '', 'MainPID': '', 'ActiveState': ''}
        reg = self._reg(cid) or {}
        unit = reg.get('unit', _unit_name(reg.get('execution_id', cid)))
        os.set_blocking(read_fd, False)
        alive = True
        while proc.poll() is None:
            if not cg['ControlGroup'] or not cg['InvocationID']:
                for key, value in self._unit_cg(unit).items():
                    cg[key] = cg.get(key) or value
            if alive and select.select([read_fd], [], [], 0)[0]:
                alive = self._drain_log(cid, read_fd)
            else:
                time.sleep(0.25)
        # The child is gone; take whatever the pipe still holds before closing it.
        while alive:
            if select.select([read_fd], [], [], 0.2)[0]:
                alive = self._drain_log(cid, read_fd)
            else:
                break
        code = proc.returncode
        if not cg['ControlGroup'] or not cg['InvocationID']:
            for key, value in self._unit_cg(unit).items():
                cg[key] = cg.get(key) or value
        self._update(cid, rc=code, finished=time.time(), cg=cg, state='finished')
        self._copy_summary(cid)

    def inspect(self, cid, deadline=None):
        reg = self._reg(cid)
        if not reg:
            raise PolicyError('Unknown execution identity')
        running = False
        pid = reg.get('pid')
        if pid and os.path.isdir('/proc/%d' % int(pid)) and self._pid_matches(pid, reg['run_dir']):
            running = True
        if not running:
            state = self._unit_state(reg['unit'], deadline=deadline)
            if state.get('ActiveState') in ACTIVE_STATES:
                running = True
        code = None
        if not running:
            if reg.get('rc') is not None:
                code = reg['rc']
            else:
                summary = self._copy_summary(cid) or self._summary(cid)
                if isinstance(summary, dict):
                    code = 0 if summary.get('task_status') == 'success' else 1
        return {'running': running, 'exit_code': code, 'oom': False}

    def logs(self, cid, limit, deadline=None):
        if self._deadline_spent(deadline):
            return b''
        reg = self._reg(cid)
        if not reg:
            return b''
        review = Path(reg.get('archived_to') or reg['run_dir']) / 'e' / 'review'
        for name in ('stdout.jsonl', 'cli.log'):
            path = review / name
            try:
                with open(path, 'rb') as stream:
                    return stream.read(max(0, int(limit)))
            except OSError:
                continue
        return b''

    def stop(self, cid, deadline=None):
        reg = self._reg(cid) or {}
        unit = reg.get('unit')
        # The whole cancel receipt has to be decided inside 10s, so the stop path
        # may not spend 8s waiting for the unit and then another 4s on the
        # orchestrator pid: systemd keeps the stop job after the client gives up,
        # and TimeoutStopSec=10 finishes a unit that ignores SIGTERM on its own.
        if unit:
            self._systemctl('stop', unit + '.service', timeout=self._timeout_left(deadline, 5))
        pid = reg.get('pid')
        if pid and os.path.isdir('/proc/%d' % int(pid)):
            try:
                os.killpg(int(pid), 15)
            except OSError:
                try:
                    os.kill(int(pid), 15)
                except OSError:
                    pass
            deadline_pid = time.monotonic() + 2
            if deadline is not None:
                deadline_pid = min(deadline_pid, float(deadline))
            while time.monotonic() < deadline_pid and os.path.isdir('/proc/%d' % int(pid)):
                time.sleep(0.1)
            if os.path.isdir('/proc/%d' % int(pid)):
                try:
                    os.killpg(int(pid), 9)
                except OSError:
                    try:
                        os.kill(int(pid), 9)
                    except OSError:
                        pass
        self._update(cid, stop_requested=time.time())

    def cleanup(self, cid, deadline=None):
        ok, detail = self._prove_cleanup(cid, deadline=deadline)
        path = self.backend_root / 'cleanup' / (cid + '.json')
        previous = read_json(path)
        # A repeated collect must not buy the same record again; the first written
        # timestamp stands as long as the proof itself is unchanged.
        if not (isinstance(previous, dict) and previous.get('checks') == detail['checks']
                and previous.get('reasons') == detail['reasons']):
            try:
                self._budget_json(cid, path, detail, 'backend/cleanup/' + cid)
            except PolicyError:
                # An unknown identity has no ledger to charge; the proof already
                # says unknown-execution and the caller still gets False.
                pass
        if ok:
            # A clean proof is the only moment an attempt may leave the live
            # evidence tree; the archive is what the cumulative cap counts.
            self._archive(cid)
        return ok

    def _archive(self, cid):
        """Move a cleaned attempt's real evidence under the bounded archive."""
        reg = self._reg(cid) or {}
        source = Path(str(reg.get('run_dir') or ''))
        if not reg.get('run_dir') or not source.exists():
            return reg.get('archived_to')
        try:
            record = budget_archive.archive_attempt(self._state_root(), source,
                                                    reg.get('task_id'), reg.get('attempt'))
        except (OSError, ValueError) as exc:
            self._update(cid, archive_error=type(exc).__name__)
            return None
        if record:
            self._update(cid, archived_to=record['path'], archived_bytes=record['bytes'])
            return record['path']
        return None

    def _prove_cleanup(self, cid, deadline=None):
        detail = {'cid': cid, 'ts': time.time(), 'checks': {}, 'reasons': []}
        checks = detail['checks']
        reg = self._reg(cid)
        if not reg:
            detail['reasons'].append('unknown-execution')
            return False, detail
        unit = reg['unit']
        run_dir = Path(reg['run_dir'])
        if self._deadline_spent(deadline):
            # The proof is the deadline's last consumer: once it is spent the
            # remaining checks cannot be collected honestly, so say exactly that.
            checks['deadline'] = 'spent-before-unit-state'
            detail['reasons'] = ['cancel-deadline-exceeded:before-unit-state']
            return False, detail
        state = self._unit_state(unit, deadline=deadline)
        if state.get('ActiveState') in ACTIVE_STATES:
            # A proof that waits out TimeoutStopSec=10 can only ever land after
            # the 10s cancel bound; systemd keeps the stop job after this short
            # wait gives up, and a still-active unit is reported unproven.
            self._systemctl('stop', unit + '.service', timeout=self._timeout_left(deadline, 2))
            state = self._unit_state(unit, deadline=deadline)
        checks['unit'] = state
        checks['unit_inactive'] = state.get('ActiveState') not in ACTIVE_STATES
        pid = reg.get('pid')
        alive = bool(pid and os.path.isdir('/proc/%d' % int(pid))
                     and self._pid_matches(pid, str(run_dir)))
        if alive:
            self.stop(cid, deadline=deadline)
            deadline_pid = time.monotonic() + 2
            if deadline is not None:
                deadline_pid = min(deadline_pid, float(deadline))
            while time.monotonic() < deadline_pid and os.path.isdir('/proc/%d' % int(pid)):
                time.sleep(0.1)
            alive = os.path.isdir('/proc/%d' % int(pid)) and self._pid_matches(pid, str(run_dir))
        checks['orchestrator_dead'] = not alive
        cfg = run_dir / 'cfg-src'
        if cfg.exists():
            shutil.rmtree(cfg, ignore_errors=True)
        checks['cfg_removed'] = not cfg.exists()
        procs = self._procs_referencing(str(run_dir)) if run_dir.exists() else []
        checks['processes'] = procs
        checks['no_process'] = not procs
        if self._deadline_spent(deadline):
            checks['deadline'] = 'spent-before-stack-proof'
            detail['reasons'] = ['cancel-deadline-exceeded:before-stack-proof']
            return False, detail
        cg = ((reg.get('cg') or {}).get('ControlGroup') or '')
        summary = self._summary(cid)
        if isinstance(summary, dict):
            checks['summary'] = {'run': summary.get('run'),
                                 'cleanup_status': summary.get('cleanup_status'),
                                 'task_status': summary.get('task_status')}
            checks['stack_cleanup'] = (summary.get('run') == cid
                                       and summary.get('cleanup_status') == 'clean'
                                       and bool((summary.get('checks') or {}).get('cleanup')))
        else:
            # 'started' must include the spawn intent itself: when a cancel kills
            # the orchestrator before it can record its cgroup/summary, the unit DID
            # run, so a missing report is not evidence that it never started.
            started = (bool((reg.get('cg') or {}).get('InvocationID'))
                       or bool(reg.get('started'))
                       or (run_dir / 'e' / 'start' / 'run-end.json').exists())
            if not started:
                checks['stack_cleanup'] = True
                checks['stack_cleanup_basis'] = 'load-never-started'
            elif not cg:
                # No cgroup was recorded, so the unit name is the only identity
                # left. Give --collect a bounded moment to unload it, then require
                # it gone; a still-loaded or active unit is never 'clean'.
                after = self._unit_state(unit, deadline=deadline)
                unload_until = time.monotonic() + 1.5
                if deadline is not None:
                    unload_until = min(unload_until, float(deadline))
                while (time.monotonic() < unload_until
                       and after.get('ActiveState') not in ACTIVE_STATES
                       and after.get('LoadState') == 'loaded'):
                    time.sleep(0.05)
                    after = self._unit_state(unit, deadline=deadline)
                checks['unit_after'] = after
                checks['stack_cleanup_basis'] = 'unit-gone-without-orchestrator-report'
                checks['stack_cleanup'] = (after.get('ActiveState') not in ACTIVE_STATES
                                           and after.get('LoadState') == 'not-found')
            else:
                evidence = self._cgroup_evidence(cg)
                checks['cgroup'] = evidence
                if evidence and evidence.get('exists'):
                    checks['stack_cleanup'] = (evidence.get('procs') == []
                                               and (evidence.get('events') or {}).get('populated') == '0')
                else:
                    after = self._unit_state(unit, deadline=deadline)
                    checks['unit_after'] = after
                    checks['stack_cleanup'] = (after.get('ActiveState') not in ACTIVE_STATES
                                               and after.get('LoadState') == 'not-found')
        blocked = [b for b in self._active_blockers()
                   if (b.get('binding') or {}).get('run_dir') == str(run_dir)
                   or b.get('run') == cid]
        checks['blockers'] = [b.get('code') for b in blocked]
        checks['no_blocker'] = not blocked
        keys = ('unit_inactive', 'orchestrator_dead', 'cfg_removed', 'no_process',
                'stack_cleanup', 'no_blocker')
        ok = all(checks.get(key) is True for key in keys)
        detail['reasons'] = [key for key in keys if checks.get(key) is not True]
        return ok, detail

    def stop_probe(self, identity, deadline=None):
        identity = str(identity)
        cid = 'asl-' + identity[3:] if identity.startswith('as-') else ''
        if cid and self._reg(cid):
            ok, _ = self._prove_cleanup(cid, deadline=deadline)
            return ok
        unit = _unit_name(identity)
        state = self._unit_state(unit, deadline=deadline)
        if state.get('ActiveState') in ACTIVE_STATES:
            return False
        if cid:
            run_dir = self.iso_root / 'evidence' / 'runs' / cid
            if run_dir.exists():
                return False
            if self._procs_referencing(str(run_dir)):
                return False
        return True

    # Not implemented for this single read-only review entry: refusing is the
    # fallback, never a host-side substitute.
    def preparation(self, *args, **kwargs):
        raise PolicyError('Local-isolated backend does not prepare workspaces')

    def operation(self, *args, **kwargs):
        raise PolicyError('Local-isolated backend does not export fixed artifacts')

    def artifacts(self, envelope):
        raise PolicyError('Local-isolated backend produces no artifacts')

    def read_artifact(self, envelope, name, offset=0):
        raise PolicyError('Local-isolated backend produces no artifacts')
