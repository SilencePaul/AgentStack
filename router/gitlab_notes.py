"""Publish one final review report as one MR note, bound to the reviewed head.

Only the notes endpoints are ever written (``POST``/``PUT`` on
``/projects/:id/merge_requests/:iid/notes``); the merge request itself is read,
never updated, so publishing a report cannot move the reviewed SHA, retarget the
MR or change its title. The head is read before and after the write:

* before -- it must equal the SHA the reviewer actually reviewed; a newer commit
  means this result belongs to the older SHA and must not be presented as the
  current one;
* after  -- it must still be the same SHA, proving the publish had no side effect
  on the branch.

The note carries a stable marker ``<!-- agentstack-report:project:iid:sha -->``.
A retry, a restart or a lost response first reads the notes back and reuses the
existing note (or updates it in place when the body changed), so one reviewed SHA
never accumulates a comment per retry. The author of the written note is read
back and compared with the credential's own identity; a foreign author or a
mismatched body blocks the publication instead of claiming success.
"""
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, build_opener

from .bug_clients import RemoteError, _NoRedirect


class NotesIdentityError(RuntimeError):
    """The writing credential, the read-back author or the body is not ours."""


class NotesHeadDrift(RuntimeError):
    """The MR head is not (or is no longer) the SHA this report reviewed."""


class NotesTooLarge(RuntimeError):
    """The report cannot be published as one note; it must never be truncated."""


class NotesUnavailable(RuntimeError):
    """The credential is missing or unusable; nothing was written."""


def read_secret(env_name=None, file_path=None):
    """Resolve a token without ever echoing it; an empty file is not a token."""
    value = os.environ.get(env_name) if env_name else None
    if not value and file_path:
        try:
            value = Path(file_path).read_text(encoding='utf-8').strip()
        except OSError:
            value = None
    if not isinstance(value, str) or not value or '\r' in value or '\n' in value:
        return None
    return value


def marker(project, iid, sha):
    return '<!-- agentstack-report:%s:%s:%s -->' % (project, iid, sha)


def normalize_body(text):
    """GitLab stores notes without trailing newlines. Compare and digest the
    stored form, otherwise a successful write would be reported as a mismatch
    and every later retry would PUT the same note again."""
    return str(text or '').rstrip('\n')


class Notes:
    def __init__(self, url, read_token, write_token=None, expected_user_id=None,
                 expected_username=None, timeout=20):
        self.url = str(url or '').rstrip('/')
        self.read_token = read_token
        self.write_token = write_token or read_token
        self.expected_user_id = expected_user_id
        self.expected_username = expected_username
        self.timeout = timeout

    @classmethod
    def from_config(cls, settings):
        read = read_secret(settings.get('read_token_env'), settings.get('read_token_file'))
        write = read_secret(settings.get('write_token_env'), settings.get('write_token_file')) or read
        return cls(settings.get('url'), read, write,
                   expected_user_id=settings.get('expected_user_id'),
                   expected_username=settings.get('expected_username'))

    def _token(self, write=False):
        token = self.write_token if write else self.read_token
        if not token:
            raise NotesUnavailable('GitLab credential unavailable')
        return token

    def _http(self, method, path, token, body=None):
        payload = json.dumps(body).encode('utf-8') if body is not None else None
        request = Request(self.url + '/api/v4' + path, data=payload, method=method,
                          headers={'PRIVATE-TOKEN': token, 'Content-Type': 'application/json'})
        try:
            with build_opener(_NoRedirect()).open(request, timeout=self.timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            status = exc.code
            exc.close()
            raise RemoteError(status) from None
        except (URLError, OSError, ValueError):
            raise RemoteError() from None
        return json.loads(raw) if raw else None

    def identity(self):
        try:
            user = self._http('GET', '/user', self._token(True))
        except RemoteError as exc:
            raise NotesUnavailable('identity lookup failed (%s)' % exc.status) from None
        return {'id': user.get('id'), 'username': user.get('username')}

    def verify_identity(self):
        actual = self.identity()
        if not self.expected_user_id and not self.expected_username:
            raise NotesIdentityError('no expected GitLab identity is configured')
        if self.expected_user_id and actual.get('id') != int(self.expected_user_id):
            raise NotesIdentityError('credential is user id %s, expected %s'
                                     % (actual.get('id'), self.expected_user_id))
        if self.expected_username and actual.get('username') != self.expected_username:
            raise NotesIdentityError('credential is %s, expected %s'
                                     % (actual.get('username'), self.expected_username))
        return actual

    def mr(self, project, iid):
        data = self._http('GET', '/projects/%s/merge_requests/%s' % (project, iid),
                          self._token(False))
        return {'sha': data.get('sha'), 'state': data.get('state'),
                'target_branch': data.get('target_branch'), 'web_url': data.get('web_url'),
                'title': data.get('title'),
                'author': (data.get('author') or {}).get('username'),
                'author_id': (data.get('author') or {}).get('id')}

    def notes(self, project, iid, pages=5, per_page=100):
        rows = []
        for page in range(1, pages + 1):
            chunk = self._http('GET', '/projects/%s/merge_requests/%s/notes?per_page=%d&page=%d'
                               % (project, iid, per_page, page), self._token(False)) or []
            rows.extend(chunk)
            if len(chunk) < per_page:
                break
        return rows

    def publish(self, project, iid, sha, body):
        """Create or reuse exactly one note for ``(project, iid, sha)``."""
        body = normalize_body(body)
        if len(body.encode('utf-8')) > 900000:
            raise NotesTooLarge('report is %d bytes' % len(body.encode('utf-8')))
        if marker(project, iid, sha) not in body:
            raise ValueError('report marker missing from body')
        ident = self.verify_identity()
        before = self.mr(project, iid)
        if before['state'] != 'opened':
            raise NotesHeadDrift('MR state is %s' % before['state'])
        if before['sha'] != sha:
            raise NotesHeadDrift('MR head %s is not the reviewed %s'
                                 % (str(before['sha'])[:12], str(sha)[:12]))
        target = None
        for note in self.notes(project, iid):
            if marker(project, iid, sha) in str(note.get('body') or ''):
                target = note
                break
        action = 'created'
        if target is not None:
            author = (target.get('author') or {})
            if author.get('id') != ident['id']:
                raise NotesIdentityError('existing report note was written by %s'
                                         % author.get('username'))
            if note_is_current(target, body):
                action = 'unchanged'
            else:
                target = self._http('PUT', '/projects/%s/merge_requests/%s/notes/%s'
                                    % (project, iid, target['id']), self._token(True),
                                    {'body': body})
                action = 'updated'
        else:
            target = self._http('POST', '/projects/%s/merge_requests/%s/notes'
                                % (project, iid), self._token(True), {'body': body})
        note = self._http('GET', '/projects/%s/merge_requests/%s/notes/%s'
                          % (project, iid, target['id']), self._token(False))
        author = note.get('author') or {}
        if author.get('id') != ident['id'] or author.get('username') != ident['username']:
            raise NotesIdentityError('read-back author %s does not match credential %s'
                                     % (author.get('username'), ident['username']))
        digest = hashlib.sha256(body.encode('utf-8')).hexdigest()
        if hashlib.sha256(str(note.get('body') or '').encode('utf-8')).hexdigest() != digest:
            raise NotesIdentityError('read-back body differs from what was sent')
        after = self.mr(project, iid)
        if after['sha'] != sha:
            raise NotesHeadDrift('MR head moved to %s during publish' % str(after['sha'])[:12])
        return {'note_id': note.get('id'),
                'url': '%s#note_%s' % (before['web_url'], note.get('id')),
                'author': author.get('username'), 'author_id': author.get('id'),
                'sha': sha, 'head_after': after['sha'], 'body_sha256': digest,
                'action': action, 'at': int(time.time()),
                'identity_expected': {'user_id': self.expected_user_id,
                                      'username': self.expected_username}}


    def find(self, project, iid, sha):
        """Read-only: the one note already carrying this head's marker, or None.

        Recovery uses it to adopt a report whose creation response was lost, so
        the comment is reused instead of being written for the same head twice.
        Head/state checks match publish(): a moved head is never adopted."""
        ident = self.verify_identity()
        mr = self.mr(project, iid)
        if mr['state'] != 'opened':
            raise NotesHeadDrift('MR state is %s' % mr['state'])
        if mr['sha'] != sha:
            raise NotesHeadDrift('MR head %s is not the reviewed %s'
                                 % (str(mr['sha'])[:12], str(sha)[:12]))
        for note in self.notes(project, iid):
            if marker(project, iid, sha) not in str(note.get('body') or ''):
                continue
            author = note.get('author') or {}
            if author.get('id') != ident['id']:
                raise NotesIdentityError('existing report note was written by %s'
                                         % author.get('username'))
            body = normalize_body(note.get('body'))
            return {'note_id': note.get('id'),
                    'url': '%s#note_%s' % (mr['web_url'], note.get('id')),
                    'author': author.get('username'), 'author_id': author.get('id'),
                    'sha': sha, 'head_after': mr['sha'],
                    'body_sha256': hashlib.sha256(body.encode('utf-8')).hexdigest(),
                    'body_chars': len(body), 'action': 'adopted',
                    'at': int(time.time()),
                    'identity_expected': {'user_id': self.expected_user_id,
                                          'username': self.expected_username}}
        return None


def note_is_current(note, body):
    return normalize_body(note.get('body')) == normalize_body(body)
