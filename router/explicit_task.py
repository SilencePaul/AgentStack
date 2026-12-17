"""One explicit, per-task MR binding for the HR resident read-only candidate.

A submission names exactly one MR: GitLab project 2080, target ``dev``, the pinned
base/head pair, and the policy/skill version it was admitted under. The binding is
proved against a real staged git tree - never against prompt text - and it is kept
in the task snapshot, so the shared project registry is never edited per MR and no
restart is needed. Anything outside ``hr/hr_interview_schedule`` is refused here and
again at preparation time.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .execution import PolicyError

SCOPE = {'project_id': 2080, 'path': 'hr/hr_interview_schedule', 'target': 'dev'}


def _MR_LINK_RE(iid):
    return re.compile(r'https?://[^\s]+/merge_requests/%d' % iid)


def git(repo, *args, check=True):
    proc = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, timeout=120)
    if check and proc.returncode != 0:
        raise PolicyError('git %s failed: %s' % (args[0] if args else '?', proc.stderr.strip()[:200]))
    return proc.stdout


def validate_binding(spec):
    if not isinstance(spec, dict):
        raise PolicyError('Explicit MR binding required')
    try:
        project_id = int(spec.get('project_id'))
        iid = int(spec.get('iid'))
    except (TypeError, ValueError) as exc:
        raise PolicyError('Explicit binding requires numeric project_id and iid') from exc
    if project_id != SCOPE['project_id']:
        raise PolicyError('Explicit binding must name GitLab project %d' % SCOPE['project_id'])
    if iid <= 0:
        raise PolicyError('Explicit binding requires a positive MR iid')
    if str(spec.get('target') or '') != SCOPE['target']:
        raise PolicyError('Explicit binding must target %s' % SCOPE['target'])
    head = str(spec.get('head') or '').lower()
    base = str(spec.get('base') or '').lower()
    for name, value in (('head', head), ('base', base)):
        if len(value) != 40 or any(c not in '0123456789abcdef' for c in value):
            raise PolicyError('Explicit binding requires a full 40-hex %s SHA' % name)
    if head == base:
        raise PolicyError('Explicit binding head and base must differ')
    # The title and link are business facts read back from GitLab, not prose: they
    # travel with the binding so the snapshot, the merge intent and the notice all
    # carry the real value instead of falling back to a placeholder.
    title = str(spec.get('title') or '').strip()
    if title and (len(title) > 200 or any(c in title for c in '\r\n')):
        raise PolicyError('MR title must be one line of at most 200 characters')
    web_url = str(spec.get('web_url') or '').strip()
    if web_url:
        if not _MR_LINK_RE(iid).fullmatch(web_url):
            raise PolicyError('MR link must point at merge request !%d' % iid)
    return {'project_id': project_id, 'iid': iid, 'head': head, 'base': base,
            'target': SCOPE['target'], 'path': SCOPE['path'],
            'mr_title': title, 'web_url': web_url,
            'policy_version': spec.get('policy_version'), 'skill_version': spec.get('skill_version')}


def scope_paths(paths, scope=SCOPE['path']):
    """Every changed path must live in the scoped subtree; empty is not a review."""
    paths = [p for p in paths if p]
    if not paths:
        raise PolicyError('MR carries no changed paths; nothing to review')
    outside = [p for p in paths if not (p == scope or p.startswith(scope + '/'))]
    if outside:
        raise PolicyError('MR changes paths outside %s: %s' % (scope, ', '.join(outside[:5])))
    return paths


def changed_paths(tree, base, head):
    return scope_paths(git(tree, 'diff', '--name-only', base, head).splitlines())


def write_input_diff(tree, binding):
    """Write the exact base..head diff where the isolation stack reads its input.

    ``sbp9_final`` copies ``<iso>/src/input/trial.diff`` into the run and the
    reviewer reads that copy, but nothing in the dispatch produced it: a real load
    died after admission on FileNotFoundError. The diff is generated from the two
    commits this dispatch just proved and lives beside the checkout, not inside it,
    so the staged tree stays clean.
    """
    diff = git(tree, 'diff', '--no-color', '--no-ext-diff', binding['base'], binding['head'])
    target = Path(tree).parent / 'input' / 'trial.diff'
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix('.tmp')
    tmp.write_text(diff + ('' if diff.endswith('\n') else '\n'), encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    return {'path': str(target.resolve()),
            'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            'bytes': target.stat().st_size}


def stage(binding, repo, staging_root, workspace=None):
    """Materialise the pinned head into its own clean tree and prove it.

    The evidence is produced by git itself: the resolved HEAD must equal the pinned
    head, the tree must be clean, the base commit must exist and every changed path
    must sit inside the scoped subtree. No hand-filled ``clean`` flag is accepted.

    ``workspace`` is the one path the isolation stack binds as /src
    (``iso/bin/sbp9_root.py``). The backend refuses an envelope naming any other
    path, so for that backend the bound head is checked out *there* instead of into
    a per-task worktree. Dispatch is serialised (concurrency 1) and the review is
    read-only, so one shared mount is the contract rather than a race; the proof
    file still belongs to this task alone.
    """
    root = Path(staging_root)
    root.mkdir(parents=True, exist_ok=True)
    if workspace:
        tree = Path(workspace)
        tree.parent.mkdir(parents=True, exist_ok=True)
        if (tree / '.git').exists():
            git(tree, 'checkout', '--detach', binding['head'])
        else:
            git(repo, 'worktree', 'add', '--force', '--detach', str(tree), binding['head'])
    else:
        tree = root / ('%d-%s' % (binding['iid'], binding['head'][:12]))
        if not tree.exists():
            git(repo, 'worktree', 'add', '--detach', str(tree), binding['head'])
    head = git(tree, 'rev-parse', 'HEAD').strip().lower()
    if head != binding['head']:
        raise PolicyError('staged tree resolves to another head')
    if git(tree, 'status', '--porcelain', '--untracked-files=all').strip():
        raise PolicyError('staged tree is dirty; it cannot back a review')
    if git(repo, 'cat-file', '-t', binding['base']).strip() != 'commit':
        raise PolicyError('pinned base commit is missing from the repository')
    paths = changed_paths(tree, binding['base'], binding['head'])
    evidence = {'version': 1, 'path': str(tree.resolve()), 'head': head,
                'base': binding['base'], 'clean': True, 'changed_paths': paths,
                'checked_by': 'git rev-parse HEAD / git status --porcelain /'
                              ' git diff --name-only <base> <head>',
                'scope': SCOPE['path']}
    if workspace:
        evidence['input_diff'] = write_input_diff(tree, binding)
    proof = root / ('%d-%s.json' % (binding['iid'], binding['head'][:12]))
    tmp = proof.with_suffix('.tmp')
    tmp.write_text(json.dumps(evidence, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, proof)
    return {'path': str(tree.resolve()), 'evidence': str(proof.resolve()), 'changed_paths': paths}


def project_snapshot(entry, binding, staged, *, socket, project_id='hr'):
    """Embed the binding in the task snapshot; the registry row is left untouched."""
    execution = dict(entry.get('execution') or {})
    execution['socket'] = socket
    spec = {**(entry.get('mr_review') or {}), **binding, 'merge_eligible': False}
    return {'id': project_id, 'path': staged['path'], 'rules': entry.get('rules', ''),
            'context': entry.get('context', ''), 'model': entry.get('model'),
            'timeout': entry.get('timeout', 1800), 'idle_timeout': entry.get('idle_timeout', 300),
            'workspace_mode': 'staged', 'concurrency': 1, 'review_only': True,
            'readonly_execution': True, 'task_kind': 'mr_review',
            'policy': entry['policy'], 'execution': execution, 'mr_review': spec,
            'staged_checkout': {'path': staged['path'], 'evidence': staged['evidence']},
            'source_scope': '.', 'base_sha': binding['head'],
            'source_path': 'staged:' + binding['head'],
            'workflow': entry.get('workflow', 'single'),
            'effective_rules': (entry.get('common_rules') or '') + '\n' + entry.get('rules', ''),
            'verified_toolchain': entry.get('verified_toolchain', {})}


def submit(store, spec, goal, *, repo, staging_root, entry, project_id='hr',
           source_key=None, reply_to=None, authorization=None):
    """Stage the pinned MR and submit one task.

    ``authorization`` is the operator's business grant for exactly this MR: when it
    is absent the task is read-only (no merge, no business notice), exactly as
    before. A valid grant raises this task's ``merge_eligible`` and pins its single
    notification route to the MR author; the registry stays untouched.
    """
    binding = validate_binding(spec)
    if entry.get('workflow') not in (None, 'single', 'staged'):
        raise PolicyError('Explicit submission only serves the single-task staged workflow')
    staged = stage(binding, repo, staging_root, workspace=entry.get('sandbox_workspace'))
    socket = entry.get('runner_socket') or (store.project_registry.data.get('runner_socket')
                                            if getattr(store, 'project_registry', None) else None)
    if not socket:
        raise PolicyError('Runner socket is not declared')
    snapshot = project_snapshot(entry, binding, staged, socket=socket, project_id=project_id)
    if authorization is not None:
        from .business_grant import route, validate as validate_grant, validate_notice
        grant = validate_grant(authorization, binding)
        snapshot['mr_review'] = {**snapshot['mr_review'], 'merge_eligible': True,
                                 'business_authorization': grant}
        snapshot['business_authorization'] = grant
        try:
            notice = validate_notice(entry['notice']) if entry.get('notice') is not None else None
            if notice:
                # The registered channel is the one business result target; it is kept in
                # the snapshot so the route can be re-derived, never edited at runtime.
                snapshot['business_notice'] = notice
            reply_to = route(grant, notice)
        except PolicyError as exc:
            # No task exists at this point, so a task-scoped notice cannot carry the
            # failure: the administrator alert is registered against the pinned MR.
            try:
                from .admin_alert import enqueue_route_failure
                enqueue_route_failure(store, binding, grant, exc)
            except Exception:
                pass
            raise
    task = store.submit_snapshot(project_id, goal, snapshot, source_key=source_key, reply_to=reply_to)
    store.event(task['id'], 'explicit_binding', {'mr_review': snapshot['mr_review'],
                                                 'staged_checkout': snapshot['staged_checkout'],
                                                 'changed_paths': staged['changed_paths']})
    return task


def write_input_diff_at(tree, binding, input_dir):
    """Write the base..head diff where the stack reads it (<iso>/src/input).

    The file belongs to the mount, not to the tree, so dispatch (concurrency 1)
    rewrites it from the tree it is about to mount; the tree stays clean.
    """
    diff = git(tree, 'diff', '--no-color', '--no-ext-diff', binding['base'], binding['head'])
    target = Path(input_dir) / 'trial.diff'
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix('.tmp')
        tmp.write_text(diff + ('' if diff.endswith('\n') else '\n'), encoding='utf-8')
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except OSError as exc:
        # The input directory is a deployment permission: refusing here is a
        # preparation refusal (nothing was handed to the Runner), never a hold.
        raise PolicyError('review input diff is not writable under %s: %s'
                          % (target.parent, exc)) from exc
    return {'path': str(target.resolve()),
            'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            'bytes': target.stat().st_size}


def _tree_problem(tree, head):
    """Why this staged tree cannot back the pinned review, or None when it can."""
    tree = Path(tree)
    if not (tree / '.git').is_dir():
        # A ``git worktree`` keeps a gitfile that points outside the tree; the
        # isolation stack mounts only the tree as /src, so that repo is unreadable
        # inside the sandbox and cannot serve refs/review/*.
        return 'not a self-contained git tree'
    try:
        if git(tree, 'rev-parse', 'HEAD').strip().lower() != head:
            return 'another head is checked out'
        if git(tree, 'status', '--porcelain', '--untracked-files=all').strip():
            return 'the tree is dirty'
    except PolicyError:
        return 'the tree is unreadable'
    return None


def _clone_tree(repo, tree, head, base, target_sha, target):
    """Materialise one head as a self-contained tree behind the pinned mount.

    The stack mounts this tree as /src and the reviewer reads refs/review/head and
    refs/review/target from it, so the tree has to carry its own object store: a
    gitfile-based worktree resolves to a host path the sandbox cannot see. The
    source is a shallow, partial clone, so ``git clone --local`` is refused and a
    real clone would push history through the wire again; instead the source
    ``.git`` is copied (reflink when the filesystem supports it, a plain copy
    otherwise) and the worktree is built fresh in the tree. Hardlinks are
    deliberately not used: the Router serves with ``ProtectHome=read-only``,
    which bind-mounts the shared checkout into a different mount than
    ``state/trees``, and ``link(2)`` across those mounts fails with EXDEV
    (the first live dispatch proved it).
    """
    tree = Path(tree)
    staging = tree.with_name(tree.name + '.next')
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    source = Path(repo) / '.git'
    if not (source / 'objects').is_dir():
        raise PolicyError('source object store is missing: ' + str(source))
    proc = subprocess.run(['cp', '-a', '--reflink=auto', str(source), str(staging / '.git')],
                          capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        # The half-written .next must not be mistaken for a finished tree later.
        shutil.rmtree(staging, ignore_errors=True)
        raise PolicyError('git dir copy failed: ' + (proc.stderr.strip()[:200] or '?'))
    if git(repo, 'cat-file', '-t', head).strip() != 'commit':
        raise PolicyError('pinned head commit is missing from the repository')
    git(staging, 'checkout', '--detach', '--force', '--quiet', head)
    for sha, ref in ((head, 'refs/review/head'), (target_sha, 'refs/review/target')):
        if git(staging, 'cat-file', '-t', sha).strip() != 'commit':
            raise PolicyError('commit %s is missing from the staged tree' % sha[:12])
        git(staging, 'update-ref', ref, sha)
    # The pinned base must be readable from the tree as well: it is the only
    # baseline the reviewer may diff against.
    if git(staging, 'cat-file', '-t', base).strip() != 'commit':
        raise PolicyError('pinned base commit is missing from the staged tree')
    problem = _tree_problem(staging, head)
    if problem:
        raise PolicyError('staged tree is not clean at the pinned head: ' + problem)
    if tree.exists():
        shutil.rmtree(tree)
    os.replace(str(staging), str(tree))
    return {'target': target, 'target_sha': target_sha, 'method': 'copy-git-dir'}


def stage_isolated(binding, repo, root, mount, input_dir):
    """Materialise one head into its own clone and swap it behind the mount.

    The shared source tree is never checked out: each head gets
    ``<root>/<iid>-<head12>`` plus its own evidence file, and the mount only
    becomes a symlink to that tree once it proves clean at the pinned head with
    the review refs bound. The previous tree stays on disk untouched, so two
    prepared MRs never overwrite each other's work copy.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    tree = root / ('%d-%s' % (binding['iid'], binding['head'][:12]))
    if tree.exists() and _tree_problem(tree, binding['head']):
        shutil.rmtree(tree)
    target = binding['target']
    target_sha = ''
    for ref in ('refs/heads/' + target, 'refs/remotes/origin/' + target):
        proc = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--verify', '--quiet', ref],
                              capture_output=True, text=True, timeout=60)
        if proc.returncode == 0 and len(proc.stdout.strip()) == 40:
            target_sha = proc.stdout.strip().lower()
            break
    if not target_sha:
        raise PolicyError('target branch %s has no pinned commit in the repository' % target)
    if not (tree / '.git').is_dir():
        _clone_tree(repo, tree, binding['head'], binding['base'], target_sha, target)
    if (tree / '.git').is_dir():
        # Re-prove the pair on the tree that is about to be mounted.
        for sha, ref in ((binding['head'], 'refs/review/head'),
                         (target_sha, 'refs/review/target')):
            if git(tree, 'rev-parse', '--verify', '--quiet', ref).strip().lower() != sha:
                git(tree, 'update-ref', ref, sha)
    head = git(tree, 'rev-parse', 'HEAD').strip().lower()
    if head != binding['head']:
        raise PolicyError('staged tree resolves to another head')
    if git(tree, 'status', '--porcelain', '--untracked-files=all').strip():
        raise PolicyError('staged tree is dirty; it cannot back a review')
    if git(repo, 'cat-file', '-t', binding['base']).strip() != 'commit':
        raise PolicyError('pinned base commit is missing from the repository')
    paths = changed_paths(tree, binding['base'], binding['head'])
    input_diff = write_input_diff_at(tree, binding, input_dir)
    mount = Path(mount)
    link = mount.with_name(mount.name + '.next')
    try:
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(str(tree.resolve()), str(link))
        if mount.is_symlink() or not mount.exists():
            os.replace(str(link), str(mount))
        else:
            raise PolicyError('pinned mount is a real directory; migrate it to a symlink first')
    except OSError as exc:
        raise PolicyError('pinned mount could not be pointed at the staged tree: %s'
                          % exc) from exc
    evidence = {'version': 1, 'path': str(tree.resolve()), 'head': head,
                'base': binding['base'], 'clean': True, 'changed_paths': paths,
                'mount': str(mount.resolve()), 'input_diff': input_diff,
                'refs': {'refs/review/head': head, 'refs/review/target': target_sha},
                'target': target,
                'self_contained': (tree / '.git').is_dir(),
                'checked_by': 'git clone --local / git rev-parse HEAD / git status --porcelain /'
                              ' git diff --name-only <base> <head> / symlink swap',
                'scope': SCOPE['path']}
    proof = root / ('%d-%s.json' % (binding['iid'], binding['head'][:12]))
    tmp = proof.with_suffix('.tmp')
    tmp.write_text(json.dumps(evidence, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, proof)
    return {'path': str(tree.resolve()), 'evidence': str(proof.resolve()),
            'changed_paths': paths, 'mount': str(mount), 'input_diff': input_diff}
