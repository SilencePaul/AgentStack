"""Automatic HR author mapping for business notices.

Only the HR notification chain (task project ``hr``, GitLab project 2080, a task
that already carries a business grant and business channel snapshot) is eligible.
An explicit operator registration in ``notice.authors`` always wins. Otherwise the
GitLab merge request is read live for its authoritative author id/username/state,
the same exact Mattermost username (``/users/username/<name>``) is resolved and
verified as one active human account whose e-mail local part agrees when present,
and channel membership is proved live before anything is registered.

A registration is keyed by GitLab instance, GitLab project id and the stable
GitLab author id, and persists its source. Every reuse re-reads GitLab and
Mattermost and refuses rename, deactivation, removal from the channel or any
conflict with an explicit binding / another author; nothing is ever guessed,
fuzzy-matched, sent to the operator or auto-invited. A failure never posts the
business notice: it records an ``Author mapping ...`` block and schedules a
bounded retry so a repaired mapping resumes the same unsent outbox row.
"""
import logging
import re
import time
from urllib.parse import quote, urlparse

MAPPING_PREFIX = 'notice.author_map:'
RETRY_PREFIX = 'notice.author_retry:'
RESOLUTION_PREFIX = 'notice.author_resolution:'
REASON_PREFIX = 'Author mapping '
AUTO_SOURCE = 'auto:gitlab-username-exact'
EXPLICIT_SOURCE = 'explicit:registered_notice'

HR_PROJECT = 'hr'
HR_GITLAB_PROJECT = 2080

_USERNAME_RE = re.compile(r'^[a-z0-9._-]{1,200}$')
_ID_RE = re.compile(r'^[a-z0-9]{20,40}$')
_HEX40_RE = re.compile(r'^[0-9a-f]{40}$')

# Bounded retry for mapping resolution: transient lookup errors start fast and
# back off to five minutes; a definitive refusal is re-checked less often so a
# repaired mapping (channel membership, account state, explicit entry) resumes
# the unsent notice without hammering GitLab/Mattermost.
TRANSIENT_BASE_S = 20
DEFINITIVE_BASE_S = 60
RETRY_CAP_S = 300
TRANSIENT_ALERT_AFTER = 3


def is_mapping_block(text):
    return str(text or '').startswith(REASON_PREFIX)


def _valid_username(value):
    return bool(_USERNAME_RE.match(str(value or '')))


def _valid_id(value):
    return bool(_ID_RE.match(str(value or '')))


def eligible(task, grant=None):
    """Only the HR business-notice chain participates in automatic mapping."""
    if not isinstance(task, dict) or task.get('project_id') != HR_PROJECT:
        return False
    project = task.get('project') or {}
    spec = project.get('mr_review') or {}
    try:
        project_id = int(spec.get('project_id') or 0)
    except (TypeError, ValueError):
        return False
    if project_id != HR_GITLAB_PROJECT:
        return False
    if not isinstance(project.get('business_notice'), dict):
        return False
    if not isinstance(grant, dict):
        return False
    if 'notify' not in (grant.get('actions') or []):
        return False
    return True


def needs_mapping(task, grant=None, route=None):
    """True when this HR notice lacks a verified recipient and must be resolved."""
    if not eligible(task, grant):
        return False
    route = route or {}
    if route.get('unmapped_author'):
        return True
    if grant.get('mapping') == 'missing':
        return True
    # Legacy snapshots may predate the unmapped flag yet carry an empty recipient.
    if not route.get('mention_id') and not route.get('mention_username'):
        notify = grant.get('notify') or {}
        if not str(notify.get('user_id') or '') and not str(notify.get('root_id') or ''):
            return True
    return False


def retry_pending(store, item, now=None):
    """The stored retry record while its next attempt is still in the future."""
    now = int(now if now is not None else time.time())
    record = store.meta(RETRY_PREFIX + str(item.get('id')))
    if isinstance(record, dict) and int(record.get('next_at') or 0) > now:
        return record
    return None


def _fail(problem, reason, transient=False):
    reason = str(reason or 'Author mapping invalid')
    if not reason.startswith(REASON_PREFIX):
        reason = REASON_PREFIX + reason
    return {'ok': False, 'problem': problem, 'reason': reason[:400],
            'transient': bool(transient)}


def _registry_notice(store, config):
    registry = getattr(store, 'project_registry', None)
    data = getattr(registry, 'data', None) if registry is not None else None
    notice = None
    if isinstance(data, dict):
        projects = data.get('projects')
        if isinstance(projects, dict):
            entry = projects.get(HR_PROJECT) or {}
            if isinstance(entry, dict):
                notice = entry.get('notice')
    if not isinstance(notice, dict) and isinstance(config, dict):
        projects = ((config.get('project_registry') or {}).get('projects') or {})
        entry = projects.get(HR_PROJECT) or {}
        if isinstance(entry, dict):
            notice = entry.get('notice')
    return notice if isinstance(notice, dict) else None


def _snapshot_notice(task):
    notice = ((task or {}).get('project') or {}).get('business_notice')
    return notice if isinstance(notice, dict) else None


def _explicit_entry(author, registry_notice, snapshot_notice):
    entries = []
    for label, notice in (('registry notice', registry_notice),
                          ('task business_notice', snapshot_notice)):
        if not isinstance(notice, dict):
            continue
        authors = notice.get('authors')
        if not isinstance(authors, dict) or author not in authors:
            continue
        value = authors.get(author)
        if not isinstance(value, dict):
            return None, _fail('invalid',
                               'Author mapping invalid: explicit mapping for %s is malformed' % author)
        user_id = str(value.get('user_id') or '')
        username = str(value.get('username') or '')
        if not (_valid_id(user_id) and _valid_username(username)):
            return None, _fail('invalid',
                               'Author mapping invalid: explicit mapping for %s lacks a verified MM user_id/username' % author)
        entries.append((label, user_id, username))
    if not entries:
        return None, None
    first = entries[0]
    for label, user_id, username in entries[1:]:
        if user_id != first[1] or username != first[2]:
            return None, _fail('conflict',
                               'Author mapping conflict: explicit mapping for %s differs between %s and %s'
                               % (author, first[0], label))
    return {'user_id': first[1], 'username': first[2], 'source': EXPLICIT_SOURCE,
            'entry_from': first[0]}, None


def _business_channel(registry_notice, snapshot_notice, grant, route):
    notify = (grant or {}).get('notify') or {}
    candidates = []
    if notify.get('channel_id'):
        candidates.append(('task grant', str(notify['channel_id'])))
    if isinstance(snapshot_notice, dict) and snapshot_notice.get('channel_id'):
        candidates.append(('task business_notice', str(snapshot_notice['channel_id'])))
    if isinstance(registry_notice, dict) and registry_notice.get('channel_id'):
        candidates.append(('registered notice', str(registry_notice['channel_id'])))
    if route.get('channel_id'):
        candidates.append(('outbox route', str(route['channel_id'])))
    if not candidates:
        return None, _fail('invalid', 'Author mapping invalid: no registered HR business channel')
    channel_id = candidates[0][1]
    if not _valid_id(channel_id):
        return None, _fail('invalid', 'Author mapping invalid: HR business channel id is malformed')
    for label, value in candidates[1:]:
        if value != channel_id:
            return None, _fail('conflict',
                               'Author mapping conflict: business channel differs between %s and %s'
                               % (candidates[0][0], label))
    team = ''
    for source in (registry_notice, snapshot_notice, route):
        if isinstance(source, dict) and source.get('team'):
            team = str(source['team'])
            break
    if not team:
        return None, _fail('invalid', 'Author mapping invalid: no registered HR business team')
    return {'channel_id': channel_id, 'team': team}, None


def _instance(config, mr=None, task=None):
    candidates = []
    if isinstance(config, dict):
        candidates.append(((config.get('gitlab_ops') or {}).get('gitlab_url') or ''))
    if isinstance(mr, dict):
        candidates.append(mr.get('web_url') or '')
    if isinstance(task, dict):
        spec = ((task.get('project') or {}).get('mr_review') or {})
        candidates.append(spec.get('web_url') or '')
    for value in candidates:
        host = urlparse(str(value or '')).hostname
        if host:
            return host.lower()
    return 'gitlab'


def _http_status(exc):
    match = re.search(r'"http"\s*:\s*(\d+)', str(exc or ''))
    return int(match.group(1)) if match else None


def _mm_user_by_id(client, user_id):
    try:
        data = client.get('/users/' + quote(str(user_id), safe=''))
    except Exception as exc:                       # noqa: BLE001 - classified below
        if _http_status(exc) == 404:
            return None, _fail('invalid',
                               'Author mapping invalid: MM user %s no longer exists' % user_id)
        return None, _fail('transient',
                           'Author mapping failed: MM user lookup error (%s)' % type(exc).__name__,
                           transient=True)
    if not isinstance(data, dict):
        return None, _fail('invalid', 'Author mapping invalid: MM user lookup returned no account')
    return data, None


def _mm_user_by_username(client, username):
    try:
        data = client.get('/users/username/' + quote(str(username), safe=''))
    except Exception as exc:                       # noqa: BLE001 - classified below
        if _http_status(exc) == 404:
            return None, _fail('invalid',
                               'Author mapping invalid: no exact Mattermost account for username %s'
                               % username)
        return None, _fail('transient',
                           'Author mapping failed: MM username lookup error (%s)' % type(exc).__name__,
                           transient=True)
    if not isinstance(data, dict):
        return None, _fail('invalid',
                           'Author mapping invalid: MM username lookup returned no account for %s'
                           % username)
    return data, None


def _verify_mm_user(user, expected_username, require_username_equal=True):
    user_id = str((user or {}).get('id') or '')
    username = str((user or {}).get('username') or '')
    if not (_valid_id(user_id) and _valid_username(username)):
        return ('Author mapping invalid: Mattermost account for %s lacks a valid id/username'
                % expected_username)
    if require_username_equal and username != expected_username:
        return ('Author mapping conflict: Mattermost username %s does not exactly match '
                'GitLab username %s' % (username, expected_username))
    is_bot = (user or {}).get('is_bot')
    if is_bot is True or str(is_bot or '').lower() in ('1', 'true', 'yes'):
        return 'Author mapping invalid: Mattermost account %s is a bot' % username
    roles = str((user or {}).get('roles') or '').lower().split()
    if any('bot' in role for role in roles):
        return 'Author mapping invalid: Mattermost account %s has a bot role' % username
    try:
        delete_at = int((user or {}).get('delete_at') or 0)
    except (TypeError, ValueError):
        return 'Author mapping invalid: Mattermost account %s has malformed delete_at' % username
    if delete_at:
        return 'Author mapping invalid: Mattermost account %s is deactivated or deleted' % username
    email = str((user or {}).get('email') or '').strip()
    if email:
        if '@' not in email:
            return 'Author mapping invalid: Mattermost account %s has a malformed email' % username
        local = email.split('@', 1)[0]
        if local.lower() != username.lower():
            return ('Author mapping invalid: Mattermost email for %s does not match its '
                    'domain account username' % username)
    return None


def _channel_member(client, channel_id, user_id):
    try:
        data = client.get('/channels/%s/members/%s'
                          % (quote(channel_id, safe=''), quote(user_id, safe='')))
    except Exception as exc:                       # noqa: BLE001 - classified below
        if _http_status(exc) == 404:
            return False, _fail('invalid',
                                'Author mapping invalid: Mattermost user %s is not a member of channel %s'
                                % (user_id, channel_id))
        return False, _fail('transient',
                            'Author mapping failed: channel membership lookup error (%s)'
                            % type(exc).__name__, transient=True)
    if not isinstance(data, dict):
        return False, _fail('invalid',
                            'Author mapping invalid: channel membership could not be confirmed for user %s'
                            % user_id)
    member_id = str(data.get('user_id') or '')
    member_channel = str(data.get('channel_id') or '')
    if member_id != user_id or (member_channel and member_channel != channel_id):
        return False, _fail('invalid',
                            'Author mapping invalid: channel membership did not confirm user %s in channel %s'
                            % (user_id, channel_id))
    return True, None


def _explicit_conflicts(store, registry_notice, snapshot_notice, author,
                        instance, project_id, mm_user_id, mm_username):
    for notice in (registry_notice, snapshot_notice):
        authors = (notice or {}).get('authors') if isinstance(notice, dict) else None
        if not isinstance(authors, dict):
            continue
        for other, value in authors.items():
            if str(other) == author or not isinstance(value, dict):
                continue
            other_id = str(value.get('user_id') or '')
            other_name = str(value.get('username') or '')
            if other_id == mm_user_id or other_name == mm_username:
                return _fail('conflict',
                             'Author mapping conflict: MM identity is already explicitly bound to author %s'
                             % other)
    for _key, record in store.meta_prefix(MAPPING_PREFIX).items():
        if not isinstance(record, dict):
            continue
        if record.get('project_id') is not None:
            try:
                if int(record.get('project_id') or 0) != int(project_id):
                    continue
            except (TypeError, ValueError):
                continue
        if instance and record.get('instance') and str(record.get('instance')) != instance:
            continue
        if str(record.get('mm_user_id') or '') == mm_user_id \
                or str(record.get('mm_username') or '') == mm_username:
            if str(record.get('gitlab_username') or '') != author:
                return _fail('conflict',
                             'Author mapping conflict: MM identity is already auto-mapped to author %s'
                             % (record.get('gitlab_username') or record.get('author_id')))
    return None


def _resolve_explicit(store, client, author, entry, channel, registry_notice,
                      snapshot_notice, instance, now):
    user, error = _mm_user_by_id(client, entry['user_id'])
    if error:
        return None, error
    user_id = str(user.get('id') or '')
    username = str(user.get('username') or '')
    if user_id != entry['user_id'] or username != entry['username']:
        return None, _fail('invalid',
                           'Author mapping invalid: explicit mapping for %s no longer matches '
                           'the live MM account' % author)
    detail = _verify_mm_user(user, username, require_username_equal=False)
    if detail:
        return None, _fail('invalid', detail)
    ok, error = _channel_member(client, channel['channel_id'], user_id)
    if not ok:
        return None, error
    conflict = _explicit_conflicts(store, registry_notice, snapshot_notice, author,
                                   instance, HR_GITLAB_PROJECT, user_id, username)
    if conflict:
        return None, conflict
    mapping = {'user_id': user_id, 'username': username, 'source': entry['source'],
               'author': author, 'channel_id': channel['channel_id'],
               'team': channel['team'], 'instance': instance,
               'mm_email': str(user.get('email') or ''),
               'mapping_key': ''}
    if entry.get('entry_from'):
        mapping['entry_from'] = entry['entry_from']
    return mapping, None


def _auto_conflicts(store, registry_notice, snapshot_notice, instance, project_id,
                    author_id, author, mm_user_id, mm_username, channel_id):
    for notice in (registry_notice, snapshot_notice):
        authors = (notice or {}).get('authors') if isinstance(notice, dict) else None
        if not isinstance(authors, dict):
            continue
        for other, value in authors.items():
            if str(other) == author or not isinstance(value, dict):
                continue
            if str(value.get('user_id') or '') == mm_user_id \
                    or str(value.get('username') or '') == mm_username:
                return _fail('conflict',
                             'Author mapping conflict: MM identity is explicitly bound to author %s'
                             % other)
    for _key, record in store.meta_prefix(MAPPING_PREFIX).items():
        if not isinstance(record, dict):
            continue
        if record.get('project_id') is not None:
            try:
                if int(record.get('project_id') or 0) != int(project_id):
                    continue
            except (TypeError, ValueError):
                continue
        if instance and record.get('instance') and str(record.get('instance')) != instance:
            continue
        try:
            same_author = int(record.get('author_id') or 0) == int(author_id)
        except (TypeError, ValueError):
            same_author = False
        if same_author:
            old_gitlab = str(record.get('gitlab_username') or '')
            old_mm_id = str(record.get('mm_user_id') or '')
            old_mm_name = str(record.get('mm_username') or '')
            old_channel = str(record.get('channel_id') or '')
            if old_gitlab != author:
                return _fail('conflict',
                             'Author mapping conflict: GitLab author for id %s was renamed from %s to %s'
                             % (author_id, old_gitlab or '?', author))
            if old_mm_id != mm_user_id:
                return _fail('conflict',
                             'Author mapping conflict: MM user id for author %s drifted from %s to %s'
                             % (author, old_mm_id or '?', mm_user_id))
            if old_mm_name != mm_username:
                return _fail('conflict',
                             'Author mapping conflict: MM username for author %s drifted from %s to %s'
                             % (author, old_mm_name or '?', mm_username))
            if old_channel and old_channel != channel_id:
                return _fail('conflict',
                             'Author mapping conflict: registered channel for author %s changed'
                             % author)
            continue
        old_gitlab = str(record.get('gitlab_username') or '')
        old_mm_id = str(record.get('mm_user_id') or '')
        old_mm_name = str(record.get('mm_username') or '')
        if old_mm_id == mm_user_id or old_mm_name == mm_username:
            return _fail('conflict',
                         'Author mapping conflict: MM identity is already mapped to author %s'
                         % (old_gitlab or record.get('author_id')))
        if old_gitlab == author:
            return _fail('conflict',
                         'Author mapping conflict: GitLab username %s is already mapped to author id %s'
                         % (author, record.get('author_id')))
    return None


def _register_auto(store, registry_notice, snapshot_notice, instance, project_id,
                   author_id, author, mm_user_id, mm_username, mm_email,
                   channel_id, now):
    key = '%s%s:%s:%s' % (MAPPING_PREFIX, instance, project_id, author_id)
    with store.transaction():
        conflict = _auto_conflicts(store, registry_notice, snapshot_notice, instance,
                                   project_id, author_id, author, mm_user_id,
                                   mm_username, channel_id)
        if conflict:
            return None, conflict
        existing = store.meta(key)
        if not isinstance(existing, dict):
            existing = {}
        verified_count = int(existing.get('verified_count') or 0) + 1
        record = {
            'version': 1,
            'instance': instance,
            'project_id': int(project_id),
            'author_id': int(author_id),
            'gitlab_username': author,
            'gitlab_author_state': 'active',
            'mm_user_id': mm_user_id,
            'mm_username': mm_username,
            'mm_email': mm_email,
            'channel_id': channel_id,
            'source': str(existing.get('source') or AUTO_SOURCE),
            'registered_at': int(existing.get('registered_at') or now),
            'verified_at': now,
            'verified_count': verified_count,
        }
        store.set_meta(key, record)
    return {'user_id': mm_user_id, 'username': mm_username, 'source': record['source'],
            'author': author, 'author_id': int(author_id), 'instance': instance,
            'mapping_key': key, 'channel_id': channel_id, 'mm_email': mm_email}, None


def _resolve_auto(store, client, config, task, author, channel, registry_notice,
                  snapshot_notice, now):
    reader = getattr(store, 'author_gitlab_reader', None)
    if not callable(reader):
        registry = getattr(store, 'project_registry', None)
        if registry is not None and hasattr(registry, '_ops_router'):
            try:
                ops_client = registry._ops_router().client
                reader = ops_client.mr
            except Exception:
                reader = None
    if not callable(reader):
        return None, _fail('transient',
                           'Author mapping failed: GitLab reader unavailable for live author readback',
                           transient=True)
    spec = ((task or {}).get('project') or {}).get('mr_review') or {}
    try:
        iid = int(spec.get('iid'))
        expected_project = int(spec.get('project_id') or HR_GITLAB_PROJECT)
    except (TypeError, ValueError):
        return None, _fail('invalid', 'Author mapping invalid: task has no pinned MR binding')
    try:
        mr = reader(iid)
    except Exception as exc:                       # noqa: BLE001 - classified below
        status = getattr(exc, 'status', None)
        if status in (403, 404):
            return None, _fail('invalid',
                               'Author mapping invalid: GitLab MR !%s is not readable (HTTP %s)'
                               % (iid, status))
        return None, _fail('transient',
                           'Author mapping failed: GitLab MR read error (%s)' % type(exc).__name__,
                           transient=True)
    if not isinstance(mr, dict):
        return None, _fail('transient',
                           'Author mapping failed: GitLab MR read returned no merge request',
                           transient=True)
    if mr.get('project_id') is not None:
        try:
            live_project = int(mr.get('project_id'))
        except (TypeError, ValueError):
            live_project = -1
        if live_project != expected_project:
            return None, _fail('conflict',
                               'Author mapping conflict: GitLab MR !%s belongs to another project'
                               % iid)
    if mr.get('iid') is not None:
        try:
            live_iid = int(mr.get('iid'))
        except (TypeError, ValueError):
            live_iid = -1
        if live_iid != iid:
            return None, _fail('conflict',
                               'Author mapping conflict: GitLab read returned another merge request')
    author_obj = mr.get('author')
    if not isinstance(author_obj, dict):
        return None, _fail('invalid',
                           'Author mapping invalid: GitLab MR !%s carries no author identity' % iid)
    try:
        author_id = int(author_obj.get('id'))
    except (TypeError, ValueError):
        author_id = 0
    if author_id <= 0:
        return None, _fail('invalid',
                           'Author mapping invalid: GitLab MR !%s author id is missing' % iid)
    gitlab_username = str(author_obj.get('username') or '')
    if not _valid_username(gitlab_username):
        return None, _fail('invalid',
                           'Author mapping invalid: GitLab author username is malformed')
    if gitlab_username != author:
        return None, _fail('conflict',
                           'Author mapping conflict: GitLab author %s differs from authorized author %s'
                           % (gitlab_username, author))
    gitlab_state = str(author_obj.get('state') or '').lower()
    if gitlab_state != 'active':
        return None, _fail('invalid',
                           'Author mapping invalid: GitLab author %s is not active (state=%s)'
                           % (author, gitlab_state or 'unknown'))
    if author_obj.get('bot') is True:
        return None, _fail('invalid',
                           'Author mapping invalid: GitLab author %s is a bot' % author)
    instance = _instance(config, mr=mr, task=task)
    user, error = _mm_user_by_username(client, gitlab_username)
    if error:
        return None, error
    detail = _verify_mm_user(user, gitlab_username, require_username_equal=True)
    if detail:
        return None, _fail('invalid', detail)
    mm_user_id = str(user.get('id') or '')
    mm_username = str(user.get('username') or '')
    mm_email = str(user.get('email') or '')
    ok, error = _channel_member(client, channel['channel_id'], mm_user_id)
    if not ok:
        return None, error
    mapping, error = _register_auto(store, registry_notice, snapshot_notice, instance,
                                    expected_project, author_id, author, mm_user_id,
                                    mm_username, mm_email, channel['channel_id'], now)
    if error:
        return None, error
    mapping['team'] = channel['team']
    return mapping, None


def resolve(store, client, task, item, route, grant=None, config=None, now=None):
    """Resolve one HR notice recipient: explicit registration first, then exact auto."""
    now = int(now if now is not None else time.time())
    route = dict(route or {})
    author = str((grant or {}).get('author') or route.get('unmapped_author_name') or '')
    if not _valid_username(author):
        return _fail('invalid', 'Author mapping invalid: MR author username is missing or malformed')
    registry_notice = _registry_notice(store, config)
    snapshot_notice = _snapshot_notice(task)
    channel, error = _business_channel(registry_notice, snapshot_notice, grant, route)
    if error:
        return error
    entry, error = _explicit_entry(author, registry_notice, snapshot_notice)
    if error:
        return error
    instance = _instance(config, task=task)
    if entry:
        mapping, error = _resolve_explicit(store, client, author, entry, channel,
                                           registry_notice, snapshot_notice, instance, now)
    else:
        mapping, error = _resolve_auto(store, client, config, task, author, channel,
                                       registry_notice, snapshot_notice, now)
    if error:
        return error
    mapping['channel_id'] = channel['channel_id']
    mapping['team'] = channel['team']
    return {'ok': True, 'mapping': mapping}


def build_route(route, mapping, task=None):
    """Rebuild one verified HR route; inherited roots and unmapped flags are dropped."""
    new = dict(route or {})
    for key in ('unmapped_author', 'unmapped_author_name', 'root_id',
                'mention_id', 'mention_username', 'source_user_id', 'dm_user'):
        new.pop(key, None)
    new['channel_id'] = mapping['channel_id']
    new['team'] = mapping['team']
    new['mention_id'] = mapping['user_id']
    new['mention_username'] = mapping['username']
    if not new.get('mr_iid'):
        spec = ((task or {}).get('project') or {}).get('mr_review') or {}
        if spec.get('iid'):
            new['mr_iid'] = spec['iid']
    return new


def mark_success(store, item, task, route, mapping, now=None):
    """Clear the mapping block/retry and persist the resolution source for audit."""
    now = int(now if now is not None else time.time())
    outbox_id = str(item.get('id'))
    resolution = {
        'outbox_id': item.get('id'),
        'dedup_key': item.get('dedup_key'),
        'task_id': item.get('task_id'),
        'author': mapping.get('author') or '',
        'source': mapping.get('source'),
        'entry_from': mapping.get('entry_from') or '',
        'mm_user_id': mapping.get('user_id'),
        'mm_username': mapping.get('username'),
        'gitlab_author_id': mapping.get('author_id'),
        'instance': mapping.get('instance'),
        'mapping_key': mapping.get('mapping_key') or '',
        'channel_id': mapping.get('channel_id'),
        'route': route,
        'resolved_at': now,
    }
    with store.transaction():
        store.set_meta('outbox_blocked:' + outbox_id, None)
        store.set_meta(RETRY_PREFIX + outbox_id, None)
        store.set_meta(RESOLUTION_PREFIX + outbox_id, resolution)
    try:
        if item.get('task_id'):
            store.event(item['task_id'], 'notice_author_mapped', resolution)
    except Exception:                              # noqa: BLE001 - audit is best-effort
        logging.warning('author mapping audit event failed', exc_info=True)
    return resolution


def mark_failure(store, item, task, failure, now=None):
    """Record the mapping block, bounded retry schedule and deduplicated admin alert."""
    now = int(now if now is not None else time.time())
    outbox_id = str(item.get('id'))
    reason = str((failure or {}).get('reason') or 'Author mapping invalid')[:300]
    if not reason.startswith(REASON_PREFIX):
        reason = REASON_PREFIX + reason
    problem = (failure or {}).get('problem') or 'invalid'
    transient = bool((failure or {}).get('transient'))
    key = RETRY_PREFIX + outbox_id
    previous = store.meta(key)
    previous = previous if isinstance(previous, dict) else {}
    attempts = int(previous.get('attempts') or 0) + 1
    base = TRANSIENT_BASE_S if transient else DEFINITIVE_BASE_S
    next_at = now + min(base * (2 ** max(0, attempts - 1)), RETRY_CAP_S)
    record = {'attempts': attempts, 'next_at': next_at, 'updated_at': now,
              'last_problem': problem, 'last_error': reason,
              'transient': transient}
    if previous.get('alerted'):
        record['alerted'] = True
    threshold = TRANSIENT_ALERT_AFTER if transient else 1
    should_alert = attempts >= threshold and not previous.get('alerted')
    if should_alert and task:
        try:
            from .admin_alert import enqueue_notice_failure
            enqueue_notice_failure(store, item, task, reason, now=now)
        except Exception:                          # noqa: BLE001 - block still stands
            logging.warning('author mapping alert registration failed', exc_info=True)
        else:
            record['alerted'] = True
    with store.transaction():
        store.set_meta('outbox_blocked:' + outbox_id, reason)
        store.set_meta(key, record)
    return reason
