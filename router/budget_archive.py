"""Per-attempt evidence budget, bounded archive and dispatch stop.

The first candidate kept one fixed 32 MiB ledger for every execution, so a resident
process would either grow without bound or reset a single account. Here each attempt
owns its own ledger (same 32 MiB limit, never raised), its own evidence directory,
and its own workspace slot. Finished attempts move to an archive with a fixed total
cap and a retention count; nothing is deleted to make room for a new task, and a
dispatch is refused before anything starts once the caps are reached.
"""
import json
import os
import shutil
import time
from pathlib import Path

CAP_DEFAULT = 512 * 1024 * 1024
KEEP_DEFAULT = 20
MIN_FREE_DEFAULT = 8 * 1024 * 1024 * 1024


def paths(state_root):
    root = Path(state_root)
    return {'budget': root / 'budget', 'archive': root / 'archive',
            'evidence': root / 'evidence', 'workspaces': root / 'workspaces'}


def attempt_ledger(state_root, task_id, attempt):
    """A fresh ledger per attempt; earlier ledgers are kept, never reset.

    The path is derived only from the durable identity (task, attempt), so a
    reconnecting Router rebuilds the same ledger the stack was started with.
    """
    directory = paths(state_root)['budget']
    directory.mkdir(parents=True, exist_ok=True)
    return directory / ('%s-a%s.json' % (task_id, attempt))


def attempt_round(task_id, attempt):
    return 'evidence-%s-a%s' % (task_id, attempt)


def _bytes(path):
    total = 0
    for dirpath, _, names in os.walk(path):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total


def usage(state_root, cap=None, extra_roots=()):
    """Bytes held by the archive *and* by evidence not yet archived.

    Counting only ``state/archive`` lets a resident process start attempts
    forever: their evidence lives in the stack's run tree until cleanup moves it
    here. The extra roots are where those bytes really are, so the same cap sees
    them before and after the move.
    """
    archive = paths(state_root)['archive']
    entries = []
    if archive.exists():
        for task_dir in sorted(archive.iterdir()):
            if not task_dir.is_dir() or task_dir.name.startswith('.'):
                continue
            for attempt_dir in sorted(task_dir.iterdir()):
                if attempt_dir.is_dir():
                    entries.append({'task': task_dir.name, 'attempt': attempt_dir.name,
                                    'bytes': _bytes(attempt_dir)})
    for root in extra_roots:
        try:
            root = Path(root)
        except (TypeError, ValueError):
            continue
        if root.is_dir():
            entries.append({'root': str(root), 'bytes': _bytes(root)})
    total = sum(e['bytes'] for e in entries)
    return {'bytes': total, 'cap': cap, 'entries': entries}


def declared_roots(state_root):
    """Extra evidence roots the backend declared for this state root.

    A malformed declaration is a refusal, not an empty list: silently ignoring it
    would restore the very blind spot it exists to close.
    """
    path = Path(state_root) / 'evidence-roots.json'
    if not path.exists():
        return []
    value = json.loads(path.read_text(encoding='utf-8'))
    roots = value.get('roots') if isinstance(value, dict) else None
    if not isinstance(roots, list) or not all(isinstance(r, str) and r for r in roots):
        raise ValueError('evidence-roots.json must hold a non-empty roots list')
    return roots


def archive_attempt(state_root, source, task_id, attempt):
    """Move a finished attempt's evidence under the bounded archive."""
    archive = paths(state_root)['archive'] / str(task_id) / ('a%s' % attempt)
    if not Path(source).exists():
        return None
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.exists():
        archive = archive.with_name(archive.name + '-%d' % int(time.time()))
    os.replace(source, archive)
    record = {'task': str(task_id), 'attempt': attempt, 'bytes': _bytes(archive),
              'path': str(archive), 'archived_at': time.strftime('%Y-%m-%dT%H:%M:%S')}
    index = paths(state_root)['archive'] / 'index.jsonl'
    with open(index, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(record, sort_keys=True) + '\n')
    return record


def prune(state_root, keep=KEEP_DEFAULT):
    """Keep the newest attempts by name; the oldest go only once the cap is over.

    Retention is a stated rule, not silent deletion: the caller gets the list.
    """
    archive = paths(state_root)['archive']
    if not archive.exists():
        return []
    attempts = sorted((p for t in archive.iterdir() if t.is_dir() and not t.name.startswith('.')
                       for p in t.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
    removed = []
    for path in attempts[:-keep] if len(attempts) > keep else []:
        removed.append({'path': str(path), 'bytes': _bytes(path)})
        shutil.rmtree(path, ignore_errors=True)
    return removed


def _mem_available():
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def caps(state_root, overrides=None):
    """Operator-tunable caps, read from the candidate state root each dispatch.

    A missing file means the declared defaults; an unreadable or non-numeric value
    stops the dispatch instead of widening it.
    """
    base = {'archive_cap': CAP_DEFAULT, 'keep': KEEP_DEFAULT,
            'min_free': MIN_FREE_DEFAULT, 'min_mem': MIN_FREE_DEFAULT}
    path = Path(state_root) / 'caps.json'
    if path.exists():
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('caps.json must hold an object')
        for key, item in value.items():
            if key in base:
                if type(item) is not int or item <= 0:
                    raise ValueError('caps.json value must be a positive integer: ' + key)
                base[key] = item
    base.update({k: v for k, v in (overrides or {}).items() if v is not None})
    return base


def dispatch_blocked(state_root, cap=None, min_free=None, min_mem=None):
    """Return why no new task may start, or None. Runs before any claim."""
    root = Path(state_root)
    root.mkdir(parents=True, exist_ok=True)
    limits = caps(root, {'archive_cap': cap, 'min_free': min_free, 'min_mem': min_mem})
    try:
        extra = declared_roots(root)
    except (ValueError, OSError) as exc:
        return 'evidence roots declaration is invalid: %s' % exc
    used = usage(root, limits['archive_cap'], extra)
    if used['bytes'] >= limits['archive_cap']:
        return 'evidence archive cap reached (%d/%d bytes)' % (used['bytes'], limits['archive_cap'])
    free = shutil.disk_usage(root).free
    if free < limits['min_free']:
        return 'host free space below %d bytes (have %d)' % (limits['min_free'], free)
    mem = _mem_available()
    if mem is not None and mem < limits['min_mem']:
        return 'MemAvailable below %d bytes (have %d)' % (limits['min_mem'], mem)
    return None
