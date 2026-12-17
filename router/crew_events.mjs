// Node >=22, no dependencies. This stream is a wake-up hint, not a durable log.
// Usage: node router/crew_events.mjs /path/to/local-config.json
import { readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';

const officialBase = base => base.protocol === 'https:' && !base.port &&
  ['platform.dc.example.invalid', 'inner-dc.example.invalid'].includes(base.hostname) &&
  base.pathname.replace(/\/$/, '') === '/synapse-os/apps/ai-crew' &&
  !base.username && !base.password && !base.search && !base.hash;

export function startCrewEvents(config, options = {}) {
  const WebSocket = options.WebSocket ?? globalThis.WebSocket;
  const emit = options.emit ?? (record => process.stdout.write(JSON.stringify(record) + '\n'));
  const readCredentials = options.readCredentials ?? (async () => JSON.parse(await readFile(config.credentials_file, 'utf8')));
  const base = new URL(config.base);
  if (!(officialBase(base) || (options.allowLocal === true && ['http:', 'https:'].includes(base.protocol) && ['localhost', '127.0.0.1', '[::1]'].includes(base.hostname))) || base.username || base.password || base.search || base.hash ||
      typeof config.credentials_file !== 'string' || !Array.isArray(config.mm_channel_ids) || !Array.isArray(config.multica_workspaces) ||
      [...config.mm_channel_ids, ...config.multica_workspaces].some(value => typeof value !== 'string' || !value)) throw new Error('invalid_config');
  const channels = new Set(config.mm_channel_ids);
  const subscriptions = [ ...(channels.size ? [{ side: 'mm' }] : []), ...[...new Set(config.multica_workspaces)].map(workspace_slug => ({ side: 'multica', workspace_slug })) ];
  let stopped = false;
  const cleanups = [];
  for (const subscription of subscriptions) {
    let socket, timer, attempts = 0, generation = 0;
    const health = (status, code) => emit({ kind: 'health', ...subscription, status, ...(code ? { code } : {}) });
    const connect = async () => {
      const current = ++generation;
      let ended = false, authenticated = false;
      const failed = code => {
        if (stopped || ended || current !== generation) return;
        ended = true;
        clearTimeout(timer);
        socket?.close();
        health('degraded', code);
        timer = setTimeout(connect, Math.min((options.retryMs ?? 1000) * 2 ** Math.min(attempts++, 6), 60000));
      };
      try {
        const credentials = await readCredentials();
        if (stopped || current !== generation) return;
        const token = credentials.cred?.[subscription.side === 'mm' ? 'mattermost' : 'multica']?.token;
        if (typeof token !== 'string' || !token) return failed('missing_credentials');
        if (token.startsWith('fh_u_') || /\s/.test(token)) return failed('invalid_credentials');
        if (credentials.base) {
          let cachedBase;
          try { cachedBase = new URL(credentials.base); } catch { return failed('invalid_credentials'); }
          if (!officialBase(cachedBase)) return failed('invalid_credentials');
        }
        const url = new URL(config.base.replace(/\/$/, '') + (subscription.side === 'mm' ? '/mattermost/api/v4/websocket' : `/multica/ws?workspace_slug=${encodeURIComponent(subscription.workspace_slug)}`));
        url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
        socket = new WebSocket(url.toString());
        timer = setTimeout(() => failed('auth_timeout'), options.authTimeoutMs ?? 15000);
        socket.addEventListener('open', () => {
          if (ended || stopped) return;
          try {
            socket.send(JSON.stringify(subscription.side === 'mm' ? { seq: 1, action: 'authentication_challenge', data: { token } } : { type: 'auth', payload: { token } }));
          } catch { failed('connection_closed'); }
        });
        socket.addEventListener('message', event => {
          if (ended || stopped) return;
          try {
            const frame = JSON.parse(event.data);
            if (subscription.side === 'mm' && (frame.seq_reply === 1 || frame.event === 'authentication_result')) {
              if ((frame.status ?? frame.data?.status) !== 'OK') return failed('auth_failed');
              authenticated = true;
            } else if (subscription.side === 'multica' && frame.type === 'auth_ack') {
              authenticated = true;
            } else if (frame.type === 'error') return failed('stream_error');
            else {
              if (!authenticated) return;
              if (subscription.side === 'mm' && frame.event === 'posted') {
                const post = typeof frame.data?.post === 'string' ? JSON.parse(frame.data.post) : frame.data?.post;
                if (channels.has(post?.channel_id)) emit({ kind: 'wake', side: 'mm', channel_id: post.channel_id });
              } else if (subscription.side === 'multica' && ['issue:created', 'issue:updated', 'comment:created'].includes(frame.type)) emit({ kind: 'wake', ...subscription });
              return;
            }
            clearTimeout(timer);
            attempts = 0;
            health('connected');
            emit({ kind: 'reconcile', ...subscription });
          } catch { failed('malformed_frame'); }
        });
        socket.addEventListener('error', () => failed('connection_closed'));
        socket.addEventListener('close', () => failed('connection_closed'));
      } catch { failed('connection_failed'); }
    };
    cleanups.push(() => { generation++; clearTimeout(timer); socket?.close(); });
    connect();
  }
  emit({ kind: 'reconcile' });
  const reconcile = setInterval(() => emit({ kind: 'reconcile' }), options.reconcileMs ?? 60000);
  return () => { stopped = true; clearInterval(reconcile); for (const cleanup of cleanups) cleanup(); };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const stop = startCrewEvents(JSON.parse(await readFile(process.argv[2], 'utf8')));
    for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, stop);
    process.stdout.on('error', () => { stop(); process.exitCode = 1; });
  } catch {
    process.stdout.write(JSON.stringify({ kind: 'health', status: 'failed', code: 'invalid_config' }) + '\n');
    process.exitCode = 1;
  }
}
