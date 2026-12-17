"""Narrow HTTP adapters for the opt-in bug loop; credentials never enter errors."""
import hashlib
from http.client import HTTPException
import json
import os
import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class RemoteError(RuntimeError):
    def __init__(self, status=None):
        self.status = status
        super().__init__('Remote HTTP status ' + str(status) if status is not None else 'Remote transport or protocol failure')


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _base(value, allow_local=False):
    parsed = urlsplit(value)
    local = allow_local and parsed.hostname in ('127.0.0.1', 'localhost', '::1')
    if (parsed.scheme != 'https' and not (local and parsed.scheme == 'http')) or not parsed.hostname:
        raise ValueError('HTTPS service base required')
    if parsed.username or parsed.password or parsed.query or parsed.fragment or '\\' in value:
        raise ValueError('Invalid service base')
    return value.rstrip('/')


def _http(url, token, method='GET', body=None):
    if not isinstance(token, str) or not token or '\r' in token or '\n' in token:
        raise ValueError('Service credential unavailable')
    payload = json.dumps(body).encode('utf-8') if body is not None else None
    request = Request(url, data=payload, method=method,
                      headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=20) as response:
            if (response.headers.get('X-Multica-Comments-Truncated', '').lower() == 'true'
                    or response.headers.get('X-Multica-Next-Before')):
                raise RemoteError()
            data = response.read()
            return json.loads(data) if data else None
    except HTTPError as exc:
        status = exc.code
        exc.close()
        raise RemoteError(status) from None
    except (URLError, OSError, ValueError, HTTPException):
        raise RemoteError() from None


def _segment(value):
    return quote(str(value), safe='')


def _marker(key):
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9:_-]{1,200}', key):
        raise ValueError('Invalid delivery key')
    return '[router-delivery:' + key + ']'


class CrewGateway:
    def __init__(self, base, credentials_file, *, allow_local=False):
        self.base = _base(base, allow_local)
        official = {'https://inner-dc.example.invalid/synapse-os/apps/ai-crew',
                    'https://platform.dc.example.invalid/synapse-os/apps/ai-crew'}
        if self.base not in official and not (allow_local and urlsplit(self.base).hostname in ('127.0.0.1', 'localhost', '::1')):
            raise ValueError('Unsupported Crew gateway')
        self.credentials_file = Path(credentials_file)
        self._identities = None

    def request(self, side, path, method='GET', body=None):
        if side not in ('mattermost', 'multica') or not path.startswith('/') or path.startswith('//'):
            raise ValueError('Invalid Crew request')
        decoded_path = unquote(urlsplit(path).path)
        if (any(part in ('.', '..') for part in decoded_path.split('/'))
                or decoded_path.startswith('//') or '\\' in decoded_path or '#' in path):
            raise ValueError('Invalid Crew request')
        try:
            credential = json.loads(self.credentials_file.read_text(encoding='utf-8'))['cred'][side]['token']
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError('Crew credentials unavailable') from None
        prefix = '/api/v4' if side == 'mattermost' else '/api'
        return _http(self.base + '/' + side + prefix + path, credential, method, body)

    def identity(self):
        if self._identities is None:
            self._identities = {'mm': self.request('mattermost', '/users/me'),
                                'mc': self.request('multica', '/me')}
        return self._identities

    def issue(self, workspace, id):
        return self.request('multica', '/issues/' + _segment(id) + '?' + urlencode({'workspace_slug': workspace}))

    def update_issue(self, workspace, id, expected_revision, patch):
        if expected_revision is None or not isinstance(patch, dict):
            raise ValueError('Issue revision and patch required')
        return self.request('multica', '/issues/' + _segment(id) + '?' + urlencode({'workspace_slug': workspace}),
                            'PUT', {**patch, 'expected_revision': expected_revision, 'suppress_run': True})

    def _mc_all(self, path, workspace, field):
        result, seen = [], set()
        offset, cursor = 0, None
        for _ in range(10000):
            params = {'workspace_slug': workspace, 'limit': 100, 'offset': offset}
            if cursor is not None:
                params['cursor'] = cursor
            data = self.request('multica', path + '?' + urlencode(params))
            items = data.get(field) if isinstance(data, dict) else data
            if not isinstance(items, list):
                raise RemoteError()
            for item in items:
                if not isinstance(item, dict) or not item.get('id') or item['id'] in seen:
                    raise RemoteError()
                seen.add(item['id'])
                result.append(item)
            next_cursor = data.get('next_cursor') if isinstance(data, dict) else None
            total = data.get('total') if isinstance(data, dict) else None
            more = data.get('has_more') if isinstance(data, dict) else None
            if isinstance(data, dict) and data.get('truncated'):
                raise RemoteError()
            if total is not None and (not isinstance(total, int) or total < len(result)):
                raise RemoteError()
            if next_cursor:
                if next_cursor == cursor or not items:
                    raise RemoteError()
                cursor = next_cursor
            elif (more is True or (total is not None and len(result) < total)
                    or (total is None and more is None and len(items) == 100)):
                if not items:
                    raise RemoteError()
                offset += len(items)
            else:
                return result
        raise RemoteError()

    def issues(self, workspace):
        return self._mc_all('/issues', workspace, 'issues')

    def post(self, channel, text, key, root=''):
        marker = _marker(key)
        author = self.identity()['mm']['id']
        def find():
            before, seen, found = None, set(), None
            for _ in range(10000):
                params = {'per_page': 100}
                if before:
                    params['before'] = before
                data = self.request('mattermost', '/channels/' + _segment(channel) + '/posts?' + urlencode(params))
                if data.get('first_inaccessible_post_time'):
                    raise RemoteError()
                order, posts = data.get('order'), data.get('posts')
                if not isinstance(order, list) or not isinstance(posts, dict) or set(order) & seen:
                    raise RemoteError()
                if not order:
                    return found
                seen.update(order)
                for id in order:
                    p = posts.get(id)
                    if not isinstance(p, dict) or p.get('channel_id') != channel:
                        raise RemoteError()
                    if (p.get('user_id') == author and (p.get('root_id') or '') == root
                            and not p.get('delete_at') and p.get('message', '').endswith(marker)):
                        found = p
                before = order[-1]
            raise RemoteError()
        found = find()
        if found:
            return found
        body = {'channel_id': channel, 'message': text + '\n\n' + marker,
                'pending_post_id': hashlib.sha256((author + ':' + key).encode()).hexdigest()[:26]}
        if root:
            parent = self.request('mattermost', '/posts/' + _segment(root))
            if parent.get('channel_id') != channel:
                raise ValueError('Root does not belong to channel')
            body['root_id'] = root
        try:
            return self.request('mattermost', '/posts', 'POST', body)
        except RemoteError as exc:
            if exc.status is None or exc.status >= 500:
                found = find()
                if found:
                    return found
            raise

    def comment(self, workspace, issue, text, key):
        marker = _marker(key)
        author = self.identity()['mc']['id']
        path = '/issues/' + _segment(issue) + '/comments'
        def find():
            comments = self._mc_all(path, workspace, 'comments')
            return next((c for c in comments if c.get('author_id') == author
                         and c.get('content', '').endswith(marker)), None)
        found = find()
        if found:
            return found
        try:
            return self.request('multica', path + '?' + urlencode({'workspace_slug': workspace}),
                                'POST', {'content': text + '\n\n' + marker})
        except RemoteError as exc:
            if exc.status is None or exc.status >= 500:
                found = find()
                if found:
                    return found
            raise


class GitLab:
    def __init__(self, base, token_env, *, allow_local=False):
        self.base = _base(base, allow_local)
        if not isinstance(token_env, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', token_env):
            raise ValueError('GitLab token environment variable required')
        self.token_env = token_env

    def request(self, path, method='GET', body=None):
        return _http(self.base + '/api/v4' + path, os.environ.get(self.token_env), method, body)

    def project(self, id):
        return self.request('/projects/' + _segment(id))

    def get_mr(self, project, iid):
        return self.request('/projects/' + _segment(project) + '/merge_requests/' + _segment(iid))

    def find_mr(self, project, source, target):
        matches, seen = [], set()
        for page in range(1, 10001):
            params = dict(state='all', source_branch=source, target_branch=target, per_page=100, page=page)
            items = self.request('/projects/' + _segment(project) + '/merge_requests?' + urlencode(params))
            if not isinstance(items, list):
                raise RemoteError()
            for item in items:
                if not isinstance(item, dict) or not item.get('iid') or item['iid'] in seen:
                    raise RemoteError()
                seen.add(item['iid'])
                if item.get('source_branch') == source and item.get('target_branch') == target:
                    matches.append(item)
            if len(items) < 100:
                if len(matches) > 1:
                    raise ValueError('Multiple matching merge requests')
                return matches[0] if matches else None
        raise RemoteError()

    def create_mr(self, project, source, target, title, description):
        found = self.find_mr(project, source, target)
        if found:
            return found
        try:
            return self.request('/projects/' + _segment(project) + '/merge_requests', 'POST',
                                dict(source_branch=source, target_branch=target, title=title, description=description))
        except RemoteError as exc:
            if exc.status is None or exc.status >= 500:
                found = self.find_mr(project, source, target)
                if found:
                    return found
            raise
