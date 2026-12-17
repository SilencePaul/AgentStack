"""Event-driven routing and deterministic supervision; no model busy-loop."""
from pathlib import Path
import inspect
import logging
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from .team import TeamWorker
from .runner_rpc import StopRequested
LOG=logging.getLogger(__name__)
# A cancel must be proven cleaned within this bound from the moment the Runner
# received it; anything later keeps the slot blocked instead of pretending.
CANCEL_CLEANUP_BOUND=10.0


def _stop_worker(worker, reason, deadline):
    """Hand the cancel deadline to the worker when its stop() accepts one."""
    try:
        bounded = 'deadline' in inspect.signature(worker.stop).parameters
    except (TypeError, ValueError):
        bounded = False
    if bounded and deadline is not None:
        return worker.stop(reason, deadline=deadline)
    if deadline is not None:
        # A wrapper whose stop() drops the deadline re-arms the Runner's 45s socket
        # wait inside the stop window; say so instead of reporting it as bounded.
        LOG.warning('%s.stop() takes no deadline; the close-out cannot bound it',
                    type(worker).__name__)
    return worker.stop(reason)

class Router:
    def __init__(self,store):self.store=store
    def handle(self,text,source_key=None,reply_to=None):
        pieces=text.strip().split(maxsplit=3)
        if not pieces or pieces[0]!='/router':
            return '请用 /router run 项目ID 目标 派单；/router projects 查看项目；/router status 查看汇总。'
        action=pieces[1] if len(pieces)>1 else 'help'
        if action=='projects':
            return '\n'.join(f"{p['id']}：{p['path']}" for p in self.store.projects()) or '尚未登记项目。请先在本机登记仓库及项目规范。'
        if action=='run':
            if len(pieces)<4 or not pieces[3].strip():raise ValueError('用法：/router run 项目ID 目标')
            t=self.store.submit(pieces[2],pieces[3],source_key,reply_to)
            return f"已记录 {t['id']}，项目 {t['project_id']}，状态 {t['status']}。将按并发限制执行。"
        if action=='answer':
            if len(pieces)<4:raise ValueError('用法：/router answer 任务ID 问题ID 答案')
            answer=pieces[3].split(maxsplit=1)
            if len(answer)!=2:raise ValueError('请提供问题ID和答案')
            self.store.answer(pieces[2],answer[0],answer[1],reply_to)
            return '回答已记录；将核对检查点后从该阶段新建会话继续，不重跑已完成阶段。'
        if action=='status':return self.summary()
        if action in ('pause','resume'):
            self.store.set_meta('paused','1' if action=='pause' else '0')
            return '已暂停新任务调度，运行中任务继续。' if action=='pause' else '已恢复调度；失败或中断的任务不会自动重跑。'
        if action=='resolve':
            if len(pieces)<4:raise ValueError('用法：/router resolve 任务ID 处理说明')
            task=self.store.get(pieces[2])
            if not task or task['status'] not in ('failed','timed_out','interrupted'):raise ValueError('只能记录失败或中断任务的处理说明')
            self.store.set_meta('incident_resolved:'+task['id'],pieces[3])
            self.store.event(task['id'],'incident_resolved',pieces[3])
            return '已记录处理说明，原始失败证据保持不变。'
        if action=='project-resume':
            if len(pieces)<3 or pieces[2] not in {p['id'] for p in self.store.projects()}:raise ValueError('请指定已登记的项目ID')
            self.store.set_meta('project_paused:'+pieces[2],False)
            return '已解除项目调度暂停；失败任务不会自动重跑。'
        if action=='show':
            if len(pieces)<3:raise ValueError('用法：/router show 任务ID')
            t=self.store.get(pieces[2])
            if not t:raise ValueError('找不到该任务')
            if reply_to:return f"项目 {t['project_id']}\n任务 {t['id']}\n状态 {t['status']}\n通过 /diag report {t['id']} 查询脱敏报告和工具报错。"
            return f"{t['id']} / {t['project_id']} / {t['status']}\n目标：{t['goal']}\n{t.get('summary') or '尚无完成报告'}"
        return '/router projects\n/router run 项目ID 目标\n/router status\n/router show 任务ID\n/router pause\n/router resume'
    def summary(self):
        tasks=self.store.tasks()
        beat=self.store.meta('service_heartbeat','stopped')
        try:alive=time.time()-float(beat)<10
        except (TypeError,ValueError):alive=False
        lines=['跨项目汇总（持久化任务记录）', '服务心跳：'+('在线' if alive else '未检测到在线服务'), '通信最近状态：'+str(self.store.meta('transport_health','未配置')), 'Multica：'+str(self.store.meta('multica_health','未配置')), '调度暂停：'+str(self.store.meta('paused','0')=='1')]
        for p in self.store.projects():
            items=[t for t in tasks if t['project_id']==p['id']]
            counts={}
            for t in items:counts[t['status']]=counts.get(t['status'],0)+1
            lines.append(p['id']+(' [项目暂停]' if self.store.meta('project_paused:'+p['id'],False) else '')+'：'+(', '.join(f'{k}={v}' for k,v in counts.items()) or '无任务'))
        with self.store.lock:
            if self.store.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='planning'").fetchone():
                plans=self.store.db.execute('SELECT status,COUNT(*) AS n FROM planning GROUP BY status').fetchall()
                lines.append('目标规划：'+', '.join(str(r[0])+'='+str(r[1]) for r in plans))
            for t in tasks:
                if t['status']=='running':
                    row=self.store.db.execute("SELECT detail FROM events WHERE task_id=? AND kind='role_started' ORDER BY id DESC LIMIT 1",(t['id'],)).fetchone()
                    if row:lines.append(t['project_id']+' 当前阶段：'+str(json.loads(row[0]).get('role','unknown')))
        blocked=0
        with self.store.lock:
            for row in self.store.db.execute("SELECT key,value FROM metadata WHERE key LIKE 'outbox_blocked:%' OR key LIKE 'mc.writeback:%' OR key LIKE 'mc.intents:%'"):
                value=json.loads(row[1])
                if row[0].startswith('outbox_blocked:') and value:blocked+=1
                elif row[0].startswith('mc.writeback:') and value=='rejected':blocked+=1
                elif row[0].startswith('mc.intents:'):blocked+=sum(bool(i.get('rejected')) for i in value.values())
        lines.append('网关拒绝待处理：'+str(blocked))
        attention=[t for t in tasks if t['status'] in ('failed','timed_out','interrupted') and not self.store.meta('incident_resolved:'+t['id'])]
        if attention:
            lines.append('需要处理（不会自动重复执行）：')
            lines += [f"{t['project_id']} / {t['id']}：{t['status']}（详细诊断保存在本机）" for t in attention[-10:][::-1]]
        return '\n'.join(lines)

def reconcile_hold(recovery):
    """Bind a refused startup to the executions reconciliation could not prove.

    The refusal runs before any scheduler exists, so it cannot name a task. A hold
    carrying only a reason can never be lifted by ``release_execution_hold`` (no
    receipt can prove 'something'), which turns one incomplete reconcile into a
    permanently wedged service. The hold therefore names every open execution and
    the first of them as the one its release must be proven against.
    """
    incomplete = {}
    for identity, value in (recovery or {}).items():
        if not isinstance(value, dict) or value.get('cleanup_confirmed') is not True:
            incomplete[identity] = (value or {}).get('status') if isinstance(value, dict) else None
    if not incomplete:
        return None
    return {'reason': 'runner_reconciliation_required',
            'execution_id': sorted(incomplete)[0],
            'executions': incomplete}


def bound_executions(hold):
    """Every execution a persisted hold names, in a stable order.

    A hold that names none can never be released: no receipt can prove 'something'.
    Holds therefore always name what they were created for, and every reader uses
    this one accessor instead of guessing a single field.
    """
    if not isinstance(hold, dict):
        return []
    ids = []
    for value in (hold.get('execution_id'), (hold.get('binding') or {}).get('execution_id')):
        if value:
            ids.append(str(value))
    executions = hold.get('executions')
    if isinstance(executions, dict):
        ids.extend(str(key) for key in executions)
    return list(dict.fromkeys(ids))


PREPARATION_HOLD_REASONS = ('preparation_or_cleanup_unconfirmed', 'preparation_unconfirmed')


def release_preparation_hold(store, backend_root=None):
    """Lift a hold that provably predates any execution resource.

    A hold written while preparation was still running names its task and nothing
    else: that task never reached the Runner, so no execution exists whose cleanup
    could be unproven. The proof is not the hold's shape alone - the Runner's own
    execution envelopes are read: any envelope carrying this task id means an
    execution was materialised and the hold must stand for the normal receipt.
    Unreadable envelopes are never read as "no execution".
    """
    hold = store.meta('execution_hold')
    if not isinstance(hold, dict) or hold.get('reason') not in PREPARATION_HOLD_REASONS:
        return None
    if bound_executions(hold):
        return None
    task_id = hold.get('task_id')
    task = store.get(task_id) if task_id else None
    if not task or task.get('status') != 'failed':
        return None
    if not backend_root:
        return None
    root = Path(backend_root) / 'envelopes'
    if not root.is_dir():
        return None
    for path in root.glob('*.json'):
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        if isinstance(value, dict):
            # The Runner stores one envelope record per execution: the task id lives
            # inside the embedded envelope, not at the record root.
            embedded = value.get('envelope') if isinstance(value.get('envelope'), dict) else {}
            named = {str(value.get('task_id') or ''), str(embedded.get('task_id') or '')}
            if str(task_id) in named:
                return None
    store.event(task_id, 'execution_hold_released', {
        'reason': hold.get('reason'), 'task_id': task_id,
        'basis': ('the hold names no execution, its task is a terminal failure and the '
                  'Runner materialised no execution envelope for it: preparation never '
                  'reached the Runner, so there is no execution resource to reconcile'),
        'operator': 'startup-preparation-proof'})
    store.set_meta('execution_hold', None)
    store.set_meta('execution_hold_release', {
        'task_id': task_id, 'reason': hold.get('reason'),
        'basis': 'preparation hold named no execution and no execution envelope exists'})
    return {'task_id': task_id, 'reason': hold.get('reason')}


def receipt_proves_cleanup(receipt):
    """A cleanup receipt counts only when it proves cleanup for that identity."""
    return (isinstance(receipt, dict) and receipt.get('cleanup_confirmed') is True
            and receipt.get('status') != 'cleanup_unproven')


def receipt_for(runner_client, recovery, identity):
    """Read back one execution's terminal receipt by identity.

    An empty reconcile open set is not evidence about an *older* execution: the
    row may live in another Runner database, or the record may be gone. So the
    receipt is looked up by its own identity, and a missing record stays missing
    instead of being read as 'nothing open, therefore clean'.
    """
    if isinstance(recovery, dict) and identity in recovery:
        return recovery.get(identity), 'reconcile'
    if runner_client is None:
        return None, 'no-client'
    try:
        return runner_client.call('collect', execution_id=identity), 'collect'
    except Exception:
        return None, 'no-record'


def clear_startup_hold(store, runner_client=None, recovery=None):
    """Lift a startup refusal only when every execution it named is proven clean.

    The caller has just run a reconcile, but an empty open set says nothing about
    the executions the hold names: they may belong to another Runner database or
    their rows may be gone. Each bound identity is therefore read back on its own.
    A refusal that names nothing is never lifted silently - that is the wedge a
    later 'nothing open' start would otherwise paper over.
    """
    previous = store.meta('execution_hold')
    if not isinstance(previous, dict) or previous.get('reason') != 'runner_reconciliation_required':
        return {'cleared': False, 'reason': 'no startup hold', 'bound': [], 'unproven': []}
    bound = bound_executions(previous)
    if not bound:
        return {'cleared': False, 'reason': 'hold names no execution',
                'bound': [], 'unproven': []}
    unproven, receipts = [], {}
    for identity in bound:
        receipt, source = receipt_for(runner_client, recovery, identity)
        receipts[identity] = {'source': source, 'status': (receipt or {}).get('status')
                              if isinstance(receipt, dict) else None,
                              'cleanup_confirmed': receipt_proves_cleanup(receipt)}
        if not receipt_proves_cleanup(receipt):
            unproven.append(identity)
    if unproven:
        return {'cleared': False, 'reason': 'bound executions are not proven clean',
                'bound': bound, 'unproven': unproven, 'receipts': receipts}
    store.event(previous.get('task_id') or '', 'execution_hold_released',
                {'reason': previous.get('reason'), 'execution_id': bound[0],
                 'executions': receipts,
                 'basis': 'every bound execution has its own cleanup-confirmed receipt',
                 'operator': 'startup-reconcile'})
    store.set_meta('execution_hold', None)
    return {'cleared': True, 'reason': previous.get('reason'),
            'bound': bound, 'unproven': [], 'receipts': receipts}


def merge_startup_hold(existing, fresh):
    """Union a fresh refusal into the one already persisted.

    A second refused startup only reconciles what *its* Runner can see. Writing
    its refusal over the older one dropped the older executions from the hold, so
    the next clean reconcile for the new work lifted it and let the service begin
    while the old execution had no receipt at all. Bindings are therefore merged:
    older IDs stay (with their last known detail) until each has its own receipt.
    """
    bound = list(dict.fromkeys(bound_executions(existing) + bound_executions(fresh)))
    old = existing.get('executions') if isinstance(existing.get('executions'), dict) else {}
    new = fresh.get('executions') if isinstance(fresh.get('executions'), dict) else {}
    executions = {}
    for identity in bound:
        if identity in new and new[identity] is not None:
            executions[identity] = new[identity]
        elif identity in old:
            executions[identity] = old[identity]
        else:
            executions[identity] = new.get(identity)
    merged = dict(existing)
    merged.update(fresh)
    merged['reason'] = 'runner_reconciliation_required'
    merged['execution_id'] = bound[0]
    merged['executions'] = executions
    carried = [i for i in bound if i in old and i not in new]
    added = [i for i in bound if i in new and i not in old]
    if carried or added:
        merged['merge'] = {'bound': bound, 'carried': carried, 'added': added}
    return merged


def startup_gate(store, runner_client=None, recovery=None, backend_root=None):
    """Decide, before any polling starts, whether business service may begin.

    One function so the whole startup decision is testable without a server:
    a fresh incomplete reconcile is recorded, a task-level cleanup hold is never
    overwritten by that fresh refusal (a later clean start would lift the new
    refusal and leave the older cleanup unproven), a new refusal is merged into
    an older one so no bound execution is dropped, and an existing startup hold
    is only lifted once every execution it names is proven clean.
    """
    existing = store.meta('execution_hold')
    hold = reconcile_hold(recovery)
    if hold:
        if isinstance(existing, dict) and existing.get('reason') == 'cleanup_unproven':
            return {'start': False, 'hold': existing, 'recorded': False,
                    'reason': 'task cleanup hold stands; the previous execution is not proven clean: '
                              + ', '.join(bound_executions(existing))}
        if isinstance(existing, dict) and existing.get('reason') not in (
                None, 'runner_reconciliation_required'):
            return {'start': False, 'hold': existing, 'recorded': False,
                    'reason': 'a hold with reason %r stands; it is not replaced by a fresh refusal: %s'
                              % (existing.get('reason'), ', '.join(bound_executions(existing)))}
        if isinstance(existing, dict) and bound_executions(existing):
            merged = merge_startup_hold(existing, hold)
            store.set_meta('execution_hold', merged)
            return {'start': False, 'hold': merged, 'recorded': True,
                    'merge': merged.get('merge'),
                    'reason': 'runner reconciliation is incomplete: '
                              + ', '.join(bound_executions(merged))}
        store.set_meta('execution_hold', hold)
        return {'start': False, 'hold': hold, 'recorded': True,
                'reason': 'runner reconciliation is incomplete: '
                          + ', '.join(bound_executions(hold))}
    cleared = clear_startup_hold(store, runner_client, recovery)
    if not cleared['cleared'] and store.meta('execution_hold'):
        released = release_preparation_hold(store, backend_root)
        if released:
            return {'start': True, 'hold': None, 'recorded': False, 'clear': cleared,
                    'released': released, 'reason': None}
        return {'start': False, 'hold': store.meta('execution_hold'), 'recorded': False,
                'clear': cleared,
                'reason': 'previous startup hold is not proven clean (%s): %s'
                          % (cleared['reason'],
                             ', '.join(cleared.get('unproven') or cleared.get('bound') or []))}
    return {'start': True, 'hold': None, 'recorded': False, 'clear': cleared, 'reason': None}


def release_execution_hold(store, runner_client, operator='router-cli'):
    """Lift a persisted cleanup hold only with a receipt for *every* bound execution.

    A single proven execution never unlocks a hold that also names a second one:
    the multi-identity case is a recovery shape, not a claim that all of them are
    clean. Missing records, unknown identities and unproven cleanup all keep it.
    """
    hold = store.meta('execution_hold')
    if not hold:
        raise ValueError('No execution hold recorded')
    bound = bound_executions(hold)
    task_id = hold.get('task_id')
    if not bound:
        raise ValueError('Hold has no bound execution; no receipt can prove its cleanup')
    try:
        proof = runner_client.call('reconcile') or {}
    except Exception as exc:
        raise ValueError('Runner reconciliation unavailable; hold stands: '
                         + type(exc).__name__) from exc
    missing, unproven, receipts = [], [], {}
    for identity in bound:
        receipt, source = receipt_for(runner_client, proof, identity)
        proven = receipt_proves_cleanup(receipt)
        receipts[identity] = {'source': source,
                              'status': (receipt or {}).get('status') if isinstance(receipt, dict) else None,
                              'cleanup_confirmed': proven}
        if receipt is None:
            missing.append(identity)
        elif not proven:
            unproven.append(identity)
    if missing:
        raise ValueError('Runner has no record of held execution(s): ' + ', '.join(missing))
    if unproven:
        raise ValueError('Cleanup is not confirmed for held execution(s): ' + ', '.join(unproven))
    store.event(task_id or '', 'execution_hold_released',
                {'execution_id': bound[0], 'executions': receipts,
                 'basis': 'every bound execution has its own cleanup-confirmed receipt',
                 'operator': operator})
    store.set_meta('execution_hold', None)
    store.set_meta('execution_hold_release', {'execution_id': bound[0], 'executions': receipts,
                   'task_id': task_id, 'operator': operator, 'ts': time.time()})
    return {'released': True, 'execution_id': bound[0], 'executions': receipts,
            'status': receipts[bound[0]]['status']}


RECOVERY_LIMIT = 3
RECOVERY_BACKOFF = (30, 120, 300)

# Trusted provenance of an automatically recoverable MR task: only the key the poll
# or webhook ingress writes carries the project/target/iid/head this deployment
# admitted itself. An operator replay named ``hr-<iid>-...`` never matches, so a new
# policy cannot pull history into recovery just because it is still ``failed``.
RECOVERY_SOURCE = re.compile(r'^gitlab-mr:[^:]+:(\d+):([^:]+):(\d+):([0-9a-fA-F]{7,64})$')

# Statuses that mean *this head already got its conclusion*. Derived from the task
# rows on every scan, so "already reviewed" is a fact about provenance rather than a
# guess from the current row's status: a later ``failed`` row for the same head must
# not send the same head back through review. The task's own history is never edited
# and no extra row is written, so a restart re-derives the same answer.
REVIEWED_STATUSES = ('review_blocked', 'reported_unverified', 'finished', 'merged',
                     'succeeded')


def recovery_scope(block, ops=None):
    """The one declared MR scope automatic recovery may act in.

    ``gitlab_poll`` states what this deployment admits today: project, target branch
    and the T0 activation boundary (an MR created before it stays out). The
    ``gitlab_ops`` block is only the fallback for a sibling deployment that runs the
    merge side without the poll block. An incomplete block yields ``None`` - an
    undeclared scope never authorises a scan.
    """
    for source, project, target in ((block, (block or {}).get('project_id'),
                                     (block or {}).get('target_branch')),
                                    (ops, (ops or {}).get('project_id'),
                                     (ops or {}).get('baseline'))):
        if project is None or not target:
            continue
        try:
            project = int(project)
        except (TypeError, ValueError):
            continue
        # Task rows carry CURRENT_TIMESTAMP (UTC, 'YYYY-MM-DD HH:MM:SS') while the
        # configured T0 is ISO-8601 with a 'T'. Normalise before comparing strings.
        after = str((source or {}).get('created_after') or '').strip()[:19].replace('T', ' ')
        return {'project_id': project, 'target': str(target),
                'created_after': after or None,
                'apps': [str(app) for app in ((source or {}).get('apps') or [])]}
    return None


class Recovery:
    """Bounded automatic recovery of *current-scope* MR tasks on the normal chain.

    The service runs it once before polling and every scheduler tick runs it again,
    so recovery needs no operator command and no separate process. Scope comes first:
    a task is admitted only when its ``source_key`` is the key the ingress wrote (the
    deployment's own admission record of project/target/iid/head), that key is inside
    the declared project/target, the task was created after the activation boundary,
    and no newer admitted head supersedes it, and the head itself does not already
    carry a conclusion (the fact is derived from the task rows, so a later ``failed``
    row for a reviewed head is not sent back through review). Historical tasks,
    operator replays and terminal BLOCKED rows are therefore excluded without reading
    the live MR at all, so enabling a policy never pulls history back into recovery.

    Inside the scope a task is eligible only while it is terminal, has attempts left
    and its backoff has elapsed. Queueing goes through ``Store.retry`` - the exact
    entry an operator uses - so a moved head, a closed MR, an unsafe merge intent or
    a live sibling still refuses, and the old attempt's unsent notices are retired
    (a recovery never re-notifies a result the old attempt already delivered).

    A terminal exclusion (MR closed, head moved, retry refused, out of scope) is
    recorded as ``recovery_excluded`` and is *not* paged: there is nothing for the
    operator to repair, and repeating it forever is only spam. An unreadable live MR
    backs off; an unexpected failure pages ``recovery_stopped`` once for diagnosis;
    after ``RECOVERY_LIMIT`` queueings the task is marked exhausted and paged once.
    Attempts and the Runner's own execution count are kept apart, because a retry is
    not a model start.
    """

    def __init__(self, store, mr_reader, backend_root=None, now=None, scope=None):
        self.store = store
        self.mr_reader = mr_reader
        self.backend_root = Path(backend_root) if backend_root else None
        self.now = now or time.time
        self.scope = scope if isinstance(scope, dict) else None

    def _record(self, task_id):
        raw = self.store.meta('recovery:' + task_id)
        return raw if isinstance(raw, dict) else {'attempts': 0, 'next_at': 0}

    def _model_starts(self, task_id):
        """The Runner's own execution count for this task; unreadable is not zero."""
        if not self.backend_root:
            return None
        root = Path(self.backend_root) / 'envelopes'
        if not root.is_dir():
            return None
        count = 0
        for path in root.glob('*.json'):
            try:
                value = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                return None
            embedded = value.get('envelope') if isinstance(value.get('envelope'), dict) else {}
            if str(task_id) in {str(value.get('task_id') or ''), str(embedded.get('task_id') or '')}:
                count += 1
        return count

    def _admitted_heads(self, tasks):
        """Latest head this deployment admitted per MR, read only from task provenance."""
        latest = {}
        for task in tasks:
            match = RECOVERY_SOURCE.match(str(task.get('source_key') or ''))
            if not match:
                continue
            ident = (int(match.group(1)), match.group(2), int(match.group(3)))
            created = str(task.get('created_at') or '')
            previous = latest.get(ident)
            if previous is None or created >= previous[0]:
                latest[ident] = (created, match.group(4))
        return {ident: head for ident, (_, head) in latest.items()}

    def _reviewed_heads(self, tasks):
        """Heads that already carry a conclusion, from the task rows themselves.

        Keyed by (project, target, iid, head) with the head lowercased, because GitLab
        SHAs come back in either case. The latest row wins when several concluded the
        same head; only its status/task/created_at are reported as the reason.
        """
        reviewed = {}
        for task in tasks:
            status = str(task.get('status') or '')
            if status not in REVIEWED_STATUSES:
                continue
            match = RECOVERY_SOURCE.match(str(task.get('source_key') or ''))
            if not match:
                continue
            ident = (int(match.group(1)), match.group(2), int(match.group(3)),
                     match.group(4).lower())
            created = str(task.get('created_at') or '')
            previous = reviewed.get(ident)
            if previous is None or created >= previous['created_at']:
                reviewed[ident] = {'task': task['id'], 'status': status,
                                   'created_at': created}
        return reviewed

    def _scope_refusal(self, task, spec, heads, reviewed=None):
        """Why this task is outside the enabled scope, or None when it is inside."""
        if self.scope is None:
            return 'no MR review scope is declared for automatic recovery'
        key = str(task.get('source_key') or '')
        match = RECOVERY_SOURCE.match(key)
        if not match:
            return ('task source %r is not an ingress-admitted MR event; '
                    'operator replays are never auto-recovered' % (key[:60] or '<empty>'))
        project_id, target, iid, sha = (int(match.group(1)), match.group(2),
                                        int(match.group(3)), match.group(4))
        if project_id != int(self.scope['project_id']) or target != str(self.scope['target']):
            return ('MR %s/%s is outside the enabled scope %s/%s'
                    % (project_id, target, self.scope['project_id'], self.scope['target']))
        if int(spec.get('iid') or 0) != iid or str(spec.get('head') or '').lower() != sha.lower():
            return 'task binding does not match the source event it was created from'
        created = str(task.get('created_at') or '')
        boundary = self.scope.get('created_after')
        if boundary and (not created or created < boundary):
            return 'task was created before the activation boundary %s' % boundary
        newest = heads.get((project_id, target, iid))
        if newest and newest.lower() != sha.lower():
            return ('a newer admitted head %s supersedes this task; '
                    'the old head is not re-reviewed' % newest[:12])
        done = (reviewed or {}).get((project_id, target, iid, sha.lower()))
        if done and str(done.get('task') or '') != str(task.get('id') or ''):
            return ('head %s already carries a conclusion (%s on task %s at %s); '
                    'a reviewed head is not reviewed again'
                    % (sha[:12], done.get('status'), str(done.get('task'))[:8],
                       done.get('created_at')))
        return None

    def candidates(self, now=None, tasks=None, heads=None, reviewed=None):
        now = self.now() if now is None else now
        tasks = self.store.tasks() if tasks is None else tasks
        heads = self._admitted_heads(tasks) if heads is None else heads
        reviewed = self._reviewed_heads(tasks) if reviewed is None else reviewed
        out = []
        for task in tasks:
            if task['status'] not in ('failed', 'timed_out', 'interrupted'):
                continue
            spec = (task.get('project') or {}).get('mr_review') or {}
            if not spec.get('iid') or not spec.get('head'):
                continue
            if self._scope_refusal(task, spec, heads, reviewed):
                continue
            if self.store.meta('recovery_exhausted:' + task['id']):
                continue
            record = self._record(task['id'])
            if int(record.get('attempts') or 0) >= RECOVERY_LIMIT:
                continue
            if float(record.get('next_at') or 0) > now:
                continue
            out.append((task, spec, record))
        return out

    def audit(self, now=None, tasks=None, heads=None, reviewed=None):
        """Record each out-of-scope terminal MR task once, so the exclusion is readable.

        No alert, no status change, no repeat: the record is keyed by task and only
        written when the task has neither an exclusion nor a recovery record, so a
        restart cannot spam the trail and a stricter policy never rewrites history.
        """
        now = self.now() if now is None else now
        tasks = self.store.tasks() if tasks is None else tasks
        heads = self._admitted_heads(tasks) if heads is None else heads
        reviewed = self._reviewed_heads(tasks) if reviewed is None else reviewed
        recorded = []
        for task in tasks:
            if task['status'] not in ('failed', 'timed_out', 'interrupted'):
                continue
            spec = (task.get('project') or {}).get('mr_review') or {}
            if not spec.get('iid') or not spec.get('head'):
                continue
            reason = self._scope_refusal(task, spec, heads, reviewed)
            if not reason:
                continue
            task_id = task['id']
            if self.store.meta('recovery_excluded:' + task_id):
                continue
            if self.store.meta('recovery:' + task_id):
                continue
            record = {'reason': str(reason)[:300], 'at': int(now),
                      'source_key': str(task.get('source_key') or '')[:200],
                      'scope': dict(self.scope or {})}
            self.store.set_meta('recovery_excluded:' + task_id, record)
            self.store.event(task_id, 'recovery_excluded', record)
            recorded.append({'task': task_id, 'action': 'excluded', 'reason': record['reason']})
        return recorded

    def run(self, now=None):
        now = self.now() if now is None else now
        tasks = self.store.tasks()
        heads = self._admitted_heads(tasks)
        reviewed = self._reviewed_heads(tasks)
        out = self.audit(now=now, tasks=tasks, heads=heads, reviewed=reviewed)
        out.extend(self._one(task, spec, record, now)
                   for task, spec, record in self.candidates(now, tasks, heads, reviewed))
        return out

    def _save(self, task_id, record, kind):
        self.store.set_meta('recovery:' + task_id, record)
        self.store.event(task_id, kind, record)

    def _exclude(self, task, record, reason, now):
        """A terminal/out-of-scope refusal: recorded once, never paged, never retried."""
        task_id = task['id']
        record = {**record, 'attempts': RECOVERY_LIMIT, 'next_at': 0,
                  'last_error': str(reason)[:300], 'last_stage': 'excluded',
                  'updated_at': int(now)}
        self._save(task_id, record, 'recovery_excluded')
        return {'task': task_id, 'action': 'excluded', 'reason': str(reason)[:300]}

    def _halt(self, task, record, reason, now):
        """An unexpected failure the operator must look at: stop and page once."""
        task_id = task['id']
        record = {**record, 'attempts': RECOVERY_LIMIT, 'next_at': 0,
                  'last_error': str(reason)[:300], 'last_stage': 'stopped',
                  'updated_at': int(now)}
        self._save(task_id, record, 'recovery_stopped')
        self._alert(task, 'recovery_stopped', reason)
        return {'task': task_id, 'action': 'stopped', 'reason': str(reason)[:300]}

    def _alert(self, task, problem, error):
        try:
            from .admin_alert import _task_context, enqueue
            label = ('hr:%s' % self.scope['project_id']) if self.scope else None
            enqueue(self.store, _task_context(task, label=label), stage='recovery',
                    problem=problem, error=error)
        except Exception:                # noqa: BLE001 - the record above stands
            pass

    def _one(self, task, spec, record, now):
        task_id, attempts = task['id'], int(record.get('attempts') or 0)
        try:
            live = self.mr_reader(int(spec['iid']))
        except Exception as exc:         # transient read failure: back off, never guess
            record = {**record, 'attempts': attempts + 1,
                      'next_at': now + RECOVERY_BACKOFF[min(attempts, len(RECOVERY_BACKOFF) - 1)],
                      'last_error': (type(exc).__name__ + ': ' + str(exc))[:300],
                      'last_stage': 'deferred', 'updated_at': int(now)}
            self._save(task_id, record, 'recovery_deferred')
            return {'task': task_id, 'action': 'deferred', 'reason': record['last_error']}
        if not isinstance(live, dict) or live.get('state') != 'opened':
            state = live.get('state') if isinstance(live, dict) else 'unreadable'
            return self._exclude(task, record,
                                 'live MR is not opened (state=%s); nothing to recover' % state,
                                 now)
        if str(live.get('sha') or '').lower() != str(spec['head']).lower():
            # A moved head is a new dispatch's business; the old head is never re-reviewed.
            return self._exclude(task, record,
                                 'live MR head moved to %s; the old head %s is not re-reviewed'
                                 % (str(live.get('sha') or '')[:12], str(spec['head'])[:12]),
                                 now)
        before = self._model_starts(task_id)
        try:
            self.store.retry(task_id, str(spec['head']), live_mr=live)
        except ValueError as exc:
            # Every refusal Store.retry raises is permanent for this head (stale head,
            # closed MR, unsafe intent, live sibling): no operator repair is involved,
            # so record it once instead of paging the operator forever.
            return self._exclude(task, record, 'retry refused: ' + str(exc), now)
        except Exception as exc:         # noqa: BLE001 - not classified, needs a look
            return self._halt(task, record, type(exc).__name__ + ': ' + str(exc), now)
        after = self._model_starts(task_id)
        record = {'attempts': attempts + 1,
                  'next_at': now + RECOVERY_BACKOFF[min(attempts, len(RECOVERY_BACKOFF) - 1)],
                  'last_error': '', 'last_stage': 'requeued',
                  'model_starts_before': before, 'model_starts_after': after,
                  'updated_at': int(now)}
        self._save(task_id, record, 'recovery_requeued')
        if record['attempts'] >= RECOVERY_LIMIT:
            self.store.set_meta('recovery_exhausted:' + task_id, {
                'attempts': record['attempts'], 'at': int(now), 'head': spec['head']})
            self._alert(task, 'recovery_exhausted',
                        'automatic recovery reached its %d-attempt limit' % RECOVERY_LIMIT)
        return {'task': task_id, 'action': 'requeued', 'attempts': record['attempts']}


class Scheduler:
    def __init__(self,store,command,runtime,limit=None,worker_factory=None,registry=None,dispatch_root=None,recovery=None):
        limit=(1 if worker_factory is None else 2) if limit is None else limit
        if worker_factory is None:limit=min(limit,1)
        if not 1<=limit<=16:raise ValueError('concurrency must be between 1 and 16')
        self.store,self.command,self.runtime,self.limit=store,command,Path(runtime),limit
        self.factory=worker_factory;self.registry=registry;self.workers={}
        self.dispatch_root=dispatch_root;self.recovery=recovery
        self.preparing = {}
        self.pool = ThreadPoolExecutor(max_workers=limit, thread_name_prefix="workspace")
        self.runtime.mkdir(parents=True,exist_ok=True)
    def worker_type(self, task):
        if self.factory is not None:return self.factory
        if task['project'].get('mr_review'):
            from .reviewer import ReviewWorker
            return ReviewWorker
        if task['project'].get('task_kind')=='maintenance':
            from .maintenance_runner import maintenance_worker
            return maintenance_worker
        if task.get('task_kind') in ('maintenance','learning') or task['project'].get('workflow') == 'single':
            from .isolated_worker import IsolatedWorker
            return IsolatedWorker
        from .isolated_team import IsolatedTeam
        return IsolatedTeam

    def _start(self, task):
        worker = None
        try:
            worker = self.worker_type(task)(self.command, task, self.runtime/task['id']/('attempt-'+str(task['attempt'])),
                                  lambda kind, detail: self.store.event(task['id'], kind, detail))
            worker.start()
            self.workers[task['id']] = worker
        except Exception as exc:
            if worker:
                try:worker.stop('start failed')
                except Exception:LOG.exception('Worker cleanup failed for %s', task['id'])
            self.store.finish(task['id'], 'failed', 'Worker start failed: '+type(exc).__name__, [])

    @staticmethod
    def _cancel_receipt(result, elapsed):
        """Decide a cancelled task's outcome from the Runner's cancel receipt.

        Only a receipt that proves cleanup itself, inside the bound measured from
        the cancel request, may report 'cancelled'. Everything else (missing
        receipt, unproven cleanup, a late proof) keeps the persistent cleanup
        hold so the next dispatch cannot start on top of a live unit.
        """
        result = dict(result or {})
        if result.get('cleanup_confirmed') is True and elapsed <= CANCEL_CLEANUP_BOUND:
            return dict(result, status='cancelled', summary='operator cancelled')
        return dict(result, status='cleanup_unproven', cleanup_confirmed=False,
                    summary='Cancellation cleanup unconfirmed within %.0fs (%s)' %
                            (CANCEL_CLEANUP_BOUND, result.get('status') or 'no receipt'))

    def _maybe_queue_merge(self, task_id, worker_result=None):
        """Record (never execute) a merge intent for a merge-eligible review task.

        Decoupled from the review slot: the serialized merge orchestration thread
        advances the intent later, so waiting on a dev pipeline never blocks here."""
        task = self.store.get(task_id)
        if not task:
            return
        spec = (task.get('project') or {}).get('mr_review') or {}
        # The workspace rebuild replaces the derived merge_eligible bit; the durable
        # admission fact is the task-scoped grant, re-checked against the pinned MR.
        from .business_grant import task_grant
        if not spec.get('merge_eligible') and task_grant(task, 'merge_mr') is None:
            return
        from .mr_manager import MRManager
        attempt = task.get('attempt')
        try:
            queued = MRManager(self.store).queue_merge(task, worker_result or {})
        except ValueError as exc:
            self.store.event(task_id, 'merge_admission_rejected', {'reason':str(exc)})
            # The interim notice was parked for exactly this case: admission was
            # refused, so the reader still has to learn the review outcome.
            self.store.release_deferred_notice(task_id, attempt)
            return
        except Exception:
            self.store.release_deferred_notice(task_id, attempt)
            raise
        if queued is None:
            # A validated BLOCKED verdict never merges; its own notice went out
            # from _finish, so any parked status line would be a duplicate.
            self.store.release_deferred_notice(task_id, attempt)
        else:
            self.store.drop_deferred_notice(task_id, attempt)

    def tick(self):
        from .workspaces import prepare
        from .project_registry import PreparationFailure
        for task_id, future in list(self.preparing.items()):
            if not future.done():
                continue
            try:
                project = future.result()
            except PreparationFailure as exc:
                # The Runner may still own an execution: hold strictly until its
                # cleanup is reconciled through the normal evidence, never a SQL edit.
                self.store.finish(task_id, 'failed', 'Workspace preparation failed: ' + str(exc),
                                  exc.evidence)
                if exc.hold:
                    self.store.set_meta('execution_hold', {
                        'reason': 'preparation_or_cleanup_unconfirmed', 'task_id': task_id,
                        'evidence': exc.evidence})
                else:
                    self.store.event(task_id, 'preparation_refused',
                                     {'reason': str(exc), 'hold': False})
            except ValueError as exc:
                # Provably no execution resource was created (policy, binding or
                # readback refusal): the task is a normal failed attempt and the
                # standard retry entry - which demands a live read-only GET - owns
                # recovery. A hold here would block every later dispatch for nothing.
                self.store.finish(task_id, 'failed', 'Workspace preparation failed: ' + str(exc), [])
                self.store.event(task_id, 'preparation_refused',
                                 {'reason': str(exc), 'hold': False, 'recovery': 'retry'})
            except Exception as exc:
                # An unclassified failure is not a proof that nothing was created:
                # the registry types every pre-execution stage explicitly, so what
                # reaches this branch may still own a Runner execution. Hold until
                # the Runner's own records prove otherwise; never release on type.
                self.store.finish(task_id, 'failed', 'Workspace preparation failed: ' + str(exc), [])
                self.store.event(task_id, 'preparation_refused',
                                 {'reason': type(exc).__name__ + ': ' + str(exc),
                                  'hold': True, 'recovery': 'hold'})
                self.store.set_meta('execution_hold', {
                    'reason': 'preparation_or_cleanup_unconfirmed', 'task_id': task_id,
                    'evidence': ['unclassified-preparation-failure']})
            else:
                try:
                    task = self.store.save_workspace(task_id, project)
                    if self.store.meta('cancel:' + task_id):
                        self.store.finish(task_id, 'cancelled', '用户已停止任务。', [])
                    else:
                        self._start(task)
                except Exception as exc:
                    # Handoff happens after preparation: whether the Runner already
                    # owns an execution may be unknown, so the strict hold stands.
                    self.store.finish(task_id, 'failed', 'Workspace handoff failed: ' + str(exc), [])
                    if self.factory is None:
                        self.store.set_meta('execution_hold', {
                            'reason': 'preparation_or_cleanup_unconfirmed', 'task_id': task_id})
            del self.preparing[task_id]
        for task_id,worker in list(self.workers.items()):
            try:
                if self.store.meta('cancel:' + task_id):
                    cancel_started=time.monotonic()
                    # One deadline from the cancel request owns the whole stop: the
                    # Runner gets the same monotonic moment, so no layer can re-arm
                    # its own budget and report a late proof as a clean one.
                    _stop_worker(worker,'operator cancelled',cancel_started+CANCEL_CLEANUP_BOUND)
                    result = getattr(worker,'result',None)
                    if self.factory is not None:
                        # The Runner's own cancel receipt is the only evidence: a
                        # fabricated success would hide an unproven cleanup and let
                        # the next load start on a unit that may still exist.
                        result=self._cancel_receipt(result,time.monotonic()-cancel_started)
                    elif not result:
                        result={'status':'cleanup_unproven','summary':'Cancellation cleanup unconfirmed','cleanup_confirmed':False}
                else:
                    result=worker.poll()
            except StopRequested:
                # A stop arrived while the Runner was answering. shutdown() owns the
                # bounded cancel that can still produce a receipt; starting a second,
                # unbounded stop here is what let the unit be killed before the hold
                # was written. Leave the loop at once and let the close-out run.
                raise
            except Exception as exc:
                _stop_worker(worker,'supervisor error',time.monotonic()+CANCEL_CLEANUP_BOUND)
                result={'status':'failed','summary':'Worker monitor failed: '+type(exc).__name__,'evidence':[]}
            if result is not None:
                if result.get('status')=='cleanup_unproven' or (self.factory is None and result.get('cleanup_confirmed') is not True):
                    task = self.store.get(task_id) or {}
                    self.store.set_meta('execution_hold', {
                        'task_id':task_id,'reason':'cleanup_unproven','status':result.get('status'),
                        'execution_id':result.get('execution_id') or getattr(worker,'session_id',None),
                        'attempt':task.get('attempt'),'evidence':result.get('evidence')})
                if result['status']=='waiting_input':
                    self.store.wait_input(task_id,result['checkpoint'],result.get('evidence'))
                else:
                    if result.get('review_payload'):
                        # Durable trusted verdict: the canonical block (never the prose)
                        # is what later readers and merge admission consume. It is
                        # recorded before finish() so the publisher never races the
                        # handoff event when it reads the structured review facts.
                        self.store.event(task_id,'review_handoff',{'payload':result['review_payload'],
                                                                   'verdict':result.get('verdict')})
                    self.store.finish(task_id,result['status'],result.get('summary',''),result.get('evidence'))
                    if result['status'] in ('succeeded','reported_unverified'):
                        if result.get('delivery'):
                            from .delivery_service import enqueue_delivery
                            try:enqueue_delivery(self.store,self.store.get(task_id),result)
                            except ValueError as exc:self.store.event(task_id,'delivery_admission_rejected',{'reason':str(exc)})
                        self._maybe_queue_merge(task_id, result)
                del self.workers[task_id]
                if self.registry and self.registry.learning:
                    try:self.registry.learning.complete(self.store.get(task_id),result)
                    except Exception as exc:self.store.event(task_id,'learning_rejected',{'reason':type(exc).__name__})
        # A cancel of a queued task is operator control, not dispatch: it is honoured
        # even while dispatch is paused or a hold stands, so nothing has to run first.
        for task in [t for t in self.store.tasks()
                     if t['status']=='queued' and self.store.meta('cancel:'+t['id'])]:
            self.store.finish(task['id'],'cancelled','用户已停止任务。',[])
        if self.recovery is not None:
            # Recovery runs before the dispatch gate on purpose: a hold blocks new
            # dispatch, but a terminal task whose cleanup is proven should still be
            # given its bounded retry through the same path an operator would use.
            try:
                self.recovery.run()
            except Exception as exc:     # never let recovery break supervision
                LOG.warning('Automatic recovery failed (%s)', type(exc).__name__)
        if self.dispatch_root:
            # Stop new work before any claim once the archive or the host is out of
            # room. Existing tasks keep their evidence; nothing is deleted to start.
            from .budget_archive import dispatch_blocked
            blocked=dispatch_blocked(self.dispatch_root)
            if blocked:
                if self.store.meta('dispatch_blocked')!=blocked:
                    self.store.set_meta('dispatch_blocked',blocked)
                return
            if self.store.meta('dispatch_blocked'):
                self.store.set_meta('dispatch_blocked',None)
        if self.store.meta('paused','0')=='1' or self.store.meta('execution_hold'):return
        while len(self.workers) + len(self.preparing) < self.limit:
            task = self.store.claim(self.limit)
            if not task:
                break
            if self.store.meta('cancel:' + task['id']):
                self.store.finish(task['id'], 'cancelled', '用户已停止任务。', [])
            elif self.factory is None:
                if self.registry is None:
                    self.store.finish(task['id'],'failed','Runner project registry required; host execution disabled',[])
                    self.store.set_meta('execution_hold',{'reason':'missing_runner_registry'})
                    return
                self.preparing[task['id']] = self.pool.submit(self.registry.prepare,task)
            elif task['project'].get('workspace_mode', 'shared') != 'shared' and not task['project'].get('source_path'):
                self.store.event(task['id'], 'workspace_preparing', {})
                self.preparing[task['id']] = self.pool.submit(prepare, task, self.runtime.parent)
            else:
                self._start(task)
    def shutdown(self, reason='router shutdown'):
        """Stop dispatch, then close in-flight work through the cancel/cleanup path.

        A stop gets the same bounded window a cancellation does. A worker either
        returns a cleanup-confirmed receipt inside it, or the execution keeps a
        persistent hold: the old code finished every task 'interrupted' no matter
        what the Runner said, which overwrote an unproven cleanup and reported a
        stop that never happened. The receipt decides; the report says which.
        """
        started=time.monotonic()
        report={'reason':reason,'workers':{},'unproven':[],'proven':True}
        for task_id,worker in list(self.workers.items()):
            deadline=started+CANCEL_CLEANUP_BOUND
            try:
                result=_stop_worker(worker,reason,deadline)
            except Exception as exc:
                LOG.exception('Worker cleanup failed for %s',task_id)
                result={'status':'cleanup_unproven','cleanup_confirmed':False,
                        'summary':'worker.stop failed: '+type(exc).__name__}
            task=self.store.get(task_id) or {}
            execution=(result or {}).get('execution_id') or getattr(worker,'session_id',None)
            proven=(isinstance(result,dict) and result.get('cleanup_confirmed') is True
                    and result.get('status')!='cleanup_unproven')
            entry={'execution_id':execution,'status':(result or {}).get('status'),
                   'cleanup_confirmed':proven,
                   'elapsed_seconds':round(time.monotonic()-started,3),
                   'deadline_seconds':CANCEL_CLEANUP_BOUND}
            report['workers'][task_id]=entry
            self.store.event(task_id,'service_stop_worker',entry)
            if proven:
                self.store.finish(task_id,'interrupted',
                                  'Router stopped; the Runner receipt proves the execution was cleaned',[])
            else:
                # Same evidence shape as the cancel path, so one release entry covers both.
                report['proven']=False
                report['unproven'].append(execution or task_id)
                self.store.set_meta('execution_hold',{
                    'task_id':task_id,'reason':'cleanup_unproven',
                    'status':(result or {}).get('status'),'execution_id':execution,
                    'attempt':task.get('attempt'),'bound_by':'service-stop',
                    'evidence':(result or {}).get('evidence')})
                self.store.finish(task_id,'cleanup_unproven',
                                  'Router stop could not prove cleanup within %.0fs; the hold persists'
                                  % CANCEL_CLEANUP_BOUND,[])
        self.workers.clear()
        # Durable before anything that can wait: the receipt above is the evidence a
        # restart reads, so it is written even if the tail is interrupted.
        self.store.set_meta('service_stop_report',report)
        # The tail shares the same stop window. A workspace preparation that is still
        # running is reported as interrupted, never waited for past the deadline, and
        # the pool is abandoned instead of joined: joining an idle pool is free, but a
        # join on a preparation blocked on the network is how the unit got SIGKILLed
        # before it could record why.
        pending=list(self.preparing.items())
        left=max(0.0,started+CANCEL_CLEANUP_BOUND-time.monotonic())
        if pending:
            wait_futures([future for _,future in pending],timeout=left)
        for task_id, future in pending:
            saved=False
            if future.done() and not future.cancelled() and future.exception() is None:
                try:
                    self.store.save_workspace(task_id, future.result());saved=True
                except Exception:
                    LOG.exception('Prepared workspace could not be saved for %s',task_id)
            if not saved:
                future.cancel()
                LOG.warning('Workspace preparation for %s did not finish inside the stop window',task_id)
            self.store.finish(task_id, 'interrupted', 'Router stopped during workspace preparation.', [])
        self.preparing.clear()
        self.pool.shutdown(wait=False, cancel_futures=True)
        return report
