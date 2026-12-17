"""Re-validation of persisted canonical review handoff blocks for the HR chain.

The stored Router handoff (review_handoff event or the terminal fence in a task
summary) is re-validated with the same schema, identity, attribution and evidence
rules as ``handoff.consume``. Absence checks reuse the Router's recorded run
result instead of running grep again, because the staged tree is reclaimed before
the report publishes. This lives beside, not inside, ``handoff.py`` so the staged
contract module stays byte-identical.
"""
import copy
import json

from . import handoff as H

ABSENCE_RUNTIME_KEYS = ('raw_exit_code', 'verdict', 'matched_lines', 'sample',
                        'tree', 'tree_head', 'elapsed_ms')
ABSENCE_VERDICTS = ('not-executed', 'clean', 'matched', 'error', 'timeout', 'wrong-tree')
_UNSET = object()


def _normalise_stored_absence(spec):
    """Validate a Router-written canonical absence record without re-running grep."""
    if not isinstance(spec, dict):
        raise ValueError('bad-field:checks.absence')
    unknown = sorted(set(spec) - set(H.ABSENCE_KEYS) - set(ABSENCE_RUNTIME_KEYS))
    if unknown:
        raise ValueError('bad-field:checks.absence.' + unknown[0])
    declared = {k: spec[k] for k in H.ABSENCE_KEYS if k in spec}
    base = H._normalise_absence({'absence': declared})
    raw = spec.get('raw_exit_code')
    if raw is not None and type(raw) is not int:
        raise ValueError('bad-field:checks.absence.raw_exit_code')
    verdict = spec.get('verdict', 'not-executed')
    if verdict not in ABSENCE_VERDICTS:
        raise ValueError('bad-field:checks.absence.verdict')
    matched = spec.get('matched_lines', 0)
    if type(matched) is not int or matched < 0:
        raise ValueError('bad-field:checks.absence.matched_lines')
    sample = spec.get('sample', [])
    if not isinstance(sample, list) or len(sample) > 5 or not all(
            isinstance(x, str) for x in sample):
        raise ValueError('bad-field:checks.absence.sample')
    tree = spec.get('tree', '')
    if not isinstance(tree, str) or len(tree) > 400:
        raise ValueError('bad-field:checks.absence.tree')
    tree_head = spec.get('tree_head')
    if tree_head is not None and (not isinstance(tree_head, str)
                                  or not H._SHA_RE.match(tree_head.lower())):
        raise ValueError('bad-field:checks.absence.tree_head')
    elapsed = spec.get('elapsed_ms', 0)
    if type(elapsed) is not int or elapsed < 0:
        raise ValueError('bad-field:checks.absence.elapsed_ms')
    return dict(base, raw_exit_code=raw, verdict=verdict, matched_lines=matched,
                sample=list(sample), tree=tree,
                tree_head=tree_head.lower() if isinstance(tree_head, str) else None,
                elapsed_ms=elapsed)


def _stored_absence_status(check, absence):
    status = check.get('status') or absence.get('verdict') or 'not-executed'
    if status not in ABSENCE_VERDICTS:
        raise ValueError('bad-field:checks.status')
    if status == 'clean':
        if absence.get('raw_exit_code') != 1 or int(absence.get('matched_lines') or 0) != 0:
            return 'error'
    return status


def _normalise(data, stored=True):
    """Whitelisted payload; stored canonical absence rows keep their recorded run."""
    if not stored:
        return H._normalise(data)
    if not isinstance(data, dict):
        raise ValueError('not-object:')
    for key in H._REQUIRED:
        if key not in data:
            raise ValueError('missing-field:' + key)
    staged = {}
    checks = data.get('checks')
    if isinstance(checks, list):
        for index, check in enumerate(checks):
            if isinstance(check, dict) and (check.get('kind') or 'review') == 'absence':
                merged = _normalise_stored_absence(check.get('absence'))
                status = _stored_absence_status(check, merged)
                declared_exit = check.get('declared_exit_code')
                if declared_exit is not None and type(declared_exit) is not int:
                    raise ValueError('bad-field:checks.declared_exit_code')
                staged[index] = (merged, status, declared_exit)
    clean = copy.deepcopy(data)
    for index, check in enumerate(clean.get('checks') or []):
        if index in staged and isinstance(check, dict):
            spec = check.get('absence') if isinstance(check.get('absence'), dict) else {}
            check['absence'] = {k: spec[k] for k in H.ABSENCE_KEYS if k in spec}
    payload = H._normalise(clean)
    for index, (merged, status, declared_exit) in staged.items():
        row = payload['checks'][index]
        row['absence'] = merged
        row['status'] = status
        row['declared_exit_code'] = declared_exit
    return payload


def has_handoff_candidate(text):
    """True when *text* carries any handoff opener (dedicated fence or protocol json)."""
    return bool(H._candidate_starts(str(text or '')))


def _revalidate_payload(data, *, task_id=None, attempt=None, mr=None, role='reviewer',
                        event_verdict=_UNSET, require_tests=True, policy=None,
                        local_gate_allowed=False, stored=True):
    """Re-apply every handoff rule to a stored or embedded canonical block."""
    view = {'present': True, 'valid': True, 'verdict': None, 'errors': [],
            'pass_errors': [], 'author_items': [], 'technical_items': [],
            'manual_items': [], 'checks': [], 'ci': None, 'mr': None,
            'ci_gap': None, 'payload': None, 'pass_allowed': False,
            'local_gate': None, 'local_gate_ok': False, 'suggestions': [],
            'policy': None}
    try:
        policy = H.normalise_policy(policy)
    except ValueError as exc:
        view.update(valid=False, errors=['policy-invalid:' + str(exc)])
        return view
    policy = dict(policy, require_tests=bool(policy['require_tests'] and require_tests))
    lg_allowed = bool(local_gate_allowed and policy['allow_local_gate'])
    try:
        payload = _normalise(data, stored=stored)
    except ValueError as exc:
        view.update(valid=False, errors=[str(exc) or 'malformed-block'])
        return view
    for row in payload['checks']:
        if row['kind'] != 'absence':
            continue
        if stored:
            status = row.get('status') or (row.get('absence') or {}).get('verdict') or 'not-executed'
            absence = row.get('absence') or {}
            if status == 'clean' and absence.get('tree_head') \
                    and absence['tree_head'] != payload['mr']['head_sha']:
                status = 'wrong-tree'
            row['status'] = status
            row['exit_code'] = 0 if status == 'clean' else None
        else:
            # A prose summary block never carries the Router's own search run; without
            # a tree the absence evidence stays unexecuted and can never back a PASS.
            row['status'] = 'not-executed'
            row['exit_code'] = None
    fatal = H._identity_errors(payload, task_id, attempt, mr)
    bound = mr or {}
    if bound.get('project_id') is not None and payload['mr']['project_id'] is None:
        fatal.append('identity-mismatch:project_id missing')
    if bound.get('target') and not payload['mr']['target']:
        fatal.append('identity-mismatch:target missing')
    if role and payload.get('role') != role:
        fatal.append('identity-mismatch:role %s != %s'
                     % (str(payload.get('role'))[:20], role))
    if payload.get('kind') != 'mr_review':
        fatal.append('identity-mismatch:kind %s' % str(payload.get('kind'))[:20])
    if event_verdict is not _UNSET and event_verdict != payload['verdict']:
        fatal.append('verdict-mismatch:event %s != payload %s'
                     % (event_verdict, payload['verdict']))
    author, technical, conflicts = H._split(payload)
    gap = H._ci_gap(payload)
    defects = H.local_gate_defects(payload) if lg_allowed else ['local-gate-out-of-scope']
    lg_ok = bool(lg_allowed and not defects)
    pass_errors = H._evidence_errors(payload, author, lg_ok, policy)
    if not policy['require_tests']:
        review = payload.get('review')
        valid_review = (isinstance(review, dict) and isinstance(review.get('summary'), str)
                        and bool(review['summary'].strip())
                        and isinstance(review.get('files'), list)
                        and bool(review['files']) and len(review['files']) <= 500
                        and all(isinstance(p, str) and p and not p.startswith('/')
                                and '..' not in p.split('/') for p in review['files']))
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


def consume_stored(text, *, task_id=None, attempt=None, mr=None, role='reviewer',
                   event_verdict=_UNSET, require_tests=True, policy=None,
                   local_gate_allowed=False, stored=True):
    """Validate the Router's persisted canonical handoff block (or a summary fence)."""
    view = {'present': False, 'valid': True, 'verdict': None, 'errors': [],
            'pass_errors': [], 'author_items': [], 'technical_items': [],
            'manual_items': [], 'checks': [], 'ci': None, 'mr': None,
            'ci_gap': None, 'payload': None, 'pass_allowed': False,
            'local_gate': None, 'local_gate_ok': False, 'suggestions': [],
            'policy': None}
    try:
        H.normalise_policy(policy)
    except ValueError as exc:
        view.update(present=True, valid=False, errors=['policy-invalid:' + str(exc)])
        return view
    adopted, compat_error = H.adopt(str(text or ''))
    if compat_error:
        view.update(present=True, valid=False, errors=[compat_error])
        return view
    if not H._OPENER_RE.search(adopted):
        view.update(valid=False, errors=[H.MISSING + ':no canonical handoff block'])
        return view
    view['present'] = True
    try:
        matches = list(H._FENCE_RE.finditer(adopted))
        if not matches:
            raise ValueError('malformed-block:fence is never closed')
        if len(matches) != 1 or adopted.count('```' + H.FENCE) != 1:
            raise ValueError('duplicate-fence:' + str(adopted.count('```' + H.FENCE)))
        if adopted[matches[0].end():].strip():
            raise ValueError('non-terminal-protocol-block:content follows the block')
        block = matches[0].group(1)
        if len(block) > H.MAX_BLOCK:
            raise ValueError('oversized-block:' + str(len(block)))
        data = json.loads(block, object_pairs_hook=H._no_duplicate_keys)
    except json.JSONDecodeError as exc:
        view.update(valid=False, errors=['malformed-json:' + str(exc.msg)])
        return view
    except ValueError as exc:
        view.update(valid=False, errors=[str(exc) or 'malformed-block'])
        return view
    inner = _revalidate_payload(data, task_id=task_id, attempt=attempt, mr=mr, role=role,
                                event_verdict=event_verdict, require_tests=require_tests,
                                policy=policy, local_gate_allowed=local_gate_allowed,
                                stored=stored)
    view.update({k: v for k, v in inner.items() if k != 'present'})
    view['present'] = True
    return view
