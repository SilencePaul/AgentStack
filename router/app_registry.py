"""apps.tsv parsing and deterministic longest-prefix app attribution for MR routing.

The GitLab MR ops connector uses this to decide which app a merge request belongs
to, exactly the way gitlab_ingress.prepare_review classifies a diff, but kept in an
importable helper so the review path stays untouched and the logic is unit-testable.
"""
import re


def parse(text, app_column=1, path_column=2):
    """Return ordered ``[(app_key, dir_prefix)]`` rows from an apps.tsv snapshot.

    The real repository's apps.tsv is pipe-delimited (its header states "'|' 分隔")
    while the shipped review test fixture is tab-delimited; accept both so per-app
    attribution works against example/demo-apps without breaking the tab test.
    Comment lines (leading ``#``) and blank lines are ignored.
    """
    if type(app_column) is not int or app_column < 1 or type(path_column) is not int or path_column < 1:
        raise ValueError('apps.tsv columns are one-based')
    entries = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        fields = re.split(r'[|\t]', line)
        if len(fields) < max(app_column, path_column):
            raise ValueError('apps.tsv row is missing required columns')
        app = fields[app_column - 1].strip()
        path = fields[path_column - 1].strip().strip('/')
        if app and path:
            entries.append((app, path))
    return entries


def _owner(path, prefixes):
    return max((p for p in prefixes if p and (path == p or path.startswith(p + '/'))), key=len, default=None)


def classify(paths, entries):
    """Attribute changed files to a single app via longest-prefix directory match.

    Returns ``(app_key, None)`` when every non-empty path resolves into exactly one
    registered app directory, otherwise ``(None, reason)`` where reason is
    ``'multi'`` (two or more apps touched) or ``'unbound'`` (a file falls outside
    every registered app directory, or nothing is attributed). Callers treat any
    ``None`` as "not a clean single-app change" and must not auto-route it.
    """
    by_prefix = {}
    for app, path in entries:
        by_prefix.setdefault(path, app)
    prefixes = set(by_prefix)
    apps = set()
    unbound = False
    for path in paths:
        if not path:
            continue
        owner = _owner(path, prefixes)
        if owner is None:
            unbound = True
        else:
            apps.add(by_prefix[owner])
    if unbound:
        return None, 'unbound'
    if len(apps) > 1:
        return None, 'multi'
    if len(apps) == 1:
        return next(iter(apps)), None
    return None, 'unbound'
