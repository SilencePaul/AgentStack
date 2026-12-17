"""Verify issue links and advance status on AgentStack-owned defect tables."""
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import urlencode, urlsplit

from .bug_clients import RemoteError, _base, _http


_GATEWAYS = {
    'https://inner-dc.example.invalid/synapse-os/feishu/gateway/open-apis',
    'https://platform.dc.example.invalid/synapse-os/feishu/gateway/open-apis',
}


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise ValueError('Invalid table identifier')
    return value


def _text(value):
    if value is None:
        return ''
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ''.join(_text(v) for v in value)
    if isinstance(value, dict):
        return _text(value.get('text', value.get('name', value.get('link', ''))))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    raise ValueError('Unsupported table cell')


class FeishuTable:
    def __init__(self, base, token_file=None, *, token_env=None, allow_local=False):
        self.base = _base(base, allow_local)
        local = allow_local and urlsplit(self.base).hostname in ('127.0.0.1', 'localhost', '::1')
        if self.base not in _GATEWAYS and not local:
            raise ValueError('Unsupported Feishu gateway')
        self.token_file = Path(token_file) if token_file else None
        self.token_env = token_env

    def _token(self):
        token = None
        if self.token_file:
            try:
                if os.name != 'nt' and self.token_file.stat().st_mode & 0o077:
                    raise ValueError('Feishu token file must be private')
                values = []
                for line in self.token_file.read_text(encoding='utf-8').splitlines():
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    match = re.fullmatch(r'(?:export\s+)?FEISHU_TOKEN\s*=\s*(.*?)\s*', line)
                    if match:
                        value = match[1]
                        if len(value) >= 2 and value[0] == value[-1] and value[0] in '\"\'':
                            value = value[1:-1]
                        values.append(value)
                if len(values) != 1:
                    raise ValueError('Feishu token file needs one FEISHU_TOKEN')
                token = values[0]
            except OSError:
                raise ValueError('Feishu token file unavailable') from None
        elif self.token_env:
            token = os.environ.get(self.token_env)
        if not isinstance(token, str) or not re.fullmatch(r'fh_u_[A-Za-z0-9_-]+', token):
            raise ValueError('Feishu user credential unavailable')
        return token

    def request(self, path, method='GET', body=None):
        route = urlsplit(path).path
        record = re.fullmatch(r'/bitable/v1/apps/[A-Za-z0-9_-]+/tables/[A-Za-z0-9_-]+/records/[A-Za-z0-9_-]+', route)
        search = re.fullmatch(r'/bitable/v1/apps/[A-Za-z0-9_-]+/tables/[A-Za-z0-9_-]+/records/search', route)
        if not path.startswith('/') or path.startswith('//') or '#' in path or not ((method == 'POST' and search and body == {}) or (method == 'GET' and record and not search and body is None)):
            raise ValueError('Only table reads are supported by request')
        return self._call(path, method, body)

    def _call(self, path, method, body):
        result = _http(self.base + path, self._token(), method, body)
        if not isinstance(result, dict) or result.get('code') != 0 or not isinstance(result.get('data'), dict):
            raise RemoteError()
        return result['data']

    def _records(self, path):
        rows, seen_ids, seen_pages = [], set(), set()
        page = None
        for _ in range(10000):
            query = {'page_size': 100}
            if page is not None:
                query['page_token'] = page
            data = self.request(path + '/search?' + urlencode(query), 'POST', {})
            if not isinstance(data, dict) or not isinstance(data.get('items'), list) or not isinstance(data.get('has_more'), bool):
                raise RemoteError()
            for row in data['items']:
                if not isinstance(row, dict):
                    raise RemoteError()
                rid = _id(row.get('record_id'))
                if rid in seen_ids:
                    raise ValueError('Duplicate table record; incomplete snapshot')
                seen_ids.add(rid)
                rows.append(row)
            if not data['has_more']:
                if isinstance(data.get('total'), int) and data['total'] != len(rows):
                    raise ValueError('Table snapshot truncated')
                if data.get('page_token'):
                    raise ValueError('Ambiguous table pagination')
                return rows
            page = data.get('page_token')
            if not isinstance(page, str) or not page or page in seen_pages or not data['items']:
                raise ValueError('Table pagination did not advance')
            seen_pages.add(page)
        raise ValueError('Table snapshot truncated')

    def _validate(self, row, issue, binding):
        table, mc = binding['defect_table'], binding['multica']
        fields = row.get('fields')
        if not isinstance(fields, dict):
            raise ValueError('Table record fields unavailable')
        mapping = table['fields']
        for name in ('issueId', 'projectId', 'type', 'status'):
            if not isinstance(mapping.get(name), str) or not mapping[name]:
                raise ValueError('Required table field mapping unavailable')
        if len({mapping[k] for k in ('issueId', 'projectId', 'type', 'status')}) != 4:
            raise ValueError('Required table field mappings overlap')
        if not issue.get('id') or _text(fields.get(mapping['issueId'])) != issue['id']:
            raise ValueError('Table issue link changed')
        expected_project = mc['project_id'] if mc['scope'] == 'project' else 'workspace:' + mc['workspace_slug']
        local = binding.get('source', {}).get('provider') == 'local'
        project = _text(fields.get(mapping['projectId']))
        if (local and not project) or project not in ('', expected_project):
            raise ValueError('Table project link changed')
        if _text(fields.get(mapping['type'])).lower() not in ('bug', '缺陷'):
            raise ValueError('Table source is not a bug')
        rid = _id(row.get('record_id'))
        if local:
            record_ids = table.get('record_ids', {})
            if not isinstance(record_ids, dict) or (issue['id'] in record_ids and record_ids[issue['id']] != rid):
                raise ValueError('Table record does not match local binding')
        else:
            source = json.dumps([table['app_token'], table['table_id'], rid], ensure_ascii=False, separators=(',', ':'))
            marker = '[ai-native:table:' + hashlib.sha256(source.encode('utf-8')).hexdigest() + ']'
            if not issue.get('description', '').endswith('\n\n' + marker):
                raise ValueError('Table source marker mismatch')
        status = _text(fields.get(mapping['status']))
        if not status:
            raise ValueError('Table status unavailable')
        return {'record_id': rid, 'status': status}

    def _path(self, table):
        return '/bitable/v1/apps/' + _id(table['app_token']) + '/tables/' + _id(table['table_id']) + '/records'

    def record(self, issue, binding):
        table = binding['defect_table']
        path = self._path(table)
        issue_field = table['fields'].get('issueId')
        if not isinstance(issue_field, str) or not issue_field:
            raise ValueError('Table issue field mapping unavailable')
        rows = self._records(path)
        if any(not isinstance(row.get('fields'), dict) for row in rows):
            raise ValueError('Table snapshot fields unavailable')
        matches = [row for row in rows
                   if _text(row['fields'].get(issue_field)) == issue['id']]
        if len(matches) != 1:
            raise ValueError('Table issue link is missing or ambiguous')
        selected = self._validate(matches[0], issue, binding)
        return self._read_record(path, selected['record_id'], issue, binding)

    def _read_record(self, path, record_id, issue, binding):
        fresh = self.request(path + '/' + record_id)
        row = fresh.get('record') if isinstance(fresh, dict) else None
        if not isinstance(row, dict) or row.get('record_id') != record_id:
            raise ValueError('Table record identity changed')
        return self._validate(row, issue, binding)

    def transition(self, issue, binding, expected, target, *, expected_record_id=None):
        table = binding['defect_table']
        if binding.get('source', {}).get('provider') != 'local' or table.get('sync_owner') != 'agentstack':
            raise ValueError('Only the local table owner can change status')
        if (expected, target) not in (('待修', '修复中'), ('修复中', '待复测')):
            raise ValueError('Unsupported defect transition')
        current = self.record(issue, binding)
        rid = current['record_id']
        if expected_record_id is not None and rid != expected_record_id:
            raise ValueError('Table record identity changed')
        if current['status'] == target:
            return current
        if current['status'] != expected:
            raise ValueError('Table status changed before transition')
        path = self._path(table)
        # The Bitable record API has no conditional revision parameter. Change only
        # the status cell, then verify identity, ownership fields and status again.
        result = self._call(path + '/' + rid, 'PUT', {'fields': {table['fields']['status']: target}})
        if not isinstance(result.get('record'), dict) or result['record'].get('record_id') != rid:
            raise ValueError('Table update returned a different record')
        verified = self._read_record(path, rid, issue, binding)
        if verified['status'] != target:
            raise ValueError('Table transition could not be verified')
        return verified
