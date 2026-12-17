"""Admission for the same-UID controlled route.

The approved route runs the Runner under the *same* host account as the Router and
relies on the already-verified `systemd-run --user` sandbox for the payload. The
host account is trusted: the control plane is NOT isolated, that risk stays
documented and accepted (``RISK_ACK``), and nothing here claims otherwise.

A plain same-UID start is still refused. Admission requires every precondition
below to be declared in the Runner configuration, the sandbox evidence to be
present and digest-bound, the state tree to live outside the live stack, and a
field probe taken *on this machine against this stack and this configuration*.
``rerun_required_at_enable`` in the sandbox evidence is honoured: when set, the
probe must itself be bound to that evidence digest, i.e. actually re-run at
enable, not carried over from another round.

The identity field is typed on purpose. A ``router_uid`` rendered as a string
compares unequal to ``os.getuid()`` and would silently skip every check below,
so a non-integer value is refused outright instead of being coerced.
"""
import hashlib
import json
import os
import socket
import time
from pathlib import Path

RISK_ACK = 'same-uid-control-plane-not-isolated-20261208'
SANDBOX_PROVIDER = 'systemd-run-user'
REQUIRED_SANDBOX_CHECKS = ('process_isolation', 'file_whitelist', 'cancel_reclaim')
REQUIRED_FIELD_CHECKS = ('host_identity', 'stack_digest', 'config_digest', 'sandbox_digest')
FIELD_MAX_AGE_DEFAULT = 86400
FIELD_SKEW_SECONDS = 120

# The exact isolation stack a dispatch is bound to. Single source: the backend
# imports this tuple, and the field probe digests the same files.
STACK_FILES = ('sbp9_final.py', 'sbp9_env.sh', 'egress-policy.json', 'sbp9_unit.py',
               'sbp9_root.py', 'sbp9_netns.py', 'sbp9_egress.py',
               'sbp9_egress_relay.py', 'sbp7_hostbudget.py', 'sbp7_hostcap.py',
               # The handoff validator and the contract module it imports are part of
               # the stack a dispatch is bound to: without them step 7 cannot run and
               # the run silently loses its only trusted verdict input.
               'handoff.py', 'sbp9_handoff.py')


def _digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _inside(child, parent):
    try:
        child = Path(child).resolve()
        parent = Path(parent).resolve()
    except (OSError, ValueError):
        return False
    return child == parent or parent in child.parents


def stack_image(iso_root):
    """Digest of the exact isolation stack a dispatch is bound to."""
    iso_root = Path(iso_root)
    parts = []
    for name in STACK_FILES:
        parts.append('%s=%s' % (name, _digest(iso_root / 'bin' / name)))
    return 'sbp9-stack@sha256:' + hashlib.sha256('\n'.join(parts).encode()).hexdigest()


def config_digest(config):
    """Digest of the Runner configuration a field probe was taken against."""
    text = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def sandbox_evidence(path):
    """Read the sandbox evidence file and require the verified checks to be true.

    Only the content is trusted after the digest in the Runner configuration has
    been matched, so an edited file cannot widen the route silently.
    """
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('sandbox evidence is missing or unreadable') from exc
    if not isinstance(value, dict) or value.get('version') != 1:
        raise ValueError('sandbox evidence has no supported version')
    if value.get('provider') != SANDBOX_PROVIDER:
        raise ValueError('sandbox evidence names another provider')
    checks = value.get('checks') or {}
    failed = [name for name in REQUIRED_SANDBOX_CHECKS if checks.get(name) is not True]
    if failed:
        raise ValueError('sandbox evidence lacks verified checks: ' + ', '.join(failed))
    if value.get('reverse_trust') != 'same-uid-can-control-namespace':
        raise ValueError('sandbox evidence must state the reverse trust boundary')
    return value


def field_evidence(path, config, now=None):
    """Field probe taken on this host, at this stack and this configuration.

    Everything unchecked is a refusal: a carried-over probe from another host, a
    stale probe, one taken against a different stack or config, or one whose own
    checks failed must never admit a load. ``checks/field_probe.py`` is the only
    writer; it refuses to write a probe with a check it could not verify.
    """
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('field probe is missing or unreadable') from exc
    if not isinstance(value, dict) or value.get('version') != 1:
        raise ValueError('field probe has no supported version')
    if type(value.get('uid')) is not int or value['uid'] != os.getuid():
        raise ValueError('field probe was taken under another UID')
    if str(value.get('hostname') or '') != socket.gethostname():
        raise ValueError('field probe was taken on another host')
    generated = value.get('generated_at')
    if type(generated) is not int:
        raise ValueError('field probe has no integer generated_at')
    now = int(time.time()) if now is None else int(now)
    if generated > now + FIELD_SKEW_SECONDS:
        raise ValueError('field probe is dated in the future')
    declared = config.get('field_probe') or {}
    try:
        max_age = int(declared.get('max_age_seconds') or FIELD_MAX_AGE_DEFAULT)
    except (TypeError, ValueError):
        raise ValueError('field_probe.max_age_seconds must be an integer')
    if now - generated > max_age:
        raise ValueError('field probe is %ds old, older than %ds' % (now - generated, max_age))
    checks = value.get('checks') or {}
    failed = [name for name in REQUIRED_FIELD_CHECKS if checks.get(name) is not True]
    if failed:
        raise ValueError('field probe lacks verified checks: ' + ', '.join(failed))
    iso_root = (config.get('local_isolated') or {}).get('iso_root')
    if not iso_root:
        raise ValueError('local_isolated.iso_root is required for the field probe')
    try:
        image = stack_image(iso_root)
    except OSError as exc:
        raise ValueError('field probe stack is unreadable: ' + type(exc).__name__) from exc
    if str(value.get('stack_sha256') or '') != image:
        raise ValueError('field probe was taken against another stack image')
    if str(value.get('config_sha256') or '') != config_digest(config):
        raise ValueError('field probe was taken against another configuration')
    return value


def protection_state(value):
    """Read the probe's protection provenance; a digest match is not protection.

    The probe's four ``checks`` only bind host, stack, config and evidence files.
    Whether the sandbox actually contained the payload, reclaimed its cgroup and
    killed the fixture is a separate claim, item by item, each with a source. An
    item may be ``pending`` (honest annotation, surfaced by preflight as pending);
    it may never be silently missing, and a ``verified`` claim without a source
    or outside the allowed states is a refusal.
    """
    protection = value.get('protection')
    if not isinstance(protection, dict) or protection.get('version') != 1:
        return None, ['field probe carries no protection provenance; a digest match is not a protection proof']
    items = protection.get('items')
    if not isinstance(items, dict):
        return None, ['field probe protection block has no items']
    problems = []
    for name in REQUIRED_SANDBOX_CHECKS:
        item = items.get(name)
        if not isinstance(item, dict):
            problems.append('protection item %s is not recorded' % name)
        elif item.get('state') not in ('verified', 'pending'):
            problems.append('protection item %s is %r' % (name, item.get('state')))
        elif item.get('state') == 'verified':
            # A verified item is bound to the evidence it came from: the source has
            # to still exist and still hash to what the probe recorded. A bare
            # 'true' with nothing behind it is exactly the fingerprint-as-proof
            # reading this block removes.
            source = str(item.get('source') or '')
            if not source or not Path(source).is_file():
                problems.append('protection item %s claims verification without a readable source' % name)
            elif item.get('sha256'):
                try:
                    if _digest(source) != str(item['sha256']):
                        problems.append('protection item %s source digest differs from the probe' % name)
                except OSError:
                    problems.append('protection item %s source is unreadable' % name)
    if problems:
        return None, problems
    verified = [n for n in REQUIRED_SANDBOX_CHECKS if items[n].get('state') == 'verified']
    pending = [n for n in REQUIRED_SANDBOX_CHECKS if items[n].get('state') == 'pending']
    return {'verified': verified, 'pending': pending}, []


def admission(config, sandbox_evidence_path):
    """Return None when the same-UID controlled route may serve, else the reason."""
    uid = config.get('router_uid')
    if type(uid) is not int:
        # Refused before any comparison: a string would make the UID test false
        # and skip the gate, which is exactly the fail-open this guard removes.
        return 'router_uid must be an integer, got %r' % (uid,)
    if os.getuid() != uid:
        return 'not the same UID as the Router'
    if config.get('backend') != 'local-isolated':
        return 'same-UID controlled route requires the local-isolated backend'
    if config.get('test_only_same_identity') is not None:
        return 'same-UID controlled route refuses test_only_same_identity'
    if config.get('same_uid_controlled') is not True:
        return 'same_uid_controlled must be true'
    if str(config.get('same_uid_risk_ack') or '') != RISK_ACK:
        return 'same-UID risk acknowledgement missing'
    declared = config.get('sandbox_evidence') or {}
    try:
        digest = _digest(sandbox_evidence_path)
    except OSError:
        return 'sandbox evidence file is missing'
    if str(declared.get('sha256') or '') != digest:
        return 'sandbox evidence digest differs from the declaration'
    try:
        evidence = sandbox_evidence(sandbox_evidence_path)
    except ValueError as exc:
        return str(exc)
    state_root = config.get('state_root')
    if not state_root:
        return 'state_root must be declared'
    for key in ('evidence_root', 'workspace_root'):
        if not _inside(config.get(key) or '', state_root):
            return key + ' must live under the candidate state_root'
    if config.get('live_runtime_root') and _inside(state_root, config['live_runtime_root']):
        return 'candidate state_root must not live inside the live stack'
    hosts = config.get('allowed_hosts') or []
    if not hosts or not all(isinstance(h, str) and h.strip() for h in hosts):
        return 'allowed_hosts must name the restricted egress targets'
    if (config.get('egress') or {}).get('mode') != 'relay':
        return 'the restricted egress relay must be configured'
    probe = config.get('field_probe') or {}
    if not probe.get('path'):
        return 'field_probe.path must be declared'
    try:
        field = field_evidence(probe['path'], config)
    except ValueError as exc:
        return str(exc)
    if str(field.get('sandbox_evidence_sha256') or '') != digest:
        if evidence.get('rerun_required_at_enable') is True:
            return ('sandbox evidence demands the field probe be re-run at enable '
                    'against its current digest')
        return 'field probe is not bound to this sandbox evidence'
    # Binding is not protection. This round's own gap: a fresh probe with matching
    # fingerprints was read as 'protection verified'. The probe now carries per-item
    # provenance from real runs, and an item may stay pending - but it may not be
    # absent, and 'verified' without a source is refused.
    _, problems = protection_state(field)
    if problems:
        return '; '.join(problems)
    return None
