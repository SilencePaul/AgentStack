"""Mattermost adapter; all network operations use the installed ai-crew CLI."""
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import quote

from .notice_text import MAX_POST_CHARS


class TransportRejected(RuntimeError):
    """A policy rejection must not be retried without explicit content review."""


class IdentityMismatch(RuntimeError):
    """The installed ticket is not the account this sender is bound to."""


class UpdateUnconfirmed(RuntimeError):
    """The edit went out but its landing could not be read back.

    The next attempt reads the post before writing again, so an edit that landed
    costs exactly one PUT even across a restart."""


def _same_body(post, body):
    """Whole-body equality under the only normalisation an edit may assume.

    Line endings and trailing whitespace are transport noise; anything else that
    differs means the edit was not applied and must be retried on the same post."""
    if not isinstance(post, dict):
        return False
    current = str(post.get('message') or '').replace('\r\n', '\n').rstrip()
    intended = str(body or '').replace('\r\n', '\n').rstrip()
    return bool(intended) and current == intended


class AiCrew:
    def __init__(self, script, base=None, cancel_event=None, identity=None):
        self.script, self.base = str(script), base
        self.cancel_event=cancel_event
        # Bound sender identity; empty means unbound (read-only callers, tests).
        self.identity=dict(identity or {})

    def call(self, *args):
        if self.cancel_event is not None and self.cancel_event.is_set():raise RuntimeError('Transport stopped')
        command = [sys.executable, '-X', 'utf8', self.script]
        if self.base:
            command += ['--base', self.base]
        result = subprocess.run(command + list(args), capture_output=True, text=True,
                                encoding='utf-8', timeout=15,
                                env=self._subprocess_env())
        try:
            data = json.loads(result.stdout)
        except (ValueError, TypeError):
            data = None
        if result.returncode or not isinstance(data, dict) or data.get('ok') is not True:
            serialized = json.dumps(data, ensure_ascii=False) if isinstance(data, dict) else ''
            if re.search(r'WAF', serialized, re.I) and (data.get('http') == 403 or re.search(r'HTTP\s*403', serialized, re.I)):
                raise TransportRejected('HTTP 403 WAF rejection; automatic retry requires content review')
            raise RuntimeError(self._failure_metadata(args, result, data))
        return data

    @staticmethod
    def _failure_metadata(args, result, data):
        # Never log stdout/stderr or argv payloads: they may contain credentials
        # or model/user text. Keep protocol metadata and a bounded redacted error.
        metadata = {'command': str(args[0]) if args else '', 'exit': result.returncode}
        if isinstance(data, dict):
            if isinstance(data.get('http'), int):
                metadata['http'] = data['http']
            body = data.get('data') if isinstance(data.get('data'), dict) else data
            for field in ('error', 'error_id', 'message', '_error', '_raw'):
                value = body.get(field)
                if isinstance(value, str):
                    value = re.sub(r'(?i)bearer\s+\S+', 'Bearer [REDACTED]', value)
                    value = re.sub(r'(?i)(?:fh_u_|sk-|mm_pat_|mcp_)[A-Za-z0-9_.-]+', '[REDACTED]', value)
                    value = re.sub(r'(?i)(token|password|secret|authorization)([\s\":=]+)[^\s,;]+', r'\1=[REDACTED]', value)
                    value = re.sub(r'[A-Za-z0-9_-]{24,}', '[REDACTED-ID]', value)
                    metadata[field] = value[:300]
        if data is None:
            kinds = re.findall(r'(?m)^([A-Za-z]+(?:Error|Exception)):', result.stderr or '')
            metadata['output'] = 'invalid-json'
            if kinds:
                metadata['exception'] = kinds[-1]
        return 'ai-crew failure ' + json.dumps(metadata, ensure_ascii=True)

    def _subprocess_env(self):
        """The isolated environment every ai-crew call runs in (no ticket passthrough)."""
        profile=os.path.join(os.path.dirname(self.script),'isolated-profile')
        return {**{k:v for k,v in os.environ.items() if k not in ('AI_CREW_TICKET','FEISHU_TOKEN')},
                'PYTHONUTF8':'1', 'USERPROFILE':profile, 'HOME':profile}

    def get(self, path):
        return self.call('mm-get', path, '--scrub')['data']

    def verified_identity(self):
        """Live /users/me read, checked against the bound account.

        A cached ticket can be rotated or swapped behind our back, so the sender is
        judged by the account the credential actually belongs to, never by the
        credential's file name or a cached id."""
        me = self.get('/users/me') or {}
        user_id = str(me.get('id') or '')
        if not user_id:
            raise IdentityMismatch('Identity lookup returned no user id')
        username = str(me.get('username') or '')
        expected = dict(getattr(self, 'identity', None) or {})
        if expected.get('user_id') and str(expected['user_id']) != user_id:
            raise IdentityMismatch('Outbox sender is %s (%s), not the bound account %s'
                                   % (username or '?', user_id, expected['user_id']))
        if expected.get('username') and str(expected['username']) != username:
            raise IdentityMismatch('Outbox sender username drifted: %s != %s'
                                   % (username, expected['username']))
        self._identity, self._username = user_id, username
        return {'user_id': user_id, 'username': username, 'is_bot': me.get('is_bot')}

    def send(self, route, text, key):
        """One notice is one post.

        Oversized text is refused here so the composer has to reduce it: splitting
        one verdict into numbered posts made a single result read as several and
        buried the cut tail in a second message."""
        if getattr(self, 'identity', None):
            self.verified_identity()
        text = str(text or '')
        # The delivery marker and the @mention are appended by _send_one; counting
        # them here is what keeps a "fitting" text from being rejected at the end.
        reserve = len('\n\n[router-delivery:%s]' % str(key)) + (64 if route.get('mention_id') else 0)
        if len(text) + reserve > MAX_POST_CHARS:
            raise ValueError('Notice is %d characters, one post holds %d after the delivery '
                             'marker and mention: compose a summary instead of splitting the result'
                             % (len(text) + reserve, MAX_POST_CHARS))
        return self._send_one(route, text, key)

    def _trusted_recipient(self, route):
        """The @target a registered delivery route authorises, or None.

        Only two operator-owned facts can authorise an @mention: the bound MM user
        id on the route and the registered username for that author. Any drift
        between them stops the call instead of writing a guess."""
        route = route or {}
        if not route.get('mention_id'):
            return None
        user = self.get('/users/' + quote(str(route['mention_id']), safe=''))
        username = str(user.get('username') or '')
        if user.get('id') != route['mention_id'] or not re.fullmatch(r'[a-z0-9._-]+', username):
            raise ValueError('Cannot resolve MM recipient')
        if route.get('dm_user') and username != route['dm_user']:
            raise ValueError('Delivery recipient does not match the bound author')
        if route.get('mention_username') and username != route['mention_username']:
            # The registered mapping is what makes an @target trustworthy; drift
            # between the id and the declared username stops the delivery.
            raise ValueError('Delivery recipient username drifted from the registration')
        return username

    def _read_post(self, post_id):
        """One raw read; an unreadable target is unverified, never 'applied'."""
        try:
            post = self.get('/posts/' + quote(str(post_id), safe=''))
        except Exception:                      # noqa: BLE001 - reported by the caller
            return None
        return post if isinstance(post, dict) else None

    def _verify_update_target(self, post_id, route, marker):
        """Bind the edit to the delivered post before anything is written.

        The verified read is returned: the caller compares the whole normalised
        body against it, so a post that already carries the edit costs no PUT.

        Same post, same bot author, the registered channel/thread, and the marker
        of this very key: a stale id, another account's post or a main-line post
        cannot be overwritten by a late merge outcome."""
        post = self._read_post(post_id)
        if post is None:
            raise RuntimeError('MM update target could not be read')
        if str(post.get('id') or '') != str(post_id):
            raise RuntimeError('MM update target id does not match')
        if post.get('delete_at'):
            raise RuntimeError('MM update target was deleted')
        author = getattr(self, '_identity', None)
        if author and post.get('user_id') != author:
            raise RuntimeError('MM update target was not written by this bot')
        channel = route.get('channel_id')
        if channel and post.get('channel_id') != channel:
            raise RuntimeError('MM update target is outside the delivery channel')
        if route.get('root_id'):
            if (post.get('root_id') or '') != route['root_id']:
                raise RuntimeError('MM update target is outside the bound thread')
        elif post.get('root_id'):
            raise RuntimeError('MM update target is threaded; this delivery is a main-line post')
        if not str(post.get('message') or '').endswith(marker):
            raise RuntimeError('MM update target does not carry this delivery marker')
        return post

    def _send_one(self, route, text, key):
        key = str(key)
        if not re.fullmatch(r'[A-Za-z0-9:_-]+', key):
            raise ValueError('Invalid delivery key')
        if route.get('dm_user') and not route.get('root_id'):
            # Operator alert: plain DM, no thread contract to verify against.
            # Outbox dedup (unique key + sent flag) is the idempotency guard.
            username = str(route['dm_user'])
            if not re.fullmatch(r'[a-z0-9._-]+', username):
                raise ValueError('Cannot resolve MM recipient')
            self.call('say', '--dm', username, text + '\n\n[router-delivery:' + key + ']')
            return {'dm': username}
        if not route.get('channel_id'):
            raise ValueError('Delivery requires an existing channel')
        root = None
        if route.get('root_id'):
            root = self.get('/posts/' + quote(route['root_id'], safe=''))
            if root.get('channel_id') != route['channel_id'] or not isinstance(root.get('create_at'), int):
                raise RuntimeError('Root does not match delivery channel')
        if not getattr(self, '_identity', None):
            self.verified_identity()
        dm_peer = None
        if route.get('dm_user') and route.get('mention_id') == self._identity:
            # The installed ticket belongs to the operator, so --dm <operator> would
            # post into a self-DM. The bound thread is the operator's DM with someone
            # else; address that peer so the result lands in the authorised thread.
            channel = self.get('/channels/' + quote(route['channel_id'], safe=''))
            name = str(channel.get('name') or '')
            peers = [x for x in name.split('__') if x and x != self._identity]
            if (channel.get('id') != route['channel_id'] or channel.get('type') != 'D'
                    or len(peers) != 1):
                raise ValueError('Bound DM thread cannot be resolved')
            user = self.get('/users/' + quote(peers[0], safe=''))
            username = str(user.get('username') or '')
            if user.get('id') != peers[0] or not re.fullmatch(r'[a-z0-9._-]+', username):
                raise ValueError('Cannot resolve MM thread peer')
            dm_peer = username
        elif route.get('dm_user'):
            # A bot identity still addresses the operator directly; only a ticket that
            # belongs to the operator itself can turn that into a self-DM.
            dm_peer = str(route['dm_user'])
        marker = '[router-delivery:' + key + ']'
        def find():
            found = None
            # Threaded deliveries scan the whole thread; main-line verdict
            # broadcasts only need a recent window (fresh posts are the newest).
            since = root['create_at'] if root else int(time.time() * 1000) - 7 * 86400 * 1000
            for posts in pages(self, route['channel_id'], since):
                for p in posts:
                    if root:
                        # The thread's own root post carries the marker of the
                        # key that created it, so a retry after a lost answer
                        # (root posted and bound, sent flag lost) reuses it.
                        same_root = (p.get('root_id') == route['root_id']
                                     or p.get('id') == route['root_id'])
                    else:
                        same_root = not p.get('root_id')
                    if (p.get('user_id') == self._identity and same_root and
                            p.get('message', '').endswith(marker) and not p.get('delete_at')):
                        found = p
            return found
        existing = find()
        if existing:
            return existing
        if route.get('mention_id'):
            username = self._trusted_recipient(route)
            text = '@' + username + ' ' + text.replace('@', '＠')
        args = ['say']
        if dm_peer:
            args += ['--dm', dm_peer, text + '\n\n' + marker]
        else:
            # ai-crew `say` resolves a channel via GET /teams/{id}/channels, which lists
            # public channels only; a private channel's id is not found there. Deliver by
            # channel name (resolved directly by id, which works for private channels).
            target = route['channel_id']
            try:
                target = self.get('/channels/' + quote(route['channel_id'], safe='')).get('name') or target
            except Exception:
                pass
            args += [target, text + '\n\n' + marker]
            if route.get('team'):
                args += ['--team', route['team']]
        if route.get('root_id'):
            # Only question/answer traffic keeps a thread; verdict broadcasts arrive
            # rootless and must land on the channel main timeline to be visible.
            args += ['--root', route['root_id']]
        # A timeout is deliberately propagated: the next attempt scans first.
        self.call(*args)
        delivered = find()
        if not delivered:
            raise RuntimeError('Delivery could not be verified')
        return delivered


    def find_post(self, route, key):
        """The post a delivery key already produced, or None.

        Same rule the sender uses: same bot author, the same thread contract and the
        delivery marker at the very end. It is what recovers the post id of a notice
        that went out before ids were recorded."""
        key=str(key)
        if not route.get('channel_id'):raise ValueError('Delivery requires an existing channel')
        if not getattr(self,'_identity',None):self.verified_identity()
        root=None
        if route.get('root_id'):
            root=self.get('/posts/'+quote(route['root_id'],safe=''))
        marker='[router-delivery:'+key+']'
        since=root['create_at'] if root else int(time.time()*1000)-7*86400*1000
        for posts in pages(self,route['channel_id'],since):
            for p in posts:
                same_root=((p.get('root_id')==route['root_id'] or p.get('id')==route['root_id'])
                           if root else not p.get('root_id'))
                if (p.get('user_id')==self._identity and same_root and
                        str(p.get('message','')).endswith(marker) and not p.get('delete_at')):
                    return p
        return None

    def update_post(self, post_id, text, key, route=None):
        """Rewrite the post this delivery key already produced.

        A late merge outcome is an edit, never a second post, so the target is
        bound first (bot author, registered channel/thread, delivery marker) and
        the @mention comes from the registered route instead of the report text;
        any other '@' in the body is neutralised the same way a fresh notice is.

        Nothing is written blind: the verified target read is compared with the
        whole normalised body first, so a post that already carries this edit is
        reused instead of being PUT a second time. A 200 answer plus "the old
        message still ends with the marker" is not proof the edit was applied, so
        success is decided by reading the whole body back. A timed-out or lost
        answer is read back before anything is decided: an edit that landed counts
        as applied (one PUT in total, restart included) and one that cannot be
        confirmed stays pending — the next attempt reads first, then writes."""
        if getattr(self,'identity',None):self.verified_identity()
        route=dict(route or {})
        marker='[router-delivery:'+str(key)+']'
        # The only @ this edit may carry is the registered author's, so every '@'
        # in the new text is neutralised first (a report can quote anything).
        body=str(text or '').rstrip().replace('@','＠')
        username=self._trusted_recipient(route)
        if username:
            body='@'+username+' '+body
        if not body.endswith(marker):body=body+'\n\n'+marker
        if len(body)>MAX_POST_CHARS:
            raise ValueError('Updated notice is %d characters, one post holds %d'
                             % (len(body),MAX_POST_CHARS))
        current=self._verify_update_target(post_id,route,marker)
        if _same_body(current,body):
            return current                      # already this edit: never a second PUT
        script=os.path.join(os.path.dirname(os.path.abspath(__file__)),'mm_update.py')
        try:
            proc=subprocess.run([sys.executable,'-X','utf8',script,self.script,self.base or '',str(post_id)],
                                input=body,capture_output=True,text=True,encoding='utf-8',timeout=30,
                                env=self._subprocess_env())
        except subprocess.TimeoutExpired:
            # The child may have applied the edit before it was killed, so the read
            # back decides. Only an edit that provably did not land is written again.
            readback=self._read_post(post_id)
            if _same_body(readback,body):
                return readback                 # the write landed; only the answer timed out
            raise UpdateUnconfirmed('MM update timed out before the edit could be read back; '
                                    'it stays pending and the next attempt reads the post first')
        try:
            answer=json.loads(proc.stdout) if not proc.returncode else None
        except (ValueError,TypeError):
            answer=None
        readback=self._read_post(post_id)
        if _same_body(readback,body):
            return readback                     # the write landed even if the answer was lost
        if proc.returncode or not isinstance(answer,dict) or answer.get('http')!=200:
            raise RuntimeError('MM update failed: %s'
                               % json.dumps(answer if isinstance(answer,dict) else {'exit':proc.returncode},
                                            ensure_ascii=False)[:300])
        if readback is None:
            raise RuntimeError('MM update could not be verified: read-back failed')
        raise RuntimeError('MM update was not applied: read-back differs from the intended body')



def ensure_ops_dm_profile(client, username, bot_id):
    """Locate (or create) the bot<->operator DM channel for human decisions.

    Returns {'username','user_id','channel_id'} or None (fail-soft: serving
    code then keeps the legacy thread routing). The first created channel
    doubles as the notice telling the operator where questions will arrive."""
    if not username or not re.fullmatch(r'[a-z0-9._-]+', str(username)):
        return None
    def find_dm(user_id):
        pairs = {user_id, bot_id}
        try:
            rows = client.call('channels').get('channels') or []
        except Exception:
            return None
        for c in rows:
            name = str(c.get('name') or '')
            if '__' in name and set(name.split('__')) == pairs and c.get('id'):
                return c['id']
        return None
    try:
        user = client.get('/users/username/' + quote(str(username), safe=''))
        user_id = user.get('id') if isinstance(user, dict) else None
        if not user_id:
            return None
        channel = find_dm(user_id)
        if not channel:
            client.call('say', '--dm', str(username),
                        'Router 确认通道已建立：评审任务需要人工拍板的问题会发在这里，'
                        '回答格式：/router answer 任务ID 问题ID 你的答案（直接回帖即可）。')
            channel = find_dm(user_id)
        if not channel:
            return None
        return {'username': str(username), 'user_id': user_id, 'channel_id': channel}
    except Exception:
        return None


def pages(client, channel, since=None):
    seen = set()
    before = None
    for _ in range(10000):
        path = '/channels/' + quote(channel, safe='') + '/posts?per_page=100'
        if before:
            path += '&before=' + quote(before, safe='')
        data = client.get(path)
        restricted = data.get('first_inaccessible_post_time', 0)
        if restricted and (since is None or restricted >= since):
            raise RuntimeError('History restriction intersects requested interval')
        order, posts = data.get('order'), data.get('posts')
        if not isinstance(order, list) or not isinstance(posts, dict):
            raise RuntimeError('Incomplete channel history')
        if not order:
            return
        if any(pid not in posts for pid in order) or set(order) & seen:
            raise RuntimeError('Incomplete or repeated history page')
        batch = [posts[pid] for pid in order]
        if any(p.get('channel_id') != channel or not isinstance(p.get('create_at'), int) for p in batch):
            raise RuntimeError('Invalid post channel or timestamp')
        seen.update(order)
        yield batch
        if since is not None and min(p['create_at'] for p in batch) < since:
            return
        before = order[-1]
    raise RuntimeError('History pagination limit reached')


class Poller:
    def __init__(self, client, store, router, channels, allowed_user_ids, bot_id, accept_query=None):
        self.client, self.store, self.router = client, store, router
        self.channels, self.allowed, self.bot_id = list(channels), set(allowed_user_ids), bot_id
        if accept_query is None:
            known={c if isinstance(c,str) else c['channel_id'] for c in self.channels}
            for route in getattr(store,'maintenance_routes',[]):
                if route['channel_id'] not in known:
                    self.channels.append({'channel_id':route['channel_id']});known.add(route['channel_id'])
        self.accept_query = accept_query

    def _accept(self, text, route):
        from .diagnostics import is_diagnostic_query
        if self.accept_query is not None:return self.accept_query(text)
        if is_diagnostic_query(text):return False
        return text == '/router' or text.startswith('/router ') or (route.get('dm_user') and text and not text.startswith('/'))

    def poll(self):
        errors = []
        for channel in self.channels:
            try:
                self._poll_channel(channel)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise RuntimeError('One or more channels failed polling') from errors[0]

    def _thread_reply(self, post, text, route):
        if self.accept_query is not None or not post.get('root_id') or not text or text.startswith('/'):
            return False
        tasks = []
        for task in self.store.tasks():
            target = self.store.question_route(task)
            if target and all(target.get(k) == post.get(k) for k in ('channel_id', 'root_id')):
                tasks.append(task)
        if not tasks:
            return False
        waiting = [t for t in tasks if t['status'] == 'waiting_input']
        if len(waiting) == 1:
            task = waiting[0]
            checkpoint = task['continuation']
            target = self.store.question_route(task)
            if (target.get('source_user_id') == post['user_id']
                    and len(text) <= 4000
                    and post['create_at'] > checkpoint.get('question_created_at', float('inf'))):
                self.store.answer(task['id'], checkpoint['question_id'], text,
                    {**route, 'root_id': post['root_id'], 'source_user_id': post['user_id'],
                     'post_create_at': post['create_at']})
        # A threaded reply to a known task is never implicitly a new task.
        return True

    def _dm_reply(self, post, text, route):
        # Operator DM convenience: with exactly one open question addressed to
        # this respondent, a plain reply answers it. Anything ambiguous falls
        # through to the explicit /router answer contract.
        if not route.get('dm_user') or not text or text.startswith('/'):
            return False
        waiting = []
        for task in self.store.tasks():
            if task['status'] != 'waiting_input':
                continue
            target = self.store.question_route(task) or {}
            if (target.get('dm_user') == route.get('dm_user')
                    and target.get('source_user_id') == post['user_id']):
                waiting.append(task)
        if len(waiting) != 1:
            return False
        task = waiting[0]
        checkpoint = task['continuation']
        if len(text) <= 4000 and post['create_at'] > checkpoint.get('question_created_at', float('inf')):
            self.store.answer(task['id'], checkpoint['question_id'], text,
                {**route, 'root_id': post.get('root_id') or post['id'],
                 'source_user_id': post['user_id'], 'post_create_at': post['create_at']})
        return True

    def _poll_channel(self, channel):
        route = dict(channel) if isinstance(channel, dict) else {'channel_id': channel}
        name = 'mm.cursor:' + route['channel_id']
        cursor = self.store.meta(name)
        fresh = []
        for batch in pages(self.client, route['channel_id'], cursor['time'] if cursor else float('inf')):
            if any(not isinstance(p.get('create_at'), int) for p in batch):
                raise RuntimeError('Missing post timestamp')
            fresh.extend(p for p in batch if cursor is None or p['create_at'] >= cursor['time'])
            if cursor is None or min(p['create_at'] for p in batch) < cursor['time']:
                break
        if cursor is None:
            newest = max((p['create_at'] for p in fresh), default=int(time.time() * 1000))
            self.store.set_meta(name, {'time': newest, 'ids': [p['id'] for p in fresh if p['create_at'] == newest]})
            return
        for p in sorted(fresh, key=lambda p: (p['create_at'], p['id'])):
            if p['create_at'] == cursor['time'] and p['id'] in cursor['ids']:
                continue
            done = 'mm.processed:' + p['id']
            with self.store.transaction():
                if self.store.meta(done):
                    continue
                if (p.get('user_id') == self.bot_id or not p.get('user_id')
                        or p.get('type') or p.get('delete_at') or p.get('edit_at')
                        or p.get('props', {}).get('from_bot')):
                    self.store.set_meta(done, True)
                    continue
                text = p.get('message', '').strip()
                mention = route.get('bot_username')
                words = text.split(maxsplit=1)
                mentioned = self.accept_query is None and mention and words and words[0] == '@' + mention
                if text.startswith('@'):
                    if not mentioned or len(words) != 2:
                        self.store.set_meta(done, True)
                        continue
                    text = words[1].strip()
                    if text.startswith('@'):
                        self.store.set_meta(done, True)
                        continue
                if self._dm_reply(p, text, route):
                    self.store.set_meta(done, True)
                    continue
                if self._thread_reply(p, text, route):
                    self.store.set_meta(done, True)
                    continue
                directed = mentioned and route.get('project_id') and not text.startswith('/')
                if directed:
                    text = '/router run ' + route['project_id'] + ' ' + text
                respondent = False
                if text.startswith('/router answer '):
                    parts = text.split(maxsplit=3)
                    task = self.store.get(parts[2]) if len(parts) > 2 else None
                    target = self.store.question_route(task) if task else None
                    respondent = target and target.get('source_user_id') == p['user_id']
                maintenance = self.accept_query is None and text.startswith('/maint ') and any(
                    c['channel_id']==p['channel_id'] and c['root_id']==p.get('root_id') and p['user_id'] in c['users']
                    for c in getattr(self.store,'maintenance_routes',[]))
                if maintenance or ((p.get('user_id') in self.allowed or respondent) and self._accept(text, route)):
                    reply = {**route, 'root_id': p.get('root_id') or p['id'], 'source_user_id': p['user_id']}
                    if text.startswith('/router answer '):
                        reply['post_create_at'] = p['create_at']
                    if directed or text.startswith(('/router run ', '/router goal ')):
                        reply.update(mention_id=p['user_id'], final_only=True)
                    try:
                        answer = self.router.handle(text, source_key=p['id'], reply_to=reply)
                    except ValueError as exc:
                        self.store.enqueue_notice(reply, str(exc), 'command:' + p['id'])
                    else:
                        silent = directed or text.startswith(('/router run ', '/router goal ', '/router answer ', '/router clarify '))
                        if not silent:
                            self.store.enqueue_notice(reply, answer, 'command:' + p['id'])
                self.store.set_meta(done, True)
        newest = max([cursor['time']] + [p['create_at'] for p in fresh])
        ids = {p['id'] for p in fresh if p['create_at'] == newest}
        if newest == cursor['time']:
            ids.update(cursor['ids'])
        self.store.set_meta(name, {'time': newest, 'ids': sorted(ids)})
