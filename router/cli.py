"""Local project administration and service entrypoint."""
import argparse
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time
from .model_policy import for_role
from .runner_rpc import StopRequested
from .store import Store
from .service import Router,Scheduler

# 默认入口的 goal 是派工上下文，不是交接契约：协议模板由 sbp9_final 在组装时
# 前置。这里提成常量，让离线回归引用生产默认值，而不是在测试里另抄一份字符串。
DEFAULT_SUBMIT_MR_GOAL = 'Review the explicitly bound HR merge request (read-only)'

@contextmanager
def service_lock(path):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a+b') as f:
        f.seek(0)
        if os.name=='nt':
            import msvcrt
            if path.stat().st_size==0:f.write(b'0');f.flush();f.seek(0)
            try:msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            except OSError:raise RuntimeError('Router service is already running') from None
        else:
            import fcntl
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield

def _register_notice_alert(store,item,task,exc):
    """Record one administrator alert for a failed business notice; never raises."""
    if not (item.get('task_id') and task):return
    from .business_grant import task_grant
    if not task_grant(task,'notify'):return
    try:
        from .admin_alert import enqueue_notice_failure
        enqueue_notice_failure(store,item,task,exc)
    except Exception:pass

def _recovery_authorized(store,item):
    """A one-row, audited operator authorization for a single business notice.

    This is deliberately *not* a business grant: it never enters the task snapshot,
    it never widens the project policy and it names exactly one outbox row. It only
    lets ``deliver_pending`` reach the row an operator authorised by hand.
    """
    try:
        grant=store.meta('notice_recovery:'+str(item.get('dedup_key') or ''))
    except Exception:                    # noqa: BLE001 - no meta means no authorization
        return False
    if not isinstance(grant,dict):return False
    return (grant.get('outbox_id')==item.get('id')
            and str(grant.get('task_id') or '')==str(item.get('task_id') or '')
            and str(grant.get('dedup_key') or '')==str(item.get('dedup_key') or ''))


def _delivery_note(results,item,state,reason=''):
    '''One per-row delivery outcome for a caller that needs more than a failure list.

    The state is one of ``sent``/``blocked``/``failed``/``skipped``; a blocked row
    also carries the text it stored under ``outbox_blocked:<id>``. Returning an
    empty failure list therefore never has to mean "sent".'''
    if results is None:return
    results[str(item.get('dedup_key') or item.get('id'))]={
        'state':state,'reason':str(reason)[:300],'outbox_id':item.get('id')}

def _remember_post(store,item,posted):
    """Persist the remote post id so a correction can rewrite that same message.

    Losing the id never costs a delivery: it only turns a later in-place edit into
    a marker search, and the record is what proves which post already carried this
    delivery key."""
    if not isinstance(posted,dict) or not posted.get('id'):return
    key=str(item.get('dedup_key') or item['id'])
    try:
        store.set_meta('outbox-post:'+key,{'id':str(posted['id']),
                                           'channel_id':posted.get('channel_id'),
                                           'root_id':posted.get('root_id') or '',
                                           'key':key,'recorded_at':int(time.time())})
    except Exception:                    # noqa: BLE001 - the delivery itself already succeeded
        logging.warning('MM post id not recorded',exc_info=True)


def _report_updater(client):
    """The in-place correction pair a late merge outcome needs, when the transport has it."""
    update=getattr(client,'update_post',None);find=getattr(client,'find_post',None)
    if update is None:return None,None
    # The route travels with the edit: the trusted @author and the target
    # post binding come from the delivery record, never from the new text.
    return (lambda post_id,text,key,route=None:update(post_id,text,key,route=route)), find


def _mr_thread_target(store,item,task):
    """(project_id, iid, binding) for an MR notice, else None.

    Only a task pinned to a concrete MR can own a thread: the identity is
    the GitLab project id and the MR iid from the task's own binding, never
    the title, the author or the channel's configured default root. A notice
    queued without a task (batch warnings, operator alerts) keeps its route."""
    spec=((task or {}).get('project') or {}).get('mr_review') or {}
    reply=item.get('reply_to') or {}
    iid=spec.get('iid') or reply.get('mr_iid')
    project_id=spec.get('project_id')
    if not iid or not project_id:return None
    try:iid,project_id=int(iid),int(project_id)
    except (TypeError,ValueError):return None
    return project_id,iid,store.mr_thread(project_id,iid)

# Two delivery loops live in this process: the business outbox loop and the
# report-publication loop, and both drain the same table. The unique key plus the
# sent flag is the idempotency contract, but the flag is only written after the
# post returns, so both loops could pass their pre-send scan and post one verdict
# twice (MR !1936 got two identical notices 40 ms apart). One in-process lock per
# delivery key serialises them; the loser re-reads the row instead of posting.
_delivery_locks={}
_delivery_locks_guard=threading.Lock()

def _delivery_lock(item):
    key=str(item.get('dedup_key') or item.get('id'))
    with _delivery_locks_guard:
        return _delivery_locks.setdefault(key,threading.Lock())

def deliver_pending(store,client,stopping,only=None,results=None,config=None,now=None):
    from .mm import TransportRejected
    from .business_grant import task_grant
    from . import author_mapping as am
    failures=[]
    for item in store.outbox_pending():
        if stopping.is_set():
            _delivery_note(results,item,'skipped','stopping');break
        if only is not None and not only(item):continue
        task=store.get(item['task_id']) if item.get('task_id') else None
        grant=task_grant(task,'notify') if task else None
        route=dict(item['reply_to'])
        hr_mapping=am.needs_mapping(task,grant,route)
        blocked=store.meta('outbox_blocked:'+str(item['id']))
        if blocked and not (hr_mapping and am.is_mapping_block(blocked)):
            _delivery_note(results,item,'blocked',blocked);continue
        if task:
            policy=(task or {}).get('project',{}).get('policy',{})
            registry=getattr(store,'project_registry',None)
            if registry and task:policy=registry.current_policy(task['project_id'])
            if store.meta('harness.state_version')==1 and (policy.get('paused') or 'notify' not in policy.get('actions',[])):
                # Only a task whose own snapshot carries the operator's business grant
                # may notify; every other pending item keeps its existing block.
                if not (task and task_grant(task,'notify')) and not _recovery_authorized(store,item):
                    store.set_meta('outbox_blocked:'+str(item['id']),'Project notify grant missing')
                    _delivery_note(results,item,'blocked','Project notify grant missing');continue
        lock=_delivery_lock(item)
        if not lock.acquire(blocking=False):
            # The other loop is posting exactly this key right now and owns the row:
            # it writes the sent flag, so this loop must not post the same notice again.
            _delivery_note(results,item,'deferred','another delivery loop is posting this key')
            continue
        try:
            fresh=store.outbox_by_key(item.get('dedup_key')) if item.get('dedup_key') else None
            if fresh and fresh.get('sent'):
                _delivery_note(results,item,'already-sent','another delivery loop posted this key')
                continue
            blocked=store.meta('outbox_blocked:'+str(item['id']))
            if blocked and not (hr_mapping and am.is_mapping_block(blocked)):
                _delivery_note(results,item,'blocked',blocked)
                continue
            grant=task_grant(task,'notify') if task else None
            if hr_mapping:
                pending_retry=am.retry_pending(store,item,now)
                if pending_retry:
                    _delivery_note(results,item,'blocked',
                                   blocked or pending_retry.get('last_error') or 'Author mapping retry pending')
                    continue
                resolved=am.resolve(store,client,task,item,route,grant=grant,config=config,now=now)
                if not resolved.get('ok'):
                    reason=am.mark_failure(store,item,task,resolved,now=now)
                    _delivery_note(results,item,'blocked',reason)
                    continue
                mapping=resolved['mapping']
                route=am.build_route(route,mapping,task)
                am.mark_success(store,item,task,route,mapping,now=now)
            elif route.get('unmapped_author') or (grant or {}).get('mapping')=='missing':
                author=(grant or {}).get('author') or route.get('unmapped_author_name') or 'unknown'
                reason=('No verified MM identity registered for author %s; business notice '
                        'suppressed (not posted to business channel) key=%s'
                        % (author,item.get('dedup_key') or item['id']))
                store.set_meta('outbox_blocked:'+str(item['id']),
                               'Author mapping missing; maintenance alert registered, business notice suppressed')
                if task:
                    try:
                        from .admin_alert import enqueue_notice_failure
                        enqueue_notice_failure(store,item,task,reason)
                    except Exception:
                        logging.warning('no-author-mapping alert registration failed',exc_info=True)
                _delivery_note(results,item,'blocked',reason)
                continue
            # One MR, one root post. A bound MR replies inside its own thread; the
            # first delivered result for an unbound MR becomes that thread's root
            # on the channel timeline. The inherited root_id (the app team's
            # default thread) belongs to another MR and is never reused.
            thread=_mr_thread_target(store,item,task)
            new_thread=False
            if thread and route.get('channel_id'):
                project_id,iid,binding=thread
                if binding:
                    route['channel_id']=binding['channel_id']
                    route['root_id']=binding['root_id']
                else:
                    route.pop('root_id',None)
                    new_thread=True
            try:
                posted=client.send(route,item['text'],item.get('dedup_key') or str(item['id']))
                if new_thread and isinstance(posted,dict) and posted.get('id'):
                    # Binding before the sent flag: if the process dies between the
                    # two, the retry reads the binding and reuses the root instead
                    # of starting a second thread.
                    store.bind_mr_thread(project_id,iid,route['channel_id'],posted['id'],
                                         author_id=route.get('mention_id'),
                                         first_key=item.get('dedup_key'))
                store.outbox_sent(item['id'])
                _remember_post(store,item,posted)
                _delivery_note(results,item,'sent')
            except TransportRejected as exc:
                with store.transaction():
                    store.set_meta('outbox_blocked:'+str(item['id']),'HTTP 403 WAF rejected; requires report review')
                    if not str(item.get('dedup_key','')).startswith('delivery-error:'):
                        store.enqueue_notice(item['reply_to'],'一份报告被网关拒绝，原始记录保存在本机，需要检查后处理。','delivery-error:'+str(item['id']))
                _register_notice_alert(store,item,task,exc)
                _delivery_note(results,item,'failed','HTTP 403 WAF rejected')
                failures.append(exc)
            except Exception as exc:
                # The notice stays pending and is retried; the administrator is told once
                # per (MR, problem) instead of the failure only living in a log line.
                _register_notice_alert(store,item,task,exc)
                _delivery_note(results,item,'failed',type(exc).__name__)
                failures.append(exc)
        finally:
            lock.release()
    return failures

def deliver_alerts(store,client,stopping=None):
    from .admin_alert import deliver as _deliver
    return _deliver(store,client,stopping)

class TransportIdentityError(RuntimeError):
    """The sender is not the bound agent account: nothing may be posted."""


IDENTITY_KEY='outbox_identity'


def bind_transport_identity(client,settings,store=None):
    """Fail-closed sender binding: expected account from config, actual from /users/me.

    A missing expectation, an unusable credential, a failed lookup and a personal
    ticket all stop delivery instead of falling back to whatever ticket happens to
    be installed. The verdict is persisted so a blocked sender stays diagnosable
    without reading process memory."""
    expected_id=str(settings.get('expected_user_id') or '').strip()
    expected_name=str(settings.get('expected_username') or '').strip()
    record={'expected_user_id':expected_id,'expected_username':expected_name,
            'at':int(time.time())}
    if not expected_id:
        record.update(state='unbound',
                      detail='outbox_delivery.expected_user_id is not configured')
    else:
        try:
            identity=client.verified_identity()
        except Exception as exc:
            record.update(state=('mismatch' if type(exc).__name__=='IdentityMismatch'
                                 else 'lookup_failed'),detail=str(exc)[:300])
        else:
            record.update(state='verified',user_id=identity['user_id'],
                          username=identity['username'],is_bot=identity.get('is_bot'))
    if store is not None:
        store.set_meta(IDENTITY_KEY,record)
    if record['state']!='verified':
        raise TransportIdentityError('Outbox sender blocked (%s): %s'
                                     % (record['state'],record.get('detail') or ''))
    return record


def transport_client(config):
    """The MM sender used by the manual retry entries (same settings as serve)."""
    from .mm import AiCrew
    settings=config.get('mm') if (config.get('mm') or {}).get('enabled') is True else None
    if settings is None:
        settings=config.get('outbox_delivery') or {}
    script=settings.get('script')
    if not script:raise ValueError('No MM transport configured (mm.script / outbox_delivery.script)')
    client=AiCrew(script,settings.get('base'))
    client.identity={k:str(v) for k,v in (('user_id',settings.get('expected_user_id')),
                                         ('username',settings.get('expected_username'))) if v}
    bind_transport_identity(client,settings)
    return client

def _bind_author_gitlab_reader(store,config,config_path=None):
    """Give the CLI one read-only live-MR reader for automatic HR author mapping."""
    from .gitlab_mr_merge import OpsConfig,GitLabOpsClient,inject_read_token
    block=(config or {}).get('gitlab_ops') or {}
    if block.get('enabled') is not True:return None
    try:
        root=str(Path(config_path).resolve().parent) if config_path else None
        ops=OpsConfig(block,package_root=root)
        inject_read_token(ops)
        client=GitLabOpsClient(ops)
        reader=lambda iid: client.mr(int(iid))
        store.author_gitlab_reader=reader
        return reader
    except Exception as exc:
        logging.warning('Author mapping GitLab reader unavailable (%s)',type(exc).__name__)
        return None


def _runner_backend_root(runtime):
    """The Runner's backend root, for proofs that read the Runner's own records.

    local_isolated lives in the Runner configuration, not in the Router's, so the
    rendered runner configuration next to the runtime is read. A missing file is
    "no proof available" and the hold stands.
    """
    try:
        value = json.loads((Path(runtime) / 'runner.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return (value.get('local_isolated') or {}).get('backend_root')


def serve(store,config,runtime,once=False,config_path=None):
    from .dispatch import PlanningQueue,NaturalRouter
    from .planner import Planner
    stopping=threading.Event();threads=[]
    _report_cfg=((config.get('gitlab_ops') or {}).get('report_comment') or {})
    if _report_cfg.get('enabled') is True:
        # _finish parks the status line for these projects until the MR note exists.
        store.report_comment_projects={int(x) for x in (_report_cfg.get('project_ids') or [2080])}
    # A systemd stop sends SIGTERM and then waits (TimeoutStopSec). Without a handler
    # the process died mid-tick and the in-flight execution was never cancelled: the
    # unit stopped while its sandbox unit, cgroup and helper processes kept running.
    # The handler only asks the main loop to stop; the close-out below does the work.
    stop_requested=threading.Event();previous_handlers={}
    if threading.current_thread() is threading.main_thread():
        def request_stop(signum,frame):
            if stop_requested.is_set():
                logging.warning('Second stop signal %s; close-out keeps its own bound',signum)
                return
            logging.warning('Stop signal %s received; closing out in-flight work',signum)
            stop_requested.set();stopping.set()
            # A tick may be waiting on the Runner with a 45s socket budget; PEP 475
            # resumes that wait after this handler returns, so the flag alone would
            # not be seen before the unit's TimeoutStopSec. Ask the wait to give up.
            from .runner_rpc import request_stop as interrupt_waits
            interrupt_waits()
        for name in ('SIGTERM','SIGINT'):
            signum=getattr(signal,name,None)
            if signum is not None:
                previous_handlers[signum]=signal.signal(signum,request_stop)
    # The same stamped identity that AGENTSTACK_RUNTIME_VERSION reports: after a
    # restart the log line proves which code the process loaded, not which files
    # happen to sit on disk.
    from .runtime_identity import startup_fields
    _build_fields=startup_fields()
    if _build_fields:
        logging.info('Router build=%s source_sha=%s',*_build_fields)
    else:
        logging.warning('Router build identity unavailable; release metadata was not stamped')
    if config.get('harness_release_enabled') is not True:
        raise RuntimeError('Harness release is disabled; migration does not authorize business restart')
    if store.meta('harness.state_version')!=1:
        raise RuntimeError('Versioned state migration required; legacy work must not replay')
    from .project_registry import ProjectRegistry
    from .learning import LearningStore
    from .learning_lifecycle import LearningLifecycle
    learning_store=LearningStore(runtime/'learning.sqlite3')
    registry = ProjectRegistry(config.get('project_registry', {}),LearningLifecycle(learning_store),config_path,store=store)
    store.project_registry=registry
    # Standing policy pauses must block the claim, not surface as a failed task
    # plus a persistent execution_hold after prepare() refuses them.
    from .project_registry import apply_standing_pauses
    apply_standing_pauses(store,registry)
    store.maintenance_routes=config.get('maintenance_routes',[])
    for route in store.maintenance_routes:
        entry=registry.entry(route['project_id'])
        if entry.get('workflow')!='maintenance' or set(entry['policy']['actions'])-{'notify'}:
            raise ValueError('Maintenance project must be isolated from business grants')
    # Reconcile before starting any polling, delivery or model process.
    from .service import startup_gate
    recovery = registry.client.call('reconcile')
    backend_root = ((config.get('local_isolated') or {}).get('backend_root')
                    or _runner_backend_root(runtime))
    gate = startup_gate(store, registry.client, recovery, backend_root=backend_root)
    if not gate['start']:
        # The gate records nothing itself; the reason already says whether a fresh
        # refusal was recorded or a task-level cleanup hold still stands.
        raise RuntimeError(gate['reason'][:1].upper() + gate['reason'][1:])
    with service_lock(runtime/'service.lock'):
        from .runtime_identity import emit_version
        emit_version()
        if config_path is not None:
            from .pilot_setup import apply
            apply(store,config,config_path)
        scheduler=Scheduler(store,config['qoder_command'],runtime/'runs',min(config.get('concurrency',1),1),registry=registry,dispatch_root=config.get('state_root'))
        store.recover();store.set_meta('shutdown','0')
        # Automatic recovery is part of the normal start, not an operator command:
        # the first pass runs here, every later pass runs from Scheduler.tick.
        from .service import Recovery, recovery_scope
        def live_mr(iid):
            return registry._ops_router().client.mr(int(iid))
        store.author_gitlab_reader=live_mr
        # Automatic recovery may only act inside the scope this deployment declares
        # (the MR poll block's project/target/T0). Without one the scan is refused,
        # so a stricter policy can never pull historical tasks back into recovery.
        scope = recovery_scope(config.get('gitlab_poll'), config.get('gitlab_ops'))
        if scope is None:
            logging.warning('Automatic recovery has no declared MR scope; scanning is disabled')
        scheduler.recovery = Recovery(store, live_mr, backend_root=backend_root, scope=scope)
        try:
            scheduler.recovery.run()
        except Exception as exc:
            logging.warning('Startup recovery failed (%s)', type(exc).__name__)
        store.ops_dm=(config.get('mm') or {}).get('ops_dm_user')
        store.workspace_root=str(runtime/'workspaces')
        def reclaiming():
            # Background disk reclamation of terminal-task workspace copies;
            # never touches queued/running/waiting tasks.
            try:store.sweep_workspaces(runtime)
            except Exception as exc:logging.warning('Workspace sweep failed (%s)',type(exc).__name__)
        threading.Thread(target=reclaiming,daemon=True).start()
        queue=PlanningQueue(store);queue.recover()
        from .isolated_planner import PlannerTransport,ContextRequiredPlanner
        planning_project=config.get('planning_project')
        planner=(Planner(config['qoder_command'],runtime,model=config.get('router_model') or for_role('router'),runner=PlannerTransport(registry,planning_project),cancel_event=stopping)
                 if planning_project else ContextRequiredPlanner(stopping))
        def planning():
            while not stopping.is_set():
                try:
                    if not scheduler.workers and not scheduler.preparing and not store.meta('execution_hold'):
                        queue.process_one(planner)
                except Exception as exc:
                    logging.error('Planning loop failed (%s)',type(exc).__name__)
                    store.set_meta('planning_health','error:'+type(exc).__name__)
                stopping.wait(.5)
        def networking():
            from .mm import AiCrew,Poller
            settings=config['mm'];client=AiCrew(settings['script'],settings['base'],cancel_event=stopping)
            router=NaturalRouter(store,queue)
            poller=Poller(client,store,router,settings['channels'],settings['allowed_user_ids'],settings['bot_id'])
            if settings.get('ops_dm_user') and store.ops_dm_profile is None:
                from .mm import ensure_ops_dm_profile
                profile=ensure_ops_dm_profile(client,settings['ops_dm_user'],settings['bot_id'])
                if profile:
                    store.ops_dm_profile=profile
                    poller.channels.append({'channel_id':profile['channel_id'],'dm_user':profile['username']})
                    logging.info('Operator DM question channel ready (%s)',profile['username'])
                else:logging.warning('Operator DM channel unavailable; questions keep thread routing')
            delay=2
            while not stopping.is_set():
                try:
                    identity=client.get('/users/me')
                    if identity.get('id')!=settings['bot_id']:raise RuntimeError('Configured bot identity does not match credentials')
                    failures=[]
                    try:poller.poll()
                    except Exception as exc:failures.append(exc)
                    failures.extend(deliver_pending(store,client,stopping,config=config))
                    # Alerts ride the same transport but a fixed maintenance route, so
                    # they survive a broken business mapping; a send failure only moves
                    # that alert's own retry schedule (no alert about an alert).
                    failures.extend(deliver_alerts(store,client,stopping))
                    if failures:raise failures[0]
                    store.set_meta('transport_health','connected');delay=2
                except Exception as exc:
                    kind=type(exc).__name__
                    if store.meta('transport_health','')!='error:'+kind:logging.warning('MM transport failed (%s): %s',kind,str(exc)[:400])
                    store.set_meta('transport_health','error:'+kind);delay=min(delay*2,60)
                stopping.wait(delay)
        def multica_networking():
            from .mm import AiCrew
            from .multica import MulticaClient,MulticaPoller
            settings=config['multica'];client=MulticaClient(AiCrew(settings['script'],settings['base'],cancel_event=stopping))
            poller=MulticaPoller(client,store,settings['workspace'],settings['project_ids'],report_route=settings.get('report_route'))
            delay=3
            while not stopping.is_set():
                failures=[]
                try:
                    if client.get('/me')['id']!=settings['expected_user_id']:raise RuntimeError('Multica identity mismatch')
                except Exception as exc:
                    store.set_meta('multica_health','identity-error:'+type(exc).__name__);stopping.wait(15);continue
                for operation in (poller.poll,poller.flush_writebacks):
                    if stopping.is_set():break
                    try:operation()
                    except Exception as exc:failures.append(exc)
                if failures:
                    store.set_meta('multica_health','error:'+type(failures[0]).__name__)
                    logging.warning('Multica synchronization failed (%s): %s',type(failures[0]).__name__,str(failures[0].__cause__ or failures[0])[:400]);delay=min(delay*2,60)
                else:store.set_meta('multica_health','connected');delay=3
                stopping.wait(delay)
        listener = None
        poll_cfg = config.get('gitlab_poll') or {}
        poll_active = poll_cfg.get('enabled') is True and poll_cfg.get('ingress_mode') == 'poll'
        if config_path is not None and not poll_active:
            from .gitlab_ingress import start
            try:
                listener = start(store, config_path)
            except Exception as exc:
                logging.error('GitLab MR receiver disabled: %s', exc)
        def gitlab_merge_networking():
            from .gitlab_mr_merge import run_ops, make_defect_updater
            if ops_cfg is None:
                return
            run_ops(store, ops_cfg, stopping, defect=make_defect_updater(ops_cfg))
        def gitlab_poll_networking():
            from .gitlab_poll import networking as _poll_networking
            _poll_networking(store, config, config_path, stopping)
        def outbox_networking():
            # Business notices only: no channel polling, no task intake, no replay of
            # anything queued by an earlier read-only task.
            from .mm import AiCrew
            from .business_grant import task_grant
            settings=config['outbox_delivery']
            client=AiCrew(settings['script'],settings.get('base'),cancel_event=stopping)
            client.identity={k:str(v) for k,v in (('user_id',settings.get('expected_user_id')),
                                                 ('username',settings.get('expected_username'))) if v}
            def business(item):
                task=store.get(item.get('task_id') or '') if item.get('task_id') else None
                return bool(task and task_grant(task,'notify'))
            delay=2
            while not stopping.is_set():
                try:
                    bind_transport_identity(client,settings,store)
                    failures=deliver_pending(store,client,stopping,only=business,config=config)
                    failures.extend(deliver_alerts(store,client,stopping))
                    if failures:raise failures[0]
                    store.set_meta('outbox_health','connected');delay=2
                except Exception as exc:
                    kind=type(exc).__name__
                    if store.meta('outbox_health','')!='error:'+kind:
                        logging.warning('Outbox delivery failed (%s): %s',kind,str(exc)[:300])
                    store.set_meta('outbox_health','error:'+kind);delay=min(delay*2,60)
                stopping.wait(delay)
        ops_cfg = None
        ops_block = config.get('gitlab_ops') or {}
        from .gitlab_mr_merge import OpsConfig, inject_read_token, scrub_write_token
        if ops_block.get('enabled') is True:
            root = str(Path(config_path).resolve().parent) if config_path else None
            try:
                ops_cfg = OpsConfig(ops_block, package_root=root)
                # Least-privilege read ticket for reviewer workers; the write token
                # stays in-process only. Never log the value.
                inject_read_token(ops_cfg)
            except Exception as exc:
                logging.error('GitLab MR merge ops disabled (bad config): %s', exc)
                ops_cfg = None
                scrub_write_token(ops_block.get('write_token_env'))
        else:
            # Feature off: still drop any exported Maintainer ticket from the shared
            # environment so worker subprocesses can never inherit it.
            scrub_write_token(ops_block.get('write_token_env'))
        def publishing():
            from .delivery_service import DeliveryService
            from .bug_clients import GitLab
            settings=config['delivery']
            service=DeliveryService(store,registry,GitLab(settings['gitlab_url'],settings['token_env']),runtime)
            while not stopping.is_set():
                if store.meta('paused','0')!='1':service.tick()
                stopping.wait(5)
        def report_networking():
            # Report first, summary second: the note is the author-accessible entry,
            # and the single MM line only claims what the note read-back proved.
            from . import report_publish
            from .mm import AiCrew
            settings=config['outbox_delivery']
            client=AiCrew(settings['script'],settings.get('base'),cancel_event=stopping)
            client.identity={k:str(v) for k,v in (('user_id',settings.get('expected_user_id')),
                                                 ('username',settings.get('expected_username'))) if v}
            settings_now=report_publish.settings(config);notes=None;delay=5
            while not stopping.is_set():
                if notes is None:
                    try:notes=report_publish.Notes.from_config(settings_now)
                    except Exception as exc:
                        store.set_meta('report_health','config-error:'+type(exc).__name__)
                        stopping.wait(30);continue
                try:
                    bind_transport_identity(client,settings,store)
                    update,find=_report_updater(client)
                    results=report_publish.publish_pending(
                        store,notes,
                        lambda key: deliver_pending(store,client,stopping,
                                                    only=lambda item:(item.get('dedup_key') or '')==key,
                                                    config=config),
                        stopping=stopping,settings_now=settings_now,
                        update=update,find=find)
                    blocked=[r for r in results if r.get('note')=='blocked']
                    store.set_meta('report_health','blocked:'+blocked[0]['problem'] if blocked else 'connected')
                    delay=5
                except Exception as exc:
                    kind=type(exc).__name__
                    if store.meta('report_health','')!='error:'+kind:
                        logging.warning('Report publication failed (%s): %s',kind,str(exc)[:300])
                    store.set_meta('report_health','error:'+kind);delay=min(delay*2,60)
                stopping.wait(delay)
        functions=[planning]
        if config.get('delivery',{}).get('enabled') is True:functions.append(publishing)
        # A disabled transport must not be started at all: it has no script/base to
        # construct its client, and starting it crashed the thread on a KeyError.
        if (config.get('mm') or {}).get('enabled') is True:functions.append(networking)
        if (config.get('multica') or {}).get('enabled') is True:functions.append(multica_networking)
        if (config.get('outbox_delivery') or {}).get('enabled') is True:functions.append(outbox_networking)
        if ops_cfg is not None:functions.append(gitlab_merge_networking)
        if poll_active:functions.append(gitlab_poll_networking)
        if (_report_cfg.get('enabled') is True
                and (config.get('outbox_delivery') or {}).get('enabled') is True):
            functions.append(report_networking)
        for function in functions:
            thread=threading.Thread(target=function,daemon=True,name=function.__name__);thread.start();threads.append(thread)
        try:
            while store.meta('shutdown','0')!='1' and not stop_requested.is_set():
                scheduler.tick();queue.flush_reports();store.set_meta('service_heartbeat',str(time.time()))
                if once:break
                time.sleep(.5)
        except (KeyboardInterrupt,StopRequested):
            # A stop that interrupted a Runner wait is a normal stop, not a crash: the
            # close-out in finally does the work and the unit must exit 0.
            pass
        finally:
            stopping.set()
            if listener is not None:
                listener.stop()
            # Dispatch has stopped with the loop; the in-flight execution is closed
            # through the same cancel/collect path a cancellation uses. The Runner
            # unit is stopped by ops/stop.sh only after this process exits.
            report=scheduler.shutdown('router stop' if stop_requested.is_set() else 'router shutdown')
            # Durable state first, cooperative threads second: they are transport
            # loops, and one blocked on a socket must not keep the unit alive past
            # TimeoutStopSec after the verdict has already been written.
            store.set_meta('service_heartbeat','stopped')
            if not report.get('proven'):
                logging.error('Stop finished with an unproven cleanup: %s',report.get('unproven'))
            join_until=time.monotonic()+2
            for thread in threads:
                thread.join(timeout=max(0.0,join_until-time.monotonic()))
            learning_store.close()
            for signum,handler in previous_handlers.items():
                signal.signal(signum,handler)

def build_parser():
    p=argparse.ArgumentParser(description='Multi-project Qoder Router')
    p.add_argument('--config',default='config.local.json')
    p.add_argument('--runtime',default='.runtime')
    sub=p.add_subparsers(dest='action',required=True)
    a=sub.add_parser('project-add');a.add_argument('id');a.add_argument('path');a.add_argument('--rules');a.add_argument('--context');a.add_argument('--timeout',type=int,default=1800);a.add_argument('--idle-timeout',type=int,default=300)
    a=sub.add_parser('goal');a.add_argument('text')
    a=sub.add_parser('submit');a.add_argument('project');a.add_argument('goal');a.add_argument('--goal-file',action='store_true')
    a=sub.add_parser('project-update');a.add_argument('id');a.add_argument('--rules');a.add_argument('--context');a.add_argument('--agents',help='Directory containing agents.json and role SOUL.md/AGENT.md');a.add_argument('--workspace-mode',dest='workspace_mode',choices=['shared','git','copy'],help='git-isolate for bug-loop/merge teams; must not overlap other project dirs');a.add_argument('--model');a.add_argument('--timeout',type=int);a.add_argument('--idle-timeout',type=int);a.add_argument('--concurrency',type=int)
    a=sub.add_parser('project-remove');a.add_argument('id')
    sub.add_parser('status');sub.add_parser('projects');sub.add_parser('stop')
    a=sub.add_parser('show');a.add_argument('id')
    a=sub.add_parser('verify');a.add_argument('id');a.add_argument('--script',required=True);a.add_argument('--sha256',required=True);a.add_argument('--timeout',type=int,default=600)
    a=sub.add_parser('answer');a.add_argument('id');a.add_argument('question_id');a.add_argument('text')
    a=sub.add_parser('retry');a.add_argument('id');a.add_argument('--sha',required=True,help='Expected current MR head SHA; reject a stale event')
    a=sub.add_parser('submit-mr');a.add_argument('--project',default='hr');a.add_argument('--iid',type=int,required=True);a.add_argument('--head',required=True);a.add_argument('--base',required=True);a.add_argument('--target',default='dev');a.add_argument('--repo',required=True,help='Local clone that already holds the pinned commits');a.add_argument('--staging-root',required=True);a.add_argument('--goal',default=DEFAULT_SUBMIT_MR_GOAL);a.add_argument('--source-key');a.add_argument('--policy-version');a.add_argument('--skill-version');a.add_argument('--authorization',help='Operator business grant for exactly this MR (readback-bound JSON)')
    a.add_argument('--title',help='MR title read back from GitLab; carried verbatim into the snapshot and the notice')
    a.add_argument('--mr-url',dest='mr_url',help='MR web_url read back from GitLab; carried verbatim into the notice')
    a=sub.add_parser('serve');a.add_argument('--once',action='store_true')
    a=sub.add_parser('alerts');a.add_argument('--status');a.add_argument('--limit',type=int,default=50);a.add_argument('--text',action='store_true')
    sub.add_parser('alerts-flush')
    a=sub.add_parser('notices-flush');a.add_argument('--key',help='Exact dedup_key of the single unsent notice to retry; wildcards are refused')
    a=sub.add_parser('report-publish');a.add_argument('--task',action='append',default=[]);a.add_argument('--banner');a.add_argument('--dry-run',action='store_true')
    a=sub.add_parser('notices-recover');a.add_argument('--task',required=True,help='Task id the notice belongs to (cross-checked, never inferred)');a.add_argument('--key',required=True,help='Exact dedup_key of that single unsent notice');a.add_argument('--reason',required=True,help='Why this one row is authorised now; stored with the grant');a.add_argument('--operator',default=os.environ.get('USER') or 'operator')
    return p

def main():
    args=build_parser().parse_args();runtime=Path(args.runtime).resolve();runtime.mkdir(parents=True,exist_ok=True)
    rules=Path(__file__).with_name('common-rules.md').read_text(encoding='utf-8')
    store=Store(runtime/'router.sqlite3',common_rules=rules)
    router=Router(store)
    try:
        if args.action=='verify':
            from .business import verify
            receipt=verify(store.get(args.id),args.script,args.sha256,args.timeout)
            store.event(args.id,'business_verification',receipt)
            print(json.dumps(receipt,ensure_ascii=False,indent=2))
            if not receipt['passed']:raise SystemExit(1)
        elif args.action=='answer':
            task=store.get(args.id)
            if not task:raise ValueError('Unknown task')
            store.answer(args.id,args.question_id,args.text,store.question_route(task))
            print('Answer saved by local operator; checkpoint will be validated before continuation.')
        elif args.action=='retry':
            task=store.get(args.id)
            if not task:raise ValueError('Unknown task')
            spec=(task.get('project') or {}).get('mr_review') or {}
            if not spec.get('iid'):raise ValueError('Retry is limited to MR review tasks')
            config_path=Path(args.config)
            if not config_path.is_absolute():config_path=Path.cwd()/config_path
            if not config_path.exists():raise ValueError('Config file not found: '+str(config_path))
            config=json.loads(config_path.read_text(encoding='utf-8'))
            ops_block=config.get('gitlab_ops') or {}
            if ops_block.get('enabled') is not True:raise ValueError('gitlab_ops is not enabled; cannot verify live MR')
            from .gitlab_mr_merge import OpsConfig,GitLabOpsClient,inject_read_token
            ops=OpsConfig(ops_block,package_root=str(config_path.resolve().parent))
            inject_read_token(ops)
            # Read-only live GET: the retry must target the MR's current state.
            live=GitLabOpsClient(ops).mr(spec['iid'])
            task=store.retry(args.id,args.sha,live_mr=live)
            print('Retry queued for same SHA:',(task['project'].get('mr_review') or {}).get('head'))
        elif args.action=='project-add':
            store.add_project(args.id,str(Path(args.path).resolve()),rules=Path(args.rules).read_text(encoding='utf-8') if args.rules else '',context=Path(args.context).read_text(encoding='utf-8') if args.context else '',timeout=args.timeout,idle_timeout=args.idle_timeout)
            print('Project registered:',args.id)
        elif args.action=='project-update':
            from .profiles import load_profiles
            store.update_project(args.id,rules=Path(args.rules).read_text(encoding='utf-8') if args.rules else None,context=Path(args.context).read_text(encoding='utf-8') if args.context else None,agent_profiles=load_profiles(args.agents) if args.agents else None,workspace_mode=args.workspace_mode,model=args.model,timeout=args.timeout,idle_timeout=args.idle_timeout,concurrency=args.concurrency)
            print('Project updated; existing task snapshots unchanged.')
        elif args.action=='project-remove':
            store.remove_project(args.id)
            print('Project removed:',args.id,'(historical task snapshots retained)')
        elif args.action=='goal':
            from .dispatch import PlanningQueue,NaturalRouter
            print(NaturalRouter(store,PlanningQueue(store)).handle(args.text))
        elif args.action=='submit':
            goal=Path(args.goal).read_text(encoding='utf-8') if args.goal_file else args.goal
            print(router.handle('/router run '+args.project+' '+goal))
        elif args.action in ('status','projects'):print(router.handle('/router '+args.action))
        elif args.action=='show':print(router.handle('/router show '+args.id))
        elif args.action=='stop':store.set_meta('shutdown','1');print('Shutdown requested; active work will be marked interrupted.')
        elif args.action=='submit-mr':
            from .explicit_task import submit as submit_mr
            config=json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
            from .project_registry import ProjectRegistry
            from .learning import LearningStore
            from .learning_lifecycle import LearningLifecycle
            registry=ProjectRegistry(config.get('project_registry',{}),LearningLifecycle(LearningStore(runtime/'learning.sqlite3')),args.config,store=store)
            store.project_registry=registry
            entry=registry.entry(args.project)
            entry['common_rules']=registry.data.get('common_rules','')
            authorization=None
            if args.authorization:
                authorization=json.loads(Path(args.authorization).read_text(encoding='utf-8-sig'))
            task=submit_mr(store,{'project_id':2080,'iid':args.iid,'head':args.head,'base':args.base,
                                  'target':args.target,'policy_version':args.policy_version,
                                  'skill_version':args.skill_version,
                                  'title':args.title,'web_url':args.mr_url},
                           args.goal,repo=args.repo,staging_root=args.staging_root,entry=entry,
                           project_id=args.project,source_key=args.source_key,
                           authorization=authorization)
            print(json.dumps({'task':task['id'],'status':task['status'],'mr_review':task['project']['mr_review'],
                              'changed_paths':task['project'].get('changed_paths') or
                              json.loads(Path(task['project']['staged_checkout']['evidence']).read_text())['changed_paths']},indent=1,sort_keys=True))
        elif args.action=='report-publish':
            from . import report_publish
            config=json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
            settings_now=report_publish.settings(config)
            if settings_now.get('enabled') is not True:
                raise ValueError('gitlab_ops.report_comment is not enabled')
            store.report_comment_projects=set(settings_now['project_ids'])
            notes=report_publish.Notes.from_config(settings_now)
            client=transport_client(config)
            bind_transport_identity(client,config['outbox_delivery'],store)
            _bind_author_gitlab_reader(store,config,Path(args.config))
            deliver=None if args.dry_run else (lambda key: deliver_pending(
                store,client,threading.Event(),
                only=lambda item:(item.get('dedup_key') or '')==key,
                config=config))
            update,find=_report_updater(client)
            results=report_publish.publish_pending(
                store,notes,deliver,task_ids=set(args.task) or None,banner=args.banner,
                settings_now=settings_now,dry_run=args.dry_run,update=update,find=find)
            print(json.dumps(results,ensure_ascii=False,indent=1))
        elif args.action=='alerts':
            rows=store.admin_alerts(args.status or None)[:args.limit]
            fields=('id','topic','task_id','mr_iid','stage','problem','occurrences','attempts',
                    'status','last_error','next_attempt_at','sent_at')
            output=[{k:row.get(k) for k in fields} for row in rows]
            if args.text:
                from .admin_alert import render
                for entry,row in zip(output,rows):entry['text']=render(row,store)
            print(json.dumps(output,ensure_ascii=False,indent=1))
        elif args.action=='alerts-flush':
            config=json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
            client=transport_client(config)
            failures=deliver_alerts(store,client)
            pending=[{'topic':row['topic'],'attempts':row['attempts'],
                      'next_attempt_at':row['next_attempt_at'],'last_error':row['last_error']}
                     for row in store.pending_admin_alerts()]
            print(json.dumps({'failed':len(failures),'pending':pending},ensure_ascii=False,indent=1))
            if failures:raise SystemExit(1)
        elif args.action=='notices-flush':
            key=(args.key or '').strip()
            # Substring or empty keys replayed unrelated notices (an empty key meant
            # "every pending row"). Recovery must name the one row the alert is about.
            if not key:raise ValueError('notices-flush requires --key (the exact dedup_key of one pending notice); refusing to replay every pending notice')
            matching=[row for row in store.outbox_pending() if str(row.get('dedup_key') or '')==key]
            if not matching:raise ValueError('No pending notice with dedup_key=%s; refusing to guess a target (already sent, or a different key)' % key)
            config_path=Path(args.config)
            if not config_path.is_absolute():config_path=Path.cwd()/config_path
            if not config_path.exists():raise ValueError('Config file not found: '+str(config_path))
            config=json.loads(config_path.read_text(encoding='utf-8-sig'))
            client=transport_client(config)
            _bind_author_gitlab_reader(store,config,config_path)
            def only(item):return str(item.get('dedup_key') or '')==key
            fails=deliver_pending(store,client,threading.Event(),only=only,config=config)
            pending=[row.get('dedup_key') or str(row.get('id')) for row in store.outbox_pending() if only(row)]
            print(json.dumps({'failed':len(fails),'pending':pending},ensure_ascii=False,indent=1))
            if fails:raise SystemExit(1)
        elif args.action=='notices-recover':
            # Recovery of one business notice the current policy would leave blocked:
            # name the exact task and the exact dedup_key, read back what is really
            # there, and never rebuild a grant for any other row.
            key=(args.key or '').strip();task_id=(args.task or '').strip()
            if not key or not task_id:
                raise ValueError('notices-recover requires --task and --key (one exact row)')
            row=store.outbox_by_key(key)
            if row is None:
                raise ValueError('No outbox row with dedup_key=%s; refusing to invent one' % key)
            if str(row.get('task_id') or '')!=task_id:
                raise ValueError('dedup_key=%s belongs to task %s, not %s'
                                 % (key,row.get('task_id'),task_id))
            task=store.get(task_id)
            spec=((task or {}).get('project') or {}).get('mr_review') or {}
            if not task or not spec.get('iid') or not spec.get('head'):
                raise ValueError('Task %s is not an MR review task; no notice recovery' % task_id)
            readback={'task':task_id,'dedup_key':key,'outbox_id':row['id'],
                      'sent':int(row.get('sent') or 0),'iid':spec['iid'],'head':spec['head'],
                      'title':spec.get('mr_title') or '','web_url':spec.get('web_url') or ''}
            if readback['sent']:
                # Already delivered: acceptance is a readback, never a second send.
                print(json.dumps({'already_sent':True,'readback':readback},ensure_ascii=False,indent=1))
                return
            config_path=Path(args.config)
            if not config_path.is_absolute():config_path=Path.cwd()/config_path
            if not config_path.exists():raise ValueError('Config file not found: '+str(config_path))
            config=json.loads(config_path.read_text(encoding='utf-8-sig'))
            client=transport_client(config)
            _bind_author_gitlab_reader(store,config,config_path)
            grant={'version':1,'outbox_id':row['id'],'task_id':task_id,'dedup_key':key,
                   'iid':spec['iid'],'head':spec['head'],'operator':args.operator,
                   'reason':args.reason,'authorized_at':time.strftime('%Y-%m-%dT%H:%M:%S')}
            with store.transaction():
                store.set_meta('notice_recovery:'+key,grant)
                store.set_meta('outbox_blocked:'+str(row['id']),None)
                store.event(task_id,'notice_recovery_authorized',grant)
            def only(item):return str(item.get('dedup_key') or '')==key
            fails=deliver_pending(store,client,threading.Event(),only=only,config=config)
            after=store.outbox_by_key(key) or {}
            delivered=bool(after.get('sent'))
            store.event(task_id,'notice_recovered',
                        {'dedup_key':key,'outbox_id':row['id'],'delivered':delivered,
                         'failed':len(fails),'operator':grant['operator'],'reason':grant['reason'],
                         'error':str(fails[0])[:300] if fails else ''})
            print(json.dumps({'already_sent':False,'readback':readback,'delivered':delivered,
                              'failed':len(fails),'pending':[] if delivered else [key],
                              'error':str(fails[0])[:300] if fails else ''},
                             ensure_ascii=False,indent=1))
            if fails:raise SystemExit(1)
        elif args.action=='serve':
            config=json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
            logging.basicConfig(filename=runtime/'service.log',level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
            serve(store,config,runtime,args.once,args.config)
    finally:
        if hasattr(store,'close'):store.close()
if __name__=='__main__':main()
