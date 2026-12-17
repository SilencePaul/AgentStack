"""Versioned JSON role handoff, the Router's only trusted verdict input.

Prose reports remain for humans and for notifications only. A verdict the Router
cannot bind to this task, this attempt and this MR head SHA, with recorded exit
codes for the checks that actually applied, is never a PASS and never raises a
merge intent. Legacy records carry no block and keep their existing behaviour.
"""
import json
import re
import subprocess
import time
from pathlib import Path

VERSION = 1
FENCE = 'router-handoff'
MAX_BLOCK = 12000
MAX_ITEM = 400
MAX_ITEMS = 20
MAX_CHECKS = 12
CI_STATES = ('success', 'failed', 'canceled', 'running', 'created', 'scheduled',
             'manual', 'pending', 'skipped', 'not-applicable-verified', 'unknown', None)
_FAILED_CI = ('failed', 'canceled')
_SHA_RE = re.compile(r'\A[0-9a-f]{40,64}\Z')
LOCAL_GATE_KEYS = ('substitute', 'scope', 'covered', 'environment', 'dependencies',
                   'backend_contract', 'e2e', 'ci_state', 'ci_basis')
# Standing user ruling (2026-11-24): the platform-red substitution is authorised for
# this one app/project/branch triple. Taken from the Router's own MR binding, never
# from role text, so a reviewer cannot widen its own trust scope.
LOCAL_GATE_SCOPE = ('d365-nano', 2080, 'dev')
# Only a platform gate that is red or unreadable may be substituted; a green or
# still-running gate is never replaced by a local claim.
_SUBSTITUTABLE_CI = ('failed', 'canceled', 'null', 'job404')
_FENCE_RE = re.compile(r'^```' + FENCE + r'[ \t]*\r?\n(.*?)^```[ \t]*(?=\r?$)', re.M | re.S)
# Tolerated transport form: a plain ```json fence whose top-level object carries an
# explicit protocol marker. The marker, not the fence label, is what the Router reads;
# only a single terminal, strictly parsed candidate is adopted and then handed to the
# same validator below -- identity, schema and evidence rules are never relaxed.
PROTOCOL_KEY = 'protocol'
_JSON_FENCE_RE = re.compile(r'^```json[ \t]*\r?\n(.*?)^```[ \t]*(?=\r?$)', re.M | re.S)
_PROTOCOL_RE = re.compile(r'"protocol"\s*:\s*"' + FENCE + r'"')
# An opener is the fence label alone on its line. A prose mention ("router-handoffs")
# or an inline run of backticks is not an opening fence and must not count as present.
_OPENER_RE = re.compile(r'^```' + FENCE + r'[ \t]*\r?$', re.M)

INSTRUCTION = (
    'ROLE HANDOFF CONTRACT (version 1, machine-consumed by the Router; prose is for humans only):\n'
    'End your report with exactly one fenced block and nothing after it:\n'
    '```' + FENCE + '\n'
    '{"version":1,"role":"reviewer","task_id":"<task id>","attempt":<n>,'
    '"mr":{"project_id":<int>,"iid":<int>,"head_sha":"<40 hex>","target":"<branch>"},'
    '"verdict":"PASS|BLOCKED","author_items":["only what the MR author must change"],'
    '"technical_blockers":["Router/platform/environment/evidence facts, never the author\'s code"],'
    '"manual_items":["items needing human decision"],'
    '"suggestions":["optional non-blocking observations, never a reason to refuse"],'
    '"checks":[{"name":"...","kind":"review|test|environment|absence","applicable":true,'
    '"command":"<raw command>","exit_code":<int or null>,'
    '"evidence":"<artifact path>","sha":"<40 hex>"}],'
    '"review":{"summary":"<what you read and concluded>","files":["<repo-relative path>"]},'
    '"ci":{"state":"success|failed|canceled|running|not-applicable-verified|unknown",'
    '"sha":"<40 hex>","pipeline_id":<int|null>,"project_id":<int|null>,'
    '"basis":"<what you read to call it not applicable>"},\n'
    '"local_gate":{"substitute":true,"scope":"<the applicable CI jobs reproduced>",'
    '"covered":["<name of every applicable check reproduced>"],'
    '"environment":"<toolchain version actually used + lockfile installed>",'
    '"dependencies":"<how lockfile deps were staged>","backend_contract":true,"e2e":true,'
    '"ci_state":"failed|canceled|null|job404","ci_basis":"<platform fact read, never an unverified runner cause>"}}\n'
    '```\n'
    'Keep the terminal ROUTER_REVIEW/ROUTER_TEST marker line before the block for readers; the\n'
    'Router closes on this block, and a marker that contradicts it is refused.\n'
    'One string per item, <=%d chars, <=%d items per list, <=%d checks. If the runtime can only emit a\n'
    'json fence, the same single terminal block is accepted only when its object contains\n'
    '"protocol":"router-handoff" and nothing follows it; the dedicated fence above stays preferred.\n'
    'A platform, environment or\n'
    'evidence gap belongs in technical_blockers only; repeating it in author_items violates the\n'
    'contract. Report only what you executed or read: every applicable check needs its raw command\n'
    'and original exit code, and "exit_code":null means it never ran. Audit only: never retry,\n'
    'merge, push or POST any pipeline or job.\n'
    'local_gate is optional and only for the Router-pinned substitution scope: it replaces a red or\n'
    'unreadable platform CI gate only when the reproduced scope covers EVERY applicable check on the\n'
    'same head SHA, with lockfile dependencies and the real toolchain in place. Skipping a backend\n'
    'contract or e2e check for missing dependencies and still claiming a full pass, or quoting a\n'
    'one-off probe on a different toolchain version as equivalence, voids the substitution.\n'
    'Classify every check by kind: review (reading the code), test (a reproduced gate) or\n'
    'environment (probing imports, toolchains, network). A probe that fails on a missing\n'
    'dependency is a recorded platform fact, not a blocker: report it as a kind=environment\n'
    'check with its raw command and exit code, never as an author item and never in\n'
    'manual_items, and never let it alone turn a real code review into BLOCKED. Only a probe\n'
    'that actually prevented evidence belongs in technical_blockers -- and a PASS carrying one\n'
    'is voided. Anything optional that the author need not change goes in suggestions.\n'
    'A negative result -- a symbol, caller or consumer you expect to be gone -- is a\n'
    'kind=absence check carrying {"absence":{"pattern":"<text>","match":"literal|regex",\n'
    '"paths":["<repo-relative file or directory>"]}} and nothing else: this Router runs that\n'
    'search itself in the staged tree on the bound head, and only grep completing with no\n'
    'match counts. Never compose a negation yourself (! grep, "|| true", "test $? -eq 1"),\n'
    'never declare an exit code for an absence check -- it is ignored by design -- and a\n'
    'match, an unreadable path, an invalid regex, a timeout or an unexecuted search never\n'
    'passes. An absence check is never code-review evidence on its own.\n'
    'For a project whose policy makes code reading the evidence, record what you read:\n'
    'either a review object with the repo-relative paths and a summary, or an executed\n'
    'kind=review check carrying its command, exit code and artefact.\n'
    'The Router-bound project policy, not you, decides what this project requires: it can name\n'
    'checks that must appear as applicable, can allow or refuse a local equivalent gate, and\n'
    'can record that this path has no CI gate at all. Never mark a named check applicable=false,\n'
    'never substitute a gate this project does not allow, and never report a pipeline or job you\n'
    'did not actually read.\n'
    'The block must be the last thing in the report, with nothing after it. When a human answer is\n'
    'genuinely essential, emit only the router-receipt block: no verdict marker and no handoff block.\n'
    'An MR review run is the exception: standing user rulings already cover whether a red platform\n'
    'CI gate may be substituted and whether tests may be skipped, so it never asks about those -- it\n'
    'reports PASS, or BLOCKED naming what is still unevidenced.'
    % (MAX_ITEM, MAX_ITEMS, MAX_CHECKS))

_REQUIRED = ('version', 'task_id', 'attempt', 'mr', 'verdict', 'author_items',
             'technical_blockers', 'checks', 'ci')
MISSING = 'missing-handoff-block'
# A check is either code reading, a reproduced gate, an environment probe, or a
# declared negative search. The kind decides only what the Router may waive; it
# never makes a failing real check pass, and an environment probe never becomes the
# author's defect.
CHECK_KINDS = ('review', 'test', 'environment', 'absence')
# A negative search is declared, never shell-composed: this gate runs the search
# itself in the staged tree and only grep's own "completed and matched nothing"
# (raw exit 1) is normalised to success. ``match`` names the pattern language, the
# paths stay repo-relative, and nothing a role reports about having run it counts.
ABSENCE_KEYS = ('pattern', 'match', 'paths')
ABSENCE_MATCHES = ('literal', 'regex')
ABSENCE_MAX_PATHS = 20
ABSENCE_MAX_PATTERN = 300
ABSENCE_TIMEOUT = 60
ABSENCE_PER_FILE = 3
GREP_ENV = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}
POLICY_KEYS = ('version', 'actions', 'require_tests', 'ci_required', 'ci_basis',
               'allow_local_gate', 'required_checks', 'ci_jobs', 'paused')
DEFAULT_POLICY = {'version': 1, 'actions': [], 'require_tests': True,
                  'ci_required': True, 'ci_basis': '', 'allow_local_gate': False,
                  'required_checks': [], 'ci_jobs': [], 'paused': False}


def normalise_policy(policy):
    """The Router-bound project policy for this run, never a role's own claim.

    ``ci_required=False`` is legitimate only with a recorded ``ci_basis`` (what was
    read to prove this path has no such job): an unexplained "no CI here" is
    indistinguishable from a skipped gate and is refused outright. ``required_checks``
    is what stops a reviewer from making a mandated check optional by marking another
    one ``applicable=false``."""
    if policy is None:
        return dict(DEFAULT_POLICY)
    if not isinstance(policy, dict):
        raise ValueError('policy-not-object')
    unknown = sorted(set(policy) - set(POLICY_KEYS))
    if unknown:
        raise ValueError('policy-unknown-key:' + unknown[0])
    merged = dict(DEFAULT_POLICY)
    merged.update({k: v for k, v in policy.items() if k != 'actions'})
    if merged.get('version') != 1:
        raise ValueError('policy-version:' + str(merged.get('version'))[:20])
    for key in ('require_tests', 'ci_required', 'allow_local_gate'):
        if type(merged.get(key)) is not bool:
            raise ValueError('policy-bool:' + key)
    if not isinstance(merged.get('ci_basis'), str):
        raise ValueError('policy-text:ci_basis')
    merged['ci_basis'] = ' '.join(merged['ci_basis'].split())[:MAX_ITEM]
    for key in ('actions', 'required_checks', 'ci_jobs'):
        value = merged.get(key) if key != 'actions' else (policy.get(key) or [])
        if not isinstance(value, list) or not all(
                isinstance(x, str) and x.strip() and len(x) <= 200 for x in value):
            raise ValueError('policy-list:' + key)
        merged[key] = [' '.join(x.split())[:120] for x in value]
    if not merged['ci_required'] and not merged['ci_basis']:
        raise ValueError('policy-ci-basis-required:ci_required=false needs the read basis')
    return merged


def is_bound(mr):
    """True when the Router pinned a full MR identity for this run.

    Only then can a handoff block be compared field-by-field, so only then is the
    block mandatory; an unbound run has no MR to name and keeps the old prose
    behaviour instead of failing on an impossible contract."""
    head = str((mr or {}).get('head') or '').lower()
    iid = (mr or {}).get('iid')
    return bool(_SHA_RE.match(head)) and type(iid) is int and iid > 0


def binding_note(task_id, attempt, mr, artifact):
    """The exact values the Router will compare the block against, plus where the
    Router keeps its own copy. Data to copy verbatim, never new scope."""
    spec = mr or {}
    return ('HANDOFF BINDING (Router-pinned for this run; copy these exact values into '
            'the block identity fields, no invented or reused identifiers):\n'
            'task_id=%s attempt=%s mr.project_id=%s mr.iid=%s mr.head_sha=%s mr.target=%s\n'
            'The Router re-validates every field against this binding and records its own '
            'trusted copy at %s. A missing, malformed, stale or unevidenced block is voided '
            'as a Router-side technical blocker and is never the author\'s defect.'
            % (task_id, attempt, spec.get('project_id'), spec.get('iid'),
               str(spec.get('head') or '').lower(), spec.get('target'), artifact))


def _item_list(value, field):
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise ValueError('bad-field:' + field)
    out = []
    for x in value:
        if not isinstance(x, str) or not x.strip():
            raise ValueError('bad-field:' + field)
        out.append(' '.join(x.split())[:MAX_ITEM])
    return out


def _absence_path(value):
    """One repo-relative path a search may touch; anything else is refused."""
    text = value if isinstance(value, str) else ''
    if (not text or text.startswith('/') or '..' in text.split('/')
            or '\\' in text or any(ord(ch) < 32 for ch in text) or len(text) > 200):
        raise ValueError('bad-field:checks.absence.paths')
    return text


def _normalise_absence(check):
    """The declared negative search, reduced to what this gate can run itself.

    Only a search is accepted: a shell expression, a negation, or a role-supplied
    expectation is not a declaration the gate can verify, so it is refused instead
    of being trusted."""
    spec = check.get('absence')
    if not isinstance(spec, dict):
        raise ValueError('bad-field:checks.absence')
    unknown = sorted(set(spec) - set(ABSENCE_KEYS))
    if unknown:
        raise ValueError('bad-field:checks.absence.' + unknown[0])
    pattern = spec.get('pattern')
    if (not isinstance(pattern, str) or not pattern.strip()
            or len(pattern) > ABSENCE_MAX_PATTERN or pattern.startswith('-')):
        raise ValueError('bad-field:checks.absence.pattern')
    if any(ord(ch) < 32 for ch in pattern):
        raise ValueError('bad-field:checks.absence.pattern')
    match = spec.get('match') or 'literal'
    if match not in ABSENCE_MATCHES:
        raise ValueError('bad-field:checks.absence.match')
    if match == 'regex':
        try:
            re.compile(pattern)
        except re.error:
            raise ValueError('bad-field:checks.absence.regex')
    paths = spec.get('paths')
    if not isinstance(paths, list) or not 1 <= len(paths) <= ABSENCE_MAX_PATHS:
        raise ValueError('bad-field:checks.absence.paths')
    return {'pattern': pattern, 'match': match,
            'paths': [_absence_path(p) for p in paths]}


def absence_run(spec, tree):
    """Run one declared search in the staged tree and keep grep's own result.

    ``raw_exit_code`` is verbatim: 1 means grep completed and found nothing, 0 means
    it found the residue, anything else is a read or pattern error. Only raw 1 is
    clean, and no tree (or a tree that is not the bound head) proves nothing."""
    record = {'pattern': spec['pattern'], 'match': spec['match'],
              'paths': list(spec['paths']), 'raw_exit_code': None,
              'verdict': 'not-executed', 'matched_lines': 0, 'sample': [],
              'tree': '', 'tree_head': None, 'elapsed_ms': 0}
    root = Path(str(tree or ''))
    if not str(tree or '').strip() or not root.is_dir():
        return record
    record['tree'] = str(root)
    try:
        head = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'],
                              capture_output=True, text=True, timeout=20)
        record['tree_head'] = (head.stdout or '').strip().lower() or None
    except (OSError, subprocess.SubprocessError):
        record['tree_head'] = None
    argv = (['grep', '-r', '-n', '-I', '-m', str(ABSENCE_PER_FILE),
             '--binary-files=without-match', '--exclude-dir=.git',
             '-E' if spec['match'] == 'regex' else '-F', '-e', spec['pattern'], '--']
            + list(spec['paths']))
    started = time.monotonic()
    try:
        proc = subprocess.run(argv, cwd=str(root), capture_output=True,
                              timeout=ABSENCE_TIMEOUT, env=GREP_ENV)
    except subprocess.TimeoutExpired:
        record['elapsed_ms'] = int((time.monotonic() - started) * 1000)
        record['verdict'] = 'timeout'
        return record
    except OSError as exc:
        record['verdict'] = 'error'
        record['sample'] = [type(exc).__name__]
        return record
    record['raw_exit_code'] = proc.returncode
    record['elapsed_ms'] = int((time.monotonic() - started) * 1000)
    lines = [line for line in (proc.stdout or b'').decode('utf-8', 'replace').splitlines()
             if line.strip()]
    record['matched_lines'] = len(lines)
    record['sample'] = lines[:5]
    if proc.returncode == 1 and not lines:
        record['verdict'] = 'clean'
    elif proc.returncode == 0:
        record['verdict'] = 'matched'
    else:
        record['verdict'] = 'error'
        if not record['sample']:
            record['sample'] = [line for line in
                                (proc.stderr or b'').decode('utf-8', 'replace').splitlines()
                                if line.strip()][:3]
    return record


def staged_tree(project):
    """The checkout this task's MR was reviewed at, or '' when the run has none.

    Never a guess: an absence search must read the same tree the reviewer read, and
    an empty answer leaves the searches unexecuted (so a PASS is refused) instead of
    silently proving nothing."""
    spec = project or {}
    return str(spec.get('checkout_root') or spec.get('path') or '')


def _run_absence(payload, tree):
    """Execute every declared negative search here, in this gate, before judging.

    The tree's HEAD must be the claimed head: a clean search in another checkout
    says nothing about this MR. The role's own exit code stays in
    ``declared_exit_code`` for the audit and decides nothing."""
    for row in payload['checks']:
        if row['kind'] != 'absence' or not row['applicable']:
            continue
        record = absence_run(row['absence'], tree)
        claim = payload['mr']['head_sha']
        if record['verdict'] == 'clean' and record.get('tree_head') and claim \
                and record['tree_head'] != claim:
            record['verdict'] = 'wrong-tree'
        row['absence'] = dict(row['absence'], **record)
        row['status'] = record['verdict']
        row['exit_code'] = 0 if record['verdict'] == 'clean' else None


def _normalise(data):
    """Return the whitelisted payload, or raise ValueError('code:detail')."""
    if not isinstance(data, dict):
        raise ValueError('not-object:')
    for key in _REQUIRED:
        if key not in data:
            raise ValueError('missing-field:' + key)
    if data['version'] != VERSION:
        raise ValueError('unknown-version:' + str(data['version'])[:20])
    if data['verdict'] not in ('PASS', 'BLOCKED'):
        raise ValueError('bad-verdict:' + str(data['verdict'])[:20])
    task_id = data['task_id']
    if not isinstance(task_id, str) or not re.fullmatch(r'[0-9a-f]{12,64}', task_id):
        raise ValueError('bad-field:task_id')
    attempt = data['attempt']
    if type(attempt) is not int or attempt < 1:
        raise ValueError('bad-field:attempt')
    mr = data['mr']
    if not isinstance(mr, dict):
        raise ValueError('bad-field:mr')
    head = mr.get('head_sha')
    if not isinstance(head, str) or not _SHA_RE.match(head):
        raise ValueError('bad-field:mr.head_sha')
    kind=data.get('kind') or 'mr_review'
    if kind not in ('development','mr_review'):raise ValueError('bad-field:kind')
    iid = mr.get('iid')
    if not (kind=='development' and iid is None) and (type(iid) is not int or iid <= 0):
        raise ValueError('bad-field:mr.iid')
    project_id = mr.get('project_id')
    if project_id is not None and type(project_id) is not int:
        raise ValueError('bad-field:mr.project_id')
    target = mr.get('target')
    if target is not None and (not isinstance(target, str) or not 1 <= len(target) <= 200):
        raise ValueError('bad-field:mr.target')
    checks = data['checks']
    if not isinstance(checks, list) or len(checks) > MAX_CHECKS:
        raise ValueError('bad-field:checks')
    rows = []
    for c in checks:
        if not isinstance(c, dict) or not isinstance(c.get('name'), str) or not c['name'].strip():
            raise ValueError('bad-field:checks')
        exit_code = c.get('exit_code')
        if exit_code is not None and type(exit_code) is not int:
            raise ValueError('bad-field:checks.exit_code')
        sha = c.get('sha')
        if sha is not None and (not isinstance(sha, str) or not _SHA_RE.match(sha)):
            raise ValueError('bad-field:checks.sha')
        check_kind = c.get('kind') or 'review'
        if check_kind not in CHECK_KINDS:
            raise ValueError('bad-field:checks.kind')
        absence = _normalise_absence(c) if check_kind == 'absence' else None
        rows.append({
            'name': ' '.join(str(c['name']).split())[:120],
            'kind': check_kind,
            'applicable': bool(c.get('applicable', True)),
            'command': ' '.join(str(c.get('command', '')).split())[:MAX_ITEM],
            # An absence check's exit code is this gate's own, never the role's
            # claim: a self-reported code here is the expect_exit loophole itself.
            'exit_code': None if check_kind == 'absence' else exit_code,
            'declared_exit_code': exit_code if check_kind == 'absence' else None,
            'absence': absence,
            'evidence': ' '.join(str(c.get('evidence', '')).split())[:MAX_ITEM],
            'sha': sha.lower() if isinstance(sha, str) else None})
    ci = data['ci']
    if not isinstance(ci, dict) or 'state' not in ci or ci['state'] not in CI_STATES:
        raise ValueError('bad-field:ci.state')
    ci_sha = ci.get('sha')
    if ci_sha is not None and (not isinstance(ci_sha, str) or not _SHA_RE.match(ci_sha)):
        raise ValueError('bad-field:ci.sha')
    local_gate = None
    if 'local_gate' in data and data['local_gate'] is not None:
        lg = data['local_gate']
        if not isinstance(lg, dict) or set(lg) != set(LOCAL_GATE_KEYS):
            raise ValueError('bad-field:local_gate')
        if not all(isinstance(lg[k], bool) for k in ('substitute', 'backend_contract', 'e2e')):
            raise ValueError('bad-field:local_gate.bool')
        if not all(isinstance(lg[k], str) and lg[k].strip() for k in
                   ('scope', 'environment', 'dependencies', 'ci_basis')):
            raise ValueError('bad-field:local_gate.text')
        if lg['ci_state'] not in _SUBSTITUTABLE_CI:
            raise ValueError('bad-field:local_gate.ci_state')
        covered = lg['covered']
        if not isinstance(covered, list) or not 1 <= len(covered) <= MAX_CHECKS or not all(
                isinstance(x, str) and x.strip() for x in covered):
            raise ValueError('bad-field:local_gate.covered')
        local_gate = {
            'substitute': lg['substitute'],
            'scope': ' '.join(lg['scope'].split())[:MAX_ITEM],
            'covered': [' '.join(str(x).split())[:120] for x in covered],
            'environment': ' '.join(lg['environment'].split())[:MAX_ITEM],
            'dependencies': ' '.join(lg['dependencies'].split())[:MAX_ITEM],
            'backend_contract': lg['backend_contract'], 'e2e': lg['e2e'],
            'ci_state': lg['ci_state'],
            'ci_basis': ' '.join(lg['ci_basis'].split())[:MAX_ITEM]}
    payload = {
        'version': VERSION,
        'role': str(data.get('role', ''))[:20], 'kind':kind,
        'task_id': task_id.lower(),
        'attempt': attempt,
        'mr': {'project_id': project_id, 'iid': iid, 'head_sha': head.lower(),
               'target': target if isinstance(target, str) else None},
        'verdict': data['verdict'],
        'author_items': _item_list(data['author_items'], 'author_items'),
        'technical_blockers': _item_list(data['technical_blockers'], 'technical_blockers'),
        'manual_items': _item_list(data.get('manual_items', []), 'manual_items'),
        'suggestions': _item_list(data.get('suggestions') or [], 'suggestions'),
        'checks': rows,
        'ci': {'state': ci['state'], 'sha': ci_sha.lower() if isinstance(ci_sha, str) else None,
               'pipeline_id': ci.get('pipeline_id') if type(ci.get('pipeline_id')) is int or ci.get('pipeline_id') is None else None,
               'project_id': ci.get('project_id') if type(ci.get('project_id')) is int or ci.get('project_id') is None else None,
               'basis': ' '.join(str(ci.get('basis', '')).split())[:MAX_ITEM]},
        'local_gate': local_gate, 'review': data.get('review')}
    return payload


def local_gate_allowed(mr) -> bool:
    """Is this run inside the standing substitution scope (app / project / branch)?

    Read from the Router's own pinned MR binding, never from role text: a reviewer
    claiming a local gate for another app gets no substitution at all."""
    spec = mr or {}
    triple = (spec.get('app_key'), spec.get('project_id'), spec.get('target'))
    return triple == LOCAL_GATE_SCOPE


def local_gate_defects(payload):
    """Why a claimed local equivalent gate is *not* a complete substitute (empty = it is).

    Fail-closed by construction: every applicable check has to be named in ``covered``,
    the backend contract and e2e have to have actually run, the toolchain and staged
    lockfile dependencies have to be declared, and only a red or unreadable platform
    gate is substitutable -- a green or still-running one never is."""
    lg = payload.get('local_gate')
    if not lg:
        return ['local-gate-absent:no local equivalent gate declared']
    defects = []
    if not lg['substitute']:
        defects.append('local-gate-not-declared-as-substitute')
    if lg['ci_state'] not in _SUBSTITUTABLE_CI:
        defects.append('local-gate-ci-not-substitutable:' + str(lg['ci_state']))
    if not lg['backend_contract']:
        defects.append('local-gate-backend-contract-skipped')
    if not lg['e2e']:
        defects.append('local-gate-e2e-skipped')
    covered = {' '.join(str(x).split()).lower() for x in lg['covered']}
    for c in payload['checks']:
        if c['applicable'] and c.get('kind', 'review') not in ('environment', 'absence') \
                and ' '.join(c['name'].split()).lower() not in covered:
            defects.append('local-gate-scope-gap:' + c['name'][:80])
    return defects


def _evidence_errors(payload, author_items, lg_ok=False, policy=None):
    """Why a *claimed* PASS is not evidenced (empty = clean). Never applied to a
    BLOCKED verdict: a red pipeline with BLOCKED is the normal real case.

    ``policy`` is the Router-bound project policy, so what counts as missing is a
    project fact: a project whose path genuinely has no CI job may pass on code review
    alone, while one that has a gate must show it. ``ci_required`` decides that, never
    the role's wording; an unreadable state stays ``unknown`` either way.

    ``lg_ok`` means the Router already established a complete same-SHA local
    equivalent gate inside the standing substitution scope, so the platform's own
    red/unreadable CI signal stops vetoing on its own (user ruling 2026-11-24).
    Nothing else is waived: unexecuted, failed, or stale checks, author items and
    technical blockers still void the PASS, and a check the policy names stays
    required however the role marks it.

    Environment probes never block: a missing dependency or an unreachable toolchain
    is a platform/environment fact, not the author's code. ``require_tests`` gates
    only *test* checks -- real code review evidence stays mandatory."""
    errors = []
    if payload['verdict'] != 'PASS':
        return errors
    policy = policy or DEFAULT_POLICY
    ci = payload['ci']
    state = ci['state']
    if state in _FAILED_CI:
        if not lg_ok:
            errors.append('ci-failed:' + state)
    elif state == 'not-applicable-verified':
        if not ci['basis'] and policy['ci_required'] and not lg_ok:
            errors.append('ci-applicability-unknown:no traceable basis for not-applicable')
    elif state in (None, 'unknown'):
        if policy['ci_required'] and not lg_ok:
            errors.append('ci-evidence-missing:ci state unreadable')
    elif state != 'success' and policy['ci_required'] and not lg_ok:
        # Still running, manual or skipped is not read evidence; the state is never
        # rewritten to success and the pipeline is reported exactly as it was seen.
        errors.append('ci-not-conclusive:' + str(state))
    applicable = [c for c in payload['checks'] if c['applicable']
                  and c.get('kind', 'review') != 'environment'
                  and not (c.get('kind') == 'test' and not policy['require_tests'])]
    # An absence search is corroboration, never the evidence for a PASS on its own.
    real = [c for c in applicable if c.get('kind') != 'absence']
    if not real:
        errors.append('no-check-evidence:PASS without any applicable check')
    for c in applicable:
        if c.get('kind') == 'absence':
            # Only this gate's own run decides it: clean means grep completed with
            # no match, and the raw code stays beside it in the record.
            status = c.get('status') or 'not-executed'
            if status != 'clean':
                raw = (c.get('absence') or {}).get('raw_exit_code')
                errors.append('absence-%s:%s raw=%s' % (status, c['name'], raw))
            elif c['sha'] and c['sha'] != payload['mr']['head_sha']:
                errors.append('stale-check-evidence:%s bound to %s'
                              % (c['name'], c['sha'][:12]))
            continue
        if c['exit_code'] is None:
            errors.append('check-not-executed:' + c['name'])
        elif c['exit_code'] != 0:
            errors.append('check-failed:%s exit=%d' % (c['name'], c['exit_code']))
        elif c['sha'] and c['sha'] != payload['mr']['head_sha']:
            errors.append('stale-check-evidence:%s bound to %s' % (c['name'], c['sha'][:12]))
    if ci['sha'] and ci['sha'] != payload['mr']['head_sha']:
        errors.append('stale-ci-evidence:pipeline sha %s != head %s'
                      % (ci['sha'][:12], payload['mr']['head_sha'][:12]))
    ran = {' '.join(c['name'].split()).lower() for c in real}
    for name in policy.get('required_checks') or []:
        if name.lower() not in ran:
            errors.append('required-check-missing:' + name[:80])
    if author_items:
        errors.append('author-items-with-pass:' + str(len(author_items)))
    if payload['technical_blockers']:
        errors.append('technical-blocker-with-pass:' + str(len(payload['technical_blockers'])))
    return errors


def _identity_errors(payload, task_id, attempt, mr):
    """Compare the claim against what the Router pinned when it dispatched the task."""
    errors = []
    if task_id and payload['task_id'] != str(task_id).lower():
        errors.append('identity-mismatch:task_id %s != %s'
                      % (payload['task_id'][:12], str(task_id)[:12]))
    if attempt is not None and payload['attempt'] != int(attempt):
        errors.append('identity-mismatch:attempt %s != %s' % (payload['attempt'], attempt))
    bound = mr or {}
    head = bound.get('head')
    if head:
        head = str(head).lower()
        if not _SHA_RE.match(head):
            errors.append('identity-mismatch:bound head is not a full sha')
        elif payload['mr']['head_sha'] != head:
            errors.append('stale-sha:handoff head %s != bound head %s'
                          % (payload['mr']['head_sha'][:12], head[:12]))
    if bound.get('iid') is not None and payload['mr']['iid'] != int(bound['iid']):
        errors.append('identity-mismatch:iid %s != %s' % (payload['mr']['iid'], bound['iid']))
    if bound.get('project_id') is not None and payload['mr']['project_id'] not in (
            None, int(bound['project_id'])):
        errors.append('identity-mismatch:project_id %s != %s'
                      % (payload['mr']['project_id'], bound['project_id']))
    if bound.get('target') and payload['mr']['target'] and \
            payload['mr']['target'] != bound['target']:
        errors.append('identity-mismatch:target %s != %s'
                      % (payload['mr']['target'], bound['target']))
    return errors


_ANCHOR_ID_RE = re.compile(r'[0-9a-f]{4,}|\d{4,}')
_ANCHOR_ART_RE = re.compile(r'[\w./-]+\.(?:json|ya?ml|md|log|xml|txt|py)\b')


def _sha_variants(value):
    text = str(value or '').lower()
    return {x for x in (text, text[:12], text[:8]) if len(x) >= 8}


def _ci_gap(payload):
    """What the platform itself could not read, taken off structured fields only.

    ``job_evidence`` is False when CI is not green *and* an applicable check never
    returned an exit code, i.e. nobody actually executed the gate under dispute.
    ``foreign_project`` says the pipeline belongs to a project other than the bound
    MR's, so its job trace is outside the read grant. Prose creates neither half.
    """
    ci, mr = payload['ci'], payload['mr']
    unread = ci['state'] not in ('success', 'not-applicable-verified') and any(
        c['applicable'] and c['exit_code'] is None for c in payload['checks'])
    return {'job_evidence': not unread,
            'foreign_project': bool(ci['project_id'] and mr['project_id']
                                    and ci['project_id'] != mr['project_id'])}


def _gap_anchors(payload):
    """Object ids only the platform can resolve: the bound CI artefacts plus the
    ids named by applicable checks that never returned an exit code."""
    ci = payload['ci']
    out = _sha_variants(ci['sha'])
    out |= {str(v) for v in (ci['pipeline_id'], ci['project_id']) if v is not None}
    for c in payload['checks']:
        if c['applicable'] and c['exit_code'] is None:
            out |= {x for x in re.findall(r'\d{4,}', c['name'])}
            out |= _sha_variants(c['sha'])
    return out


def _item_anchors(text):
    """Anchors an item names: object ids and artefact filenames. Deliberately not
    a keyword list -- an anchor has to be something the Router can go and read."""
    low = str(text).lower()
    return ({x for x in _ANCHOR_ID_RE.findall(low)}
            | {x.lower() for x in _ANCHOR_ART_RE.findall(str(text))})


def _split(payload):
    """Author items the platform cannot own, plus the platform's own blockers.

    An item demanding the gate evidence the platform itself never read is a
    platform fact however the role words it, so it is re-filed verbatim under
    technical blockers instead of being broadcast as the author's action; nothing
    is dropped, because a re-filed sentence still has to reach a reader."""
    technical = list(payload['technical_blockers'])
    keyed = {re.sub(r'\W+', '', x).lower() for x in technical}
    anchors = set() if _ci_gap(payload)['job_evidence'] else _gap_anchors(payload)
    author, conflicts = [], 0
    for item in payload['author_items']:
        if re.sub(r'\W+', '', item).lower() in keyed:
            conflicts += 1
            continue
        if anchors and _item_anchors(item) & anchors:
            technical.append(item)
            conflicts += 1
            continue
        author.append(item)
    return author, technical, conflicts


def _no_duplicate_keys(pairs):
    """json.loads hook: a repeated key is a malformed block, not a last-one-wins edit."""
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError('duplicate-key:' + str(key)[:40])
        seen[key] = value
    return seen


def _json_claim(body):
    """Strictly parse a candidate body; returns the object or raises ValueError."""
    try:
        value = json.loads(body, object_pairs_hook=_no_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ValueError('malformed-json:' + exc.msg)
    if not isinstance(value, dict):
        raise ValueError('not-object:')
    return value


def adopt(text):
    """Rewrite at most one explicit-protocol ```json block to the dedicated fence.

    The dedicated fence stays canonical and preferred. A plain ```json block is read
    only when its object literally carries "protocol":"router-handoff", it is the only
    such candidate, and it is the last content of the report. Every ambiguous case --
    two candidates, a candidate beside a dedicated block, a marker-bearing block that
    does not parse, a duplicate JSON key, trailing prose -- is refused here instead of
    picking a winner. The body is otherwise untouched, so the block is validated once,
    by ``consume``, exactly like the legacy form.

    Returns ``(text, error)``: on error the original text is returned unchanged and the
    caller must refuse; ``error`` is None when there was nothing to adopt (legacy path).
    """
    text = str(text or '')
    marker = _COLLECT_REFUSAL_RE.search(text)
    if marker:
        # Only ``collect`` writes this line, and only after it judged the untruncated
        # result itself: the refusal travels through the bounded display verbatim so a
        # window cut can never turn a conflicting or oversized report into a clean one.
        return text, marker.group(1).strip()
    candidates, malformed = [], []
    for match in _JSON_FENCE_RE.finditer(text):
        body = match.group(1)
        if not _PROTOCOL_RE.search(body):
            continue
        try:
            value = _json_claim(body)
        except ValueError as exc:
            malformed.append(str(exc))
            continue
        if value.get(PROTOCOL_KEY) != FENCE:
            continue
        candidates.append(match)
    if malformed:
        return text, malformed[0]
    if candidates and _OPENER_RE.search(text):
        return text, 'conflicting-blocks:protocol json beside a %s fence' % FENCE
    if len(candidates) > 1:
        return text, 'duplicate-protocol-block:%d' % len(candidates)
    if not candidates:
        return text, None
    match = candidates[0]
    if text[match.end():].strip():
        return text, 'non-terminal-protocol-block:content follows the block'
    if len(match.group(1)) > MAX_BLOCK:
        return text, 'oversized-block:%d' % len(match.group(1))
    return (text[:match.start()] + '```' + FENCE
            + text[match.start() + len('```json'):]), None


def consume(text, *, task_id=None, attempt=None, mr=None, required=False,
            local_gate_allowed=False, require_tests=True, policy=None, tree=None):
    """Read and validate one role handoff block. Never infers success: a schema or
    identity defect voids the whole handoff, and an unevidenced PASS claim is
    demoted to no verdict. Either way no caller can read a PASS out of it.

    ``required=True`` is what a newly dispatched, fully MR-bound run gets: omitting
    the block altogether is a technical blocker, never a licence to fall back to
    prose for a PASS. Callers that only re-read history leave it off.

    ``tree`` is the staged checkout the reviewer read. Every kind=absence check is
    executed here, by this gate, in that tree: only grep's own no-match (raw 1)
    normalises to success, and no tree means no clean search at all.

    ``local_gate_allowed`` is the Router's own scope decision (standing user ruling),
    never something the role can set: only then can a complete same-SHA local
    equivalent gate stand in for a red or unreadable platform CI gate. ``policy`` is
    the project policy the Router bound to this run; it is normalised here and an
    invalid one voids the handoff instead of silently relaxing to the default."""
    view = {'present': False, 'valid': True, 'verdict': None, 'errors': [],
            'pass_errors': [], 'author_items': [], 'technical_items': [],
            'manual_items': [], 'checks': [], 'ci': None, 'mr': None,
            'ci_gap': None, 'payload': None, 'pass_allowed': False,
            'local_gate': None, 'local_gate_ok': False, 'suggestions': [],
            'policy': None}
    try:
        policy = normalise_policy(policy)
    except ValueError as exc:
        view.update(present=True, valid=False, errors=['policy-invalid:' + str(exc)])
        return view
    # The policy can only make tests less required than the caller's role rule, never
    # more: a tester still runs its gate, and no role can waive a test the project
    # mandates (required_checks enforces that separately).
    policy = dict(policy, require_tests=bool(policy['require_tests'] and require_tests))
    lg_allowed = bool(local_gate_allowed and policy['allow_local_gate'])
    text, compat_error = adopt(text)
    if compat_error:
        view.update(present=True, valid=False, errors=[compat_error])
        return view
    if not _OPENER_RE.search(str(text or '')):
        if required:
            view.update(valid=False, errors=[MISSING + ':no version %d block in a run the '
                                             'Router pinned to this MR head' % VERSION])
        return view
    view['present'] = True
    try:
        matches = list(_FENCE_RE.finditer(text))
        if not matches:
            raise ValueError('malformed-block:fence is never closed')
        if len(matches) != 1 or text.count('```' + FENCE) != 1:
            raise ValueError('duplicate-fence:' + str(text.count('```' + FENCE)))
        block = matches[0].group(1)
        if len(block) > MAX_BLOCK:
            raise ValueError('oversized-block:' + str(len(block)))
        payload = _normalise(json.loads(block))
        _run_absence(payload, tree)
    except json.JSONDecodeError as exc:
        view.update(valid=False, errors=['malformed-json:' + str(exc.msg)])
        return view
    except ValueError as exc:
        view.update(valid=False, errors=[str(exc) or 'malformed-block'])
        return view
    fatal = _identity_errors(payload, task_id, attempt, mr)
    author, technical, conflicts = _split(payload)
    gap = _ci_gap(payload)
    defects = local_gate_defects(payload) if lg_allowed else ['local-gate-out-of-scope']
    lg_ok = bool(lg_allowed and not defects)
    pass_errors = _evidence_errors(payload, author, lg_ok, policy)
    if not policy['require_tests']:
        review = payload.get('review')
        valid_review = (isinstance(review, dict) and isinstance(review.get('summary'), str)
                        and bool(review['summary'].strip()) and isinstance(review.get('files'), list)
                        and bool(review['files']) and len(review['files']) <= 500
                        and all(isinstance(p, str) and p and not p.startswith('/')
                                and '..' not in p.split('/') for p in review['files']))
        # A reading record is either the reviewer's own review object or a kind=review
        # check it actually executed on this head (command, exit code, artefact). Both
        # are refused when absent, so a project without an executable gate is never
        # passed on nothing.
        read_check = any(c['applicable'] and c.get('kind', 'review') == 'review'
                         and c['exit_code'] == 0
                         and c['sha'] in (None, payload['mr']['head_sha'])
                         and bool(c['command'] or c['evidence'])
                         for c in payload['checks'])
        if valid_review or read_check:
            pass_errors = [e for e in pass_errors if not e.startswith('no-check-evidence:')]
        elif payload['verdict'] == 'PASS':
            pass_errors.append('missing-code-review-evidence')
    if lg_allowed and payload.get('local_gate') and defects and payload['verdict'] == 'PASS':
        pass_errors += ['local-gate-incomplete:' + d for d in defects[:4]]
    if conflicts:
        pass_errors.append('attribution-conflict:%d technical item(s) repeated as author action'
                           % conflicts)
    verdict = None if fatal else payload['verdict']
    if verdict == 'PASS' and pass_errors:
        verdict = None
    view.update(valid=not fatal, errors=fatal, pass_errors=pass_errors, verdict=verdict,
                payload=payload, author_items=author, technical_items=technical,
                manual_items=payload['manual_items'], checks=payload['checks'],
                ci=payload['ci'], mr=payload['mr'], ci_gap=gap,
                local_gate=payload['local_gate'], local_gate_ok=lg_ok,
                suggestions=payload['suggestions'], policy=policy,
                pass_allowed=(verdict == 'PASS'))
    return view


def _redact_tree(value, redact):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_tree(x, redact) for x in value]
    if isinstance(value, dict):
        return {k: _redact_tree(v, redact) for k, v in value.items()}
    return value


def strip_block(text):
    """Prose body without the handoff fence, so the terminal marker line stays the
    last readable line even though the machine block is emitted last.

    The tolerated protocol-json form is stripped by the same call, so a report that
    used it reads exactly like one that used the dedicated fence."""
    adopted, _error = adopt(text)
    return _FENCE_RE.sub('', adopted)


DISPLAY_TAIL = 8000
COLLECT_SLACK = 2048
COLLECT_REFUSAL = '@@collector-refusal:'
_COLLECT_REFUSAL_RE = re.compile(r'^' + re.escape(COLLECT_REFUSAL) + r'[ \t]*(.+)$', re.M)


def _candidate_starts(text):
    """Every position where a handoff could begin, in text order.

    Both accepted transport forms count the same way: a dedicated fence opener and
    a ```json block carrying the explicit protocol marker. Reading them as one set
    is what keeps an earlier conflicting or malformed candidate visible to
    ``adopt``; preferring one form and silently ignoring the other is how a bad
    block got dropped and the remaining one still read as a valid handoff.
    """
    starts = [m.start() for m in re.finditer('^```' + FENCE, text, re.M)]
    starts += [m.start() for m in _JSON_FENCE_RE.finditer(text)
               if _PROTOCOL_RE.search(m.group(1))]
    return sorted(starts)


def _fence_refusal(text):
    """The dedicated-fence facts ``consume`` refuses on, read from the whole text.

    How many ``router-handoff`` openers a result carries, and whether the single one
    is closed and within MAX_BLOCK, are properties of the entire result; the window
    that happens to show one of them cannot answer that. Mirrors the order used by
    ``consume`` so the collector refuses for the same reason.
    """
    if not _OPENER_RE.search(text):
        return None
    matches = list(_FENCE_RE.finditer(text))
    if not matches:
        return 'malformed-block:fence is never closed'
    if len(matches) != 1 or text.count('```' + FENCE) != 1:
        return 'duplicate-fence:' + str(text.count('```' + FENCE))
    if len(matches[0].group(1)) > MAX_BLOCK:
        return 'oversized-block:' + str(len(matches[0].group(1)))
    return None


def collect(raw, display_tail=DISPLAY_TAIL):
    """The text the Router validates: the fenced region read from the role's raw
    result, before display truncation can cut its opening fence.

    Only the collector ever holds the whole report, and ``[-display_tail:]`` of a
    long one starts inside the block, which read as a missing handoff. Every
    candidate opener of either transport form is counted and the window starts at
    the earliest one, so a conflicting or malformed earlier block reaches ``adopt``
    instead of being cut away; the collector never decides which block wins. Two
    full block sizes are admitted per candidate because a closed block longer than
    MAX_BLOCK must also reach the validator intact, to be voided as oversized
    rather than misread as an unclosed fence.

    The window is bounded by candidate *count*, so the gap between two candidates is
    not bounded by anything: a long run of prose between an early and a late opener
    used to push the late one out of the slice, and a dropped conflicting, duplicated
    or non-terminal candidate reads as a clean handoff. The whole result is therefore
    judged first, on the untruncated text, and any refusal is carried through the
    bounded display as a ``COLLECT_REFUSAL`` line that ``adopt`` refuses verbatim.
    Lengthening the window cannot fix this; the judgment has to happen before the cut.
    """
    text = str(raw or '')
    starts = _candidate_starts(text)
    if not starts:
        return text[-display_tail:]
    bound = len(starts) * (2 * MAX_BLOCK + COLLECT_SLACK)
    if len(text) <= bound:
        return text
    _adopted, refusal = adopt(text)
    if not refusal:
        refusal = _fence_refusal(_adopted)
    if refusal:
        return (text[:display_tail] + '\n' + COLLECT_REFUSAL + ' ' + refusal
                + ' [collector judged all %d bytes; display bounded]' % len(text)
                + '\n')
    return text[starts[0]:starts[0] + bound]


def admission(view):
    """The Router's trusted, machine-readable copy of the local equivalent gate.

    This is what merge admission consumes: the same-SHA checks that actually ran with
    their raw exit codes and artefact paths, plus the reproduced CI scope. Nothing
    here comes from prose, and it only exists when the gate was verified complete
    inside the standing substitution scope -- otherwise admission sees ``None`` and
    the platform verdict stands unchanged."""
    if not view.get('local_gate_ok') or view.get('verdict') != 'PASS':
        return None
    payload = view.get('payload') or {}
    lg = payload['local_gate']
    return {
        'verified': True,
        'task_id': payload['task_id'], 'attempt': payload['attempt'],
        'iid': payload['mr']['iid'], 'head_sha': payload['mr']['head_sha'],
        'project_id': payload['mr']['project_id'], 'target': payload['mr']['target'],
        'scope': lg['scope'], 'covered': lg['covered'],
        'environment': lg['environment'], 'dependencies': lg['dependencies'],
        'backend_contract': lg['backend_contract'], 'e2e': lg['e2e'],
        'platform_ci_state': payload['ci']['state'],
        'substituted_ci_state': lg['ci_state'], 'ci_basis': lg['ci_basis'],
        'checks': [{'name': c['name'], 'command': c['command'], 'exit_code': c['exit_code'],
                    'evidence': c['evidence'], 'sha': c['sha'] or payload['mr']['head_sha']}
                   for c in payload['checks'] if c['applicable']]}


def canonical(payload):
    """Router-written block: only whitelisted fields, redacted, then serialised."""
    from .diagnostic_reports import redact
    keep = {k: _redact_tree(payload.get(k), redact) for k in
            ('version', 'role', 'kind', 'task_id', 'attempt', 'mr', 'verdict',
             'author_items', 'technical_blockers', 'manual_items', 'suggestions',
             'checks', 'ci', 'local_gate', 'review')}
    if 'kind' not in payload:keep['kind'] = 'mr_review'
    return '```' + FENCE + '\n' + json.dumps(keep, ensure_ascii=False,
                                             sort_keys=True) + '\n```'
