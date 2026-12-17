"""Durable single-slot executor. The backend is injected only by trusted composition."""
import hashlib
import inspect
import json
import sqlite3
import threading
import time
from dataclasses import asdict
from .execution import BackgroundTasks, ExecutionResult, PolicyError, TaskEnvelope

# From the moment a cancel is received, cleanup must be proven inside this bound;
# a late or unproven proof is a cleanup hold, never a silent success.
CANCEL_CLEANUP_BOUND=10.0

class ContainerRunner:
    def __init__(self, database, backend):
        self.db=sqlite3.connect(database,check_same_thread=False)
        self.db.row_factory=sqlite3.Row
        self.lock=threading.RLock();self.backend=backend
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS diagnostic_holds(id INTEGER PRIMARY KEY CHECK(id=1),detail TEXT NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS executions(id TEXT PRIMARY KEY,envelope TEXT NOT NULL,cid TEXT,state TEXT NOT NULL,started REAL NOT NULL,result TEXT)')
        if 'output' not in [r[1] for r in self.db.execute('PRAGMA table_info(executions)')]:
            self.db.execute('ALTER TABLE executions ADD COLUMN output BLOB')
        self.db.commit()
    def close(self):self.db.close()
    def _row(self,identity):
        row=self.db.execute('SELECT * FROM executions WHERE id=?',(identity,)).fetchone()
        if row is None:raise PolicyError('Unknown execution')
        return row
    def _save(self,identity,**fields):
        allowed={'cid','state','result','output'}
        if not set(fields)<=allowed:raise ValueError('Invalid state update')
        self.db.execute('UPDATE executions SET '+','.join(k+'=?' for k in fields)+' WHERE id=?',(*fields.values(),identity))
        self.db.commit()
    def start(self,envelope,prompt,*,_preparation=False):
        if envelope.kind in ('prepare','checkpoint','delivery') and not _preparation:raise PolicyError('Preparation requires the dedicated RPC')
        with self.lock:
            if hashlib.sha256(prompt.encode()).hexdigest()!=envelope.context_digest:
                raise PolicyError('Context digest mismatch')
            identity=envelope.execution_id
            row=self.db.execute('SELECT * FROM executions WHERE id=?',(identity,)).fetchone()
            if row:return {'execution_id':identity,'container_id':row['cid'],'state':row['state']}
            if self.db.execute('SELECT 1 FROM diagnostic_holds').fetchone():
                raise PolicyError('Diagnostic cleanup unproven; execution held')
            if self.db.execute("SELECT 1 FROM executions WHERE state IN ('starting','running','cleanup_unproven')").fetchone():
                raise PolicyError('Execution slot occupied or cleanup unproven')
            self.db.execute('INSERT INTO executions(id,envelope,cid,state,started,result) VALUES(?,?,NULL,?,?,NULL)',
                            (identity,json.dumps(envelope.to_dict()),'starting',time.time()))
            self.db.commit()
            # Persist intent before create. An uncertain create/start is never retried automatically.
            try:
                proof=self.backend.preflight(envelope)
                if not all(proof.get(k) is True for k in ('rootless','cgroup','quota','network')):
                    raise PolicyError('Execution protection unavailable')
                cid=self.backend.create(envelope,prompt)
                self._save(identity,cid=cid)
                self.backend.start(cid)
                self._save(identity,state='running')
            except Exception:
                # A refusal before create leaves nothing behind: prove absence instead
                # of holding the slot forever, but never claim proof we do not have.
                row=self.db.execute('SELECT cid FROM executions WHERE id=?',(identity,)).fetchone()
                proven=False
                if row and not row['cid']:
                    stop_probe=getattr(self.backend,'stop_probe',None)
                    if stop_probe:
                        try:proven=stop_probe(identity) is True
                        except Exception:proven=False
                if proven:
                    self._complete(identity,ExecutionResult('failed',None,True,True,'Execution was refused before create; absence proven'))
                else:
                    self._save(identity,state='cleanup_unproven')
                raise
            return {'execution_id':identity,'container_id':cid,'state':'running'}
    def prepare(self,project_id,task_id,attempt,head,target,checkpoint=None):
        envelope,prompt=self.backend.preparation(project_id,task_id,attempt,head,target,checkpoint=self.checkpoint_source(checkpoint,project_id,task_id,attempt,head) if checkpoint else None)
        return {**self.start(envelope,prompt,_preparation=True),'workspace':envelope.workspace,'remote':json.loads(prompt)['remote']}
    def events(self,identity,cursor=0):
        with self.lock:
            row=self._row(identity)
            if type(cursor) is not int or cursor<0:raise PolicyError('Invalid event cursor')
            e=TaskEnvelope.from_dict(json.loads(row['envelope']))
            data=row['output'] if row['output'] is not None else (self.backend.logs(row['cid'],e.limits.log_bytes) if row['cid'] else b'')
            if cursor>len(data):raise PolicyError('Output was truncated; recovery requires inspection')
            end=min(len(data),cursor+256*1024)
            while end<len(data) and end>cursor and data[end]&0xc0==0x80:end-=1
            return {'cursor':end,'output':data[cursor:end].decode('utf-8','replace'),'eof':end==len(data)}
    def collect(self,identity,cancelled=False,deadline=None):
        started=time.monotonic()
        if cancelled:
            # One monotonic deadline owns the whole cancel path: lock wait, inspect,
            # logs, stop and the cleanup proof. Checking the clock only after cleanup
            # returned cannot bound it, because three 10s systemctl timeouts would
            # already be spent before the first check could speak.
            deadline=(started+CANCEL_CLEANUP_BOUND if deadline is None
                      else min(float(deadline),started+CANCEL_CLEANUP_BOUND))
            if not self.lock.acquire(timeout=max(0.0,deadline-started)):
                return self._cancel_hold(identity,'cancel_deadline_exceeded:lock-wait',started)
        else:
            self.lock.acquire()
        try:
            return self._collect_locked(identity,cancelled,deadline,started)
        finally:
            self.lock.release()

    def _cancel_hold(self,identity,reason,started):
        """The deadline is spent: persist the hold instead of spending more time."""
        return self._complete(identity,ExecutionResult(
            'cleanup_unproven',None,False,False,reason,
            metrics={'cancel_cleanup_seconds':round(time.monotonic()-started,3)},outcome='cancelled'))

    def _call_backend(self,name,*args,deadline=None):
        """Hand the shared deadline to a backend method that knows how to honour it."""
        method=getattr(self.backend,name)
        try:bounded='deadline' in inspect.signature(method).parameters
        except (TypeError,ValueError):bounded=False
        if bounded and deadline is not None:return method(*args,deadline=deadline)
        return method(*args)

    def _collect_locked(self,identity,cancelled,deadline,started):
        row=self._row(identity)
        def spent():
            return cancelled and deadline is not None and time.monotonic()>=deadline
        def withhold(where):
            return self._cancel_hold(identity,'cancel_deadline_exceeded:'+where,started)
        if row['result']:
            value=json.loads(row['result'])
            # A cleanup-unproven result stays terminal until cleanup itself is
            # re-proven for the same container identity. Nothing is resubmitted.
            if value.get('status')=='cleanup_unproven' and row['cid'] and not cancelled:
                try:clean=self._call_backend('cleanup',row['cid'],deadline=deadline) is True
                except Exception:clean=False
                if clean:
                    value.update(cleanup_confirmed=True)
                    value['status']=value.get('outcome') or 'failed'
                    self._save(identity,state=value['status'],result=json.dumps(value))
            return value
        e=TaskEnvelope.from_dict(json.loads(row['envelope']))
        if spent():return withhold('before-inspect')
        if not row['cid']:
            stop_probe=getattr(self.backend,'stop_probe',None)
            proven=False
            if stop_probe:
                try:proven=self._call_backend('stop_probe',identity,deadline=deadline) is True
                except Exception:proven=False
            if cancelled and not proven and spent():return withhold('identity-probe')
            if proven:
                return self._complete(identity,ExecutionResult('cancelled' if cancelled else 'failed',None,True,True,'Execution identity was never created; absence proven',outcome='cancelled' if cancelled else 'failed'))
            return self._complete(identity,ExecutionResult('cleanup_unproven',None,False,False,'Container identity not confirmed',outcome='cancelled' if cancelled else 'failed'))
        reason='';code=None;background=BackgroundTasks()
        try:
            state=self._call_backend('inspect',row['cid'],deadline=deadline);code=state['exit_code']
            expired=time.time()-row['started']>e.limits.timeout
            if spent():return withhold('inspect')
            try:
                data=self._call_backend('logs',row['cid'],e.limits.log_bytes,deadline=deadline)
                if len(data)>e.limits.log_bytes:raise PolicyError('Output quota exceeded')
            except PolicyError:
                data=b'';reason='output_limit'
            if spent():return withhold('logs')
            if state['running'] and not (cancelled or expired or reason):return None
            if state['running']:self._call_backend('stop',row['cid'],deadline=deadline)
            if spent():return withhold('stop')
            for line in data.splitlines():
                try:event=json.loads(line)
                except ValueError:continue
                if isinstance(event,dict):background.observe(event)
            self._save(identity,output=data)
            clean=self._call_backend('cleanup',row['cid'],deadline=deadline) is True
            if cancelled:
                elapsed=time.monotonic()-started
                metrics_cancel={'cancel_cleanup_seconds':round(elapsed,3)}
                if clean and elapsed>CANCEL_CLEANUP_BOUND:
                    clean=False;reason='cancel_cleanup_timeout'
                elif not clean:
                    reason=reason or 'cleanup_unproven'
            else:
                metrics_cancel={}
            reason=reason or ('cancelled' if cancelled else 'execution_timeout' if expired else 'oom' if state.get('oom') else '')
            outcome=('cancelled' if cancelled else 'timed_out' if expired else
                    'failed' if reason or code!=0 or not background.complete else 'reported_unverified')
            status='cleanup_unproven' if not clean else outcome
            artifacts=self.backend.artifacts(e) if clean and code==0 and not reason and e.kind in ('checkpoint','delivery') else ()
            return self._complete(identity,ExecutionResult(status,code,clean,background.complete,reason,artifacts=artifacts,
                     metrics={'elapsed_seconds':time.time()-row['started'],'output_bytes':len(data),**metrics_cancel},outcome=outcome))
        except Exception as exc:
            self._save(identity,state='cleanup_unproven')
            return self._complete(identity,ExecutionResult('cleanup_unproven',code,False,False,type(exc).__name__))
    def _complete(self,identity,result):
        value=json.loads(json.dumps(asdict(result)))
        self._save(identity,state=result.status,result=json.dumps(value))
        return value
    def cancel(self,identity,deadline=None):return self.collect(identity,cancelled=True,deadline=deadline)
    def reconcile(self):
        """Inspect durable running identities without resubmitting any command."""
        with self.lock:
            ids=[r[0] for r in self.db.execute("SELECT id FROM executions WHERE state IN ('starting','running','cleanup_unproven')")]
            result={i:self.collect(i) for i in ids}
            held=self.db.execute('SELECT detail FROM diagnostic_holds').fetchone()
            if held:result['diagnostic']={'status':'cleanup_unproven','cleanup_confirmed':False,'detail':json.loads(held[0])}
            return result

    def watchdog_tick(self):
        # Independent of Router clients: a disconnected caller cannot extend a lease.
        with self.lock:
            identities=[r[0] for r in self.db.execute("SELECT id FROM executions WHERE state IN ('starting','running')")]
        for identity in identities:self.collect(identity)

    def operation(self,source,action):
        if action not in ('checkpoint','delivery'):raise PolicyError('Unknown fixed operation')
        with self.lock:
            row=self._row(source);receipt=json.loads(row['result'] or '{}')
            if receipt.get('cleanup_confirmed') is not True or receipt.get('background_complete') is not True or receipt.get('status') not in ('succeeded','reported_unverified'):
                raise PolicyError('Fixed operation requires completed, cleaned source execution')
            e=TaskEnvelope.from_dict(json.loads(row['envelope']))
            if e.kind in ('prepare','checkpoint','delivery'):raise PolicyError('Source role cannot export development artifacts')
            if action=='delivery' and e.kind!='development':raise PolicyError('Only development may publish artifacts')
            envelope,prompt=self.backend.operation(e,source,action)
            return self.start(envelope,prompt,_preparation=True)
    def checkpoint_source(self,identity,project,task,attempt,head):
        row=self._row(identity);e=TaskEnvelope.from_dict(json.loads(row['envelope']))
        result=json.loads(row['result'] or '{}')
        if e.kind!='checkpoint' or e.project_id!=project or e.task_id!=task or e.attempt>=attempt or e.head!=head or not result.get('cleanup_confirmed') or not result.get('artifacts'):
            raise PolicyError('Checkpoint identity or cleanup proof mismatch')
        return {'execution_id':identity,'workspace':e.workspace,'manifest':result['artifacts'][0]}
    def artifact(self,identity,name,offset=0):
        row=self._row(identity);result=json.loads(row['result'] or '{}')
        if not result.get('cleanup_confirmed') or result.get('status')!='reported_unverified':raise PolicyError('Artifact unavailable before cleanup')
        e=TaskEnvelope.from_dict(json.loads(row['envelope']))
        return self.backend.read_artifact(e,name,offset)

    def diagnostic(self,project_id):
        from .maintenance_runner import diagnostic_snapshot
        project=self.backend.config['projects'].get(project_id,{})
        if project.get('maintenance') is not True:raise PolicyError('Not a registered maintenance project')
        from .host_diagnostics import HostDiagnostics
        HostDiagnostics(project)  # Validate configuration before recording a subprocess intent.
        detail={'project_id':project_id,'started':time.time()}
        with self.lock:
            if self.db.execute('SELECT 1 FROM diagnostic_holds').fetchone():raise PolicyError('Diagnostic outcome or cleanup unresolved')
            self.db.execute('INSERT INTO diagnostic_holds VALUES(1,?)',(json.dumps(detail),));self.db.commit()
        # Watchdog/cancel remain usable during bounded host reads. Crash leaves durable hold.
        try:result=diagnostic_snapshot(project)
        except Exception as exc:
            detail.update(error=type(exc).__name__,process_group=getattr(exc,'pid',None))
            with self.lock:
                self.db.execute('UPDATE diagnostic_holds SET detail=? WHERE id=1',(json.dumps(detail),));self.db.commit()
            raise
        with self.lock:
            self.db.execute('DELETE FROM diagnostic_holds WHERE id=1');self.db.commit()
        return result
