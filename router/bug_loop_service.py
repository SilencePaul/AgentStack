"""Run one persistent bug queue alongside the task scheduler."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from urllib.parse import quote

from .bug_clients import CrewGateway, GitLab
from .bug_loop import BugLoop, GitPublisher
from .bug_table import FeishuTable
from .cli import service_lock
from .diagnostic_reports import redact
from .store import Store
from .workspaces import git


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def preflight(loop, config, router_config):
    """Prove that events, replies, code and issues belong to this installation."""
    loop.check_binding()
    binding = loop.binding
    route = binding['mm']
    identity = loop.crew.identity()
    if (identity['mm']['id'] != config['expected_mm_user_id']
            or identity['mc']['id'] != config['expected_multica_user_id']):
        raise ValueError('Execution credentials do not match configured identity')
    settings = router_config['mm']
    channels = [v['channel_id'] if isinstance(v, dict) else v for v in settings['channels']]
    if settings['bot_id'] != identity['mm']['id'] or route['channel_id'] not in channels:
        raise ValueError('Router must use the execution bot and listen to the question channel')
    thread = loop.crew.request('mattermost', '/posts/' + quote(route['root_id'], safe=''))
    if thread.get('channel_id') != route['channel_id'] or thread.get('root_id') or thread.get('delete_at'):
        raise ValueError('Configure an existing root post in the question channel')
    loop.crew.request('mattermost', '/channels/' + quote(route['channel_id'], safe='')
                      + '/members/' + quote(route['respondent_user_id'], safe=''))
    project = next(p for p in loop.store.projects() if p['id'] == binding['team_id'])
    if binding['source']['provider'] == 'local':
        spaces = loop.crew.request('multica', '/workspaces')
        if not any(w.get('slug') == loop.workspace and w.get('id') == loop.workspace_id for w in spaces):
            raise ValueError('Multica workspace UUID and slug do not match')
        projects = loop.crew.request('multica', '/projects?workspace_slug=' + quote(loop.workspace, safe=''))
        entries = projects.get('projects', []) if isinstance(projects, dict) else projects
        if not any(p.get('id') == binding['multica']['project_id'] for p in entries):
            raise ValueError('The bound Multica project is not visible in the workspace')
    loop.git_remote = loop.publisher.remote(binding)
    branch = binding['gitlab']['target_branch']
    refs = git(project['path'], 'ls-remote', '--exit-code', '--', loop.git_remote, 'refs/heads/' + branch)
    if not refs.endswith('\trefs/heads/' + branch):
        raise ValueError('Cannot read configured target branch using Git SSH')
    for iid in (binding['execution_policy'].get('issue_ids') or []):
        issue = loop.crew.issue(loop.workspace, iid)
        loop.scoped(issue)
        loop.table.record(issue, binding)


@contextmanager
def event_wakes(config, config_path, runtime, binding, store):
    wakes = queue.Queue(maxsize=1)
    stream_config = runtime / 'bug-loop-events.json'
    stream_config.write_text(json.dumps({
        'base': config['base'],
        'credentials_file': str((config_path.parent / config['credentials_file']).resolve()),
        'mm_channel_ids': [binding['mm']['channel_id']],
        'multica_workspaces': [binding['multica']['workspace_slug']],
    }), encoding='utf-8')
    env = dict(os.environ)
    env.pop(config['gitlab_token_env'], None)
    try:
        stream = subprocess.Popen(
            [config.get('node_command', 'node'), str(Path(__file__).with_name('crew_events.mjs')), str(stream_config)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding='utf-8', env=env)
    except OSError:
        print('Event listener unavailable. Checking the queue every 60 seconds.', flush=True)
        yield wakes
        return

    def read():
        for line in stream.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get('kind') == 'health':
                store.set_meta('bug-loop-events:' + event.get('side', 'unknown'), event)
                continue
            if wakes.empty():
                wakes.put_nowait(True)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        yield wakes
    finally:
        stream.terminate()
        try:
            stream.wait(timeout=5)
        except subprocess.TimeoutExpired:
            stream.kill()
            stream.wait()
        reader.join()
        stream.stdout.close()


def progress(store, loop):
    rows = store.db.execute('SELECT key,value FROM metadata WHERE key LIKE ? ORDER BY key',
                            (loop.key + ':%',)).fetchall()
    result = {}
    for key, raw in rows:
        value = json.loads(raw)
        name = key[len(loop.key) + 1:]
        if isinstance(value, dict) and value.get('stage'):
            result[name] = {k: value[k] for k in ('stage', 'task_id', 'mr_url') if k in value}
        elif name.startswith('error:') and value:
            result[name] = value
    return result


def main():
    parser = argparse.ArgumentParser(description='AgentStack bug queue')
    parser.add_argument('--config', default='bug-loop.local.json')
    parser.add_argument('--runtime', default='.runtime')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if args.execute:
        raise RuntimeError('Automatic bug delivery remains paused: isolated publication migration is not accepted')
    config_path = Path(args.config).resolve()
    config = load(config_path)
    binding_path = config_path.parent / config['binding_file']
    binding = load(binding_path)
    runtime = Path(args.runtime).resolve()
    if not (runtime / 'router.sqlite3').is_file():
        raise ValueError('Use the same runtime directory as the registered Router')
    crew = CrewGateway(config['base'], config_path.parent / config['credentials_file'])
    gitlab = GitLab(binding['gitlab']['url'], config['gitlab_token_env'])
    table = FeishuTable(config['feishu_base'], config_path.parent / config['feishu_token_file'])
    router_path = config_path.parent / config.get('router_config', 'config.local.json')
    router_config = load(router_path)
    def verify_config():
        if load(binding_path) != binding or load(config_path) != config or load(router_path) != router_config:
            raise ValueError('Local configuration changed. Restart with the reviewed binding.')

    with service_lock(runtime / 'bug-loop.lock'):
        store = Store(runtime / 'router.sqlite3', common_rules=Path(__file__).with_name('common-rules.md').read_text(encoding='utf-8'))
        try:
            loop = BugLoop(store, binding, crew, gitlab, table, GitPublisher(store, gitlab, runtime))
            loop.verify_config = verify_config
            preflight(loop, config, router_config)
            if not args.execute:
                print('Preflight passed. No remote changes.')
                return
            with event_wakes(config, config_path, runtime, binding, store) as wakes:
                previous = None
                while True:
                    try:
                        loop.tick()
                        health = progress(store, loop)
                        store.set_meta('bug-loop-heartbeat', time.time())
                    except Exception as exc:
                        health = {'error': redact(str(exc))[:1000]}
                    store.set_meta('bug-loop-health', health)
                    if health != previous:
                        print(json.dumps(health, ensure_ascii=False), flush=True)
                        previous = health
                    if args.once:
                        return
                    try:
                        wakes.get(timeout=60)
                    except queue.Empty:
                        pass
        finally:
            store.close()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        raise SystemExit(redact(str(exc))[:1000]) from None
