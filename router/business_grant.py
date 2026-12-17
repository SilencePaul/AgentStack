"""Task-scoped business authorization for one explicit MR (merge + notify).

An authorization is operator-supplied data bound to the exact MR the Router pinned
(project, iid, target, head) and to the MR author as the single notification target.
It is never derived from model text and never global: it is kept in this task's
snapshot only, and every privileged action re-checks it against that snapshot.
"""
import re

from .execution import PolicyError

GRANT_VERSION = 1
ACTIONS = ('merge_mr', 'notify')
_USERNAME_RE = re.compile(r'^[a-z0-9._-]{1,200}$')
_ID_RE = re.compile(r'^[a-z0-9]{20,40}$')
_TEAM_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
_HEX40_RE = re.compile(r'^[0-9a-f]{40}$')


def validate(grant, binding, notice=None):
    """Normalise one authorization and prove it names the pinned MR and its author.

    Read-only tasks simply pass ``authorization=None``; anything incomplete is
    refused here rather than being widened later by a default."""
    if not isinstance(grant, dict):
        raise PolicyError('Business authorization required')
    if grant.get('version') != GRANT_VERSION:
        raise PolicyError('Business authorization version must be %d' % GRANT_VERSION)
    try:
        project_id, iid = int(grant.get('project_id')), int(grant.get('iid'))
    except (TypeError, ValueError) as exc:
        raise PolicyError('Business authorization requires numeric project_id and iid') from exc
    if project_id != binding['project_id'] or iid != binding['iid']:
        raise PolicyError('Business authorization names another MR')
    if str(grant.get('target') or '') != binding['target']:
        raise PolicyError('Business authorization target mismatch')
    head = str(grant.get('head') or '').lower()
    if not _HEX40_RE.match(head):
        raise PolicyError('Business authorization requires the full 40-hex head SHA')
    if head != binding['head']:
        raise PolicyError('Business authorization head drifted from the pinned head')
    author = str(grant.get('author') or '')
    if not _USERNAME_RE.match(author):
        raise PolicyError('Business authorization requires the MR author username')
    notify = grant.get('notify') if isinstance(grant.get('notify'), dict) else {}
    dm_user = str(notify.get('dm_user') or '')
    user_id = str(notify.get('user_id') or '')
    channel_id = str(notify.get('channel_id') or '')
    root_id = str(notify.get('root_id') or '')
    if dm_user != author:
        raise PolicyError('Notification target must be the MR author')
    # When the project registers its business channel, that channel determines the
    # route and there is no per-task thread root to prove; an operator-supplied
    # grant still has to name the verified MM user, channel and thread.
    registered = str(notice.get('channel_id') or '') if isinstance(notice, dict) else ''
    if registered and channel_id != registered:
        raise PolicyError('Notification channel differs from the registered business channel')
    missing_mapping = grant.get('mapping') == 'missing'
    if missing_mapping:
        # An explicitly wildcarded standing policy may authorise an MR whose author
        # has no verified MM identity yet. The grant stays merge-authorising, but its
        # notify half carries no recipient so delivery suppresses the business post
        # and pages the maintenance thread instead of misposting to a fallback target.
        if not registered or not _ID_RE.match(channel_id):
            raise PolicyError('Missing-mapping authorization requires the registered business channel')
        if user_id or root_id:
            raise PolicyError('Missing-mapping authorization must not name an MM user or thread')
        if (notice.get('authors') or {}).get(author):
            raise PolicyError('Missing-mapping authorization conflicts with the registered author mapping')
    else:
        root_ok = bool(_ID_RE.match(root_id)) or bool(registered)
        if not (_ID_RE.match(user_id) and _ID_RE.match(channel_id) and root_ok):
            raise PolicyError('Notification target needs the verified MM user, channel and thread ids')
    actions = [a for a in (grant.get('actions') or []) if a in ACTIONS]
    if 'merge_mr' not in actions or 'notify' not in actions:
        raise PolicyError('Business authorization must grant merge_mr and notify')
    normalised = {'version': GRANT_VERSION, 'project_id': project_id, 'iid': iid,
                  'target': binding['target'], 'head': head, 'author': author,
                  'notify': {'dm_user': dm_user, 'user_id': user_id,
                             'channel_id': channel_id, 'root_id': root_id},
                  'actions': actions, 'basis': str(grant.get('basis') or '')[:500]}
    if missing_mapping:
        normalised['mapping'] = 'missing'
    return normalised


DERIVED_BASIS = 'derived: registered business channel + approved standing policy'


def derive(binding, author, notice, policy):
    """Derive this task's minimal grant from the registration and approved policy.

    ``None`` means the approved policy does not authorise business execution, so
    the task stays a read-only review. An authorising policy with an unmapped MR
    author is refused here: the normal entrance reports it and raises one admin
    alert, never a silent widening (global merge bit) or downgrade.
    """
    if not isinstance(policy, dict) or policy.get('version') != GRANT_VERSION:
        raise PolicyError('Approved project policy required to derive authorization')
    if policy.get('paused') is True:
        return None
    actions = [a for a in (policy.get('actions') or []) if a in ACTIONS]
    if 'merge_mr' not in actions or 'notify' not in actions:
        return None
    if not isinstance(notice, dict):
        raise PolicyError('Derived authorization requires the registered business channel')
    author = str(author or '')
    if not _USERNAME_RE.match(author):
        raise PolicyError('Derived authorization requires the MR author username')
    mapped = (notice.get('authors') or {}).get(author)
    if mapped:
        grant = {'version': GRANT_VERSION, 'project_id': binding['project_id'],
                 'iid': binding['iid'], 'target': binding['target'],
                 'head': binding['head'], 'author': author,
                 'notify': {'dm_user': author, 'user_id': mapped['user_id'],
                            'channel_id': notice['channel_id'], 'root_id': ''},
                 'actions': ['merge_mr', 'notify'], 'basis': DERIVED_BASIS}
    else:
        scope = policy.get('scope') if isinstance(policy.get('scope'), dict) else {}
        authors = [str(a) for a in (scope.get('authors') or [])]
        if '*' not in authors:
            raise PolicyError('No verified MM identity registered for author ' + author)
        grant = {'version': GRANT_VERSION, 'project_id': binding['project_id'],
                 'iid': binding['iid'], 'target': binding['target'],
                 'head': binding['head'], 'author': author, 'mapping': 'missing',
                 'notify': {'dm_user': author, 'user_id': '',
                            'channel_id': notice['channel_id'], 'root_id': ''},
                 'actions': ['merge_mr', 'notify'], 'basis': DERIVED_BASIS}
    return validate(grant, binding, notice=notice)


def validate_notice(notice):
    """Normalise the project's registered business channel and author mapping.

    A project that registers a business channel promises every business result goes
    there, addressed to that MR's author. An incomplete block is refused when the
    registry loads: silently falling back to the operator DM is exactly the mixing
    of maintenance control with business results this registration replaces.
    """
    if not isinstance(notice, dict):
        raise PolicyError('Registered business channel must be an object')
    team = str(notice.get('team') or '')
    channel = str(notice.get('channel') or '')
    channel_id = str(notice.get('channel_id') or '')
    if not _TEAM_RE.match(team):
        raise PolicyError('Registered business channel requires the MM team name')
    if not channel or not _ID_RE.match(channel_id):
        raise PolicyError('Registered business channel requires its MM channel id and name')
    authors = notice.get('authors')
    if not isinstance(authors, dict) or not authors:
        raise PolicyError('Registered business channel requires the author mapping')
    mapping = {}
    for author, value in authors.items():
        user_id = str((value or {}).get('user_id') or '')
        username = str((value or {}).get('username') or '')
        if not (_USERNAME_RE.match(str(author)) and _ID_RE.match(user_id)
                and _USERNAME_RE.match(username)):
            raise PolicyError('Author mapping needs the verified MM id and username for ' + str(author))
        mapping[str(author)] = {'user_id': user_id, 'username': username}
    return {'team': team, 'team_id': str(notice.get('team_id') or ''),
            'channel': channel, 'channel_id': channel_id,
            'channel_display': str(notice.get('channel_display') or ''),
            'authors': mapping}


def route(grant, notice=None):
    """The one route this grant may notify.

    A registered business channel wins over the operator DM: the merge result is a
    business fact its author reads there, and the maintenance thread must not double
    as that channel. The @target is the author's verified MM identity taken from that
    registration - never an operator hard-coded for every MR - and no thread root
    travels with it, so a root bound to another channel can never be inherited.
    """
    if notice:
        mapped = (notice.get('authors') or {}).get(grant['author'])
        if mapped:
            return {'channel_id': notice['channel_id'], 'team': notice['team'],
                    'mention_id': mapped['user_id'],
                    'mention_username': mapped['username'], 'mr_iid': grant['iid']}
        if grant.get('mapping') == 'missing':
            # No verified @target exists yet. Keep the business channel identity on
            # the route but flag it so delivery suppresses the post and raises one
            # maintenance alert instead of posting with a guessed or fallback target.
            return {'channel_id': notice['channel_id'], 'team': notice['team'],
                    'mr_iid': grant['iid'], 'unmapped_author': True,
                    'unmapped_author_name': grant['author']}
        raise PolicyError('No verified MM identity registered for author ' + grant['author'])
    notify = grant['notify']
    return {'channel_id': notify['channel_id'], 'root_id': notify['root_id'],
            'dm_user': notify['dm_user'], 'mention_id': notify['user_id'],
            'mr_iid': grant['iid']}


def task_grant(task, action):
    """The task-scoped grant allowing ``action``, re-checked against the snapshot.

    Returns None for read-only tasks and for any drift from the pinned binding, so
    a snapshot edited after admission can never widen its own permissions."""
    project = (task or {}).get('project') or {}
    grant = project.get('business_authorization')
    spec = project.get('mr_review') or {}
    if not isinstance(grant, dict) or grant.get('version') != GRANT_VERSION:
        return None
    if action not in (grant.get('actions') or []) or action not in ACTIONS:
        return None
    if (str(grant.get('project_id')) != str(spec.get('project_id'))
            or str(grant.get('iid')) != str(spec.get('iid'))
            or str(grant.get('target')) != str(spec.get('target'))
            or str(grant.get('head')) != str(spec.get('head'))):
        return None
    return grant
