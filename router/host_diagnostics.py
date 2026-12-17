"""Fixed read-only host queries. Never accepts a command, path or unit from a model."""
import json
import os
import re
import selectors
import signal
import subprocess
import time
from .diagnostic_reports import redact
from .execution import PolicyError
from .runtime_identity import valid_identity

PROPERTIES=('Id','LoadState','ActiveState','SubState','MainPID','InvocationID','Result','ExecMainStatus','NRestarts')
FIELDS=('MESSAGE','__REALTIME_TIMESTAMP','_PID','_SYSTEMD_UNIT','_SYSTEMD_USER_UNIT','_SYSTEMD_INVOCATION_ID','_UID')
PREFIX='AGENTSTACK_RUNTIME_VERSION '

class QueryError(ValueError):
    def __init__(self,reason,*,pid=None):
        super().__init__(reason);self.pid=pid

def bounded_run(argv,*,timeout=2,limit=65536):
    env={'PATH':'/usr/bin:/bin','LANG':'C','LC_ALL':'C','SYSTEMD_PAGER':'cat','SYSTEMD_COLORS':'0',
         'XDG_RUNTIME_DIR':'/run/user/'+str(os.getuid()),
         'DBUS_SESSION_BUS_ADDRESS':'unix:path=/run/user/'+str(os.getuid())+'/bus'}
    process=subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                             env=env,start_new_session=True)
    data=bytearray();deadline=time.monotonic()+timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout,selectors.EVENT_READ)
            while selector.get_map():
                remaining=deadline-time.monotonic()
                if remaining<=0:raise QueryError('timeout')
                for key,_ in selector.select(min(remaining,.1)):
                    chunk=os.read(key.fd,min(8192,limit+1-len(data)))
                    if not chunk:selector.unregister(key.fileobj);continue
                    data.extend(chunk)
                    if len(data)>limit:raise QueryError('output_limit')
        try:code=process.wait(timeout=max(.001,deadline-time.monotonic()))
        except subprocess.TimeoutExpired:raise QueryError('timeout') from None
        if code:raise QueryError('command_unavailable')
        return bytes(data)
    finally:
        # A completed leader does not prove its process group is empty.
        try:os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        except OSError:
            process.stdout.close()
            raise QueryError('cleanup_unproven',pid=process.pid) from None
        try:
            try:process.wait(timeout=.2)
            except subprocess.TimeoutExpired:raise QueryError('cleanup_unproven',pid=process.pid) from None
            cleanup_deadline=time.monotonic()+.2
            while True:
                try:os.killpg(process.pid,0)
                except ProcessLookupError:break
                except OSError:raise QueryError('cleanup_unproven',pid=process.pid) from None
                if time.monotonic()>=cleanup_deadline:raise QueryError('cleanup_unproven',pid=process.pid)
                time.sleep(.01)
        finally:process.stdout.close()

def scrub_messages(messages):
    # Drop complete sensitive lines, including authorization schemes not covered by generic redaction.
    text=redact('\n'.join(messages))
    lines=[]
    for line in text.splitlines():
        if re.search(r'(?i)authorization|cookie|password|passwd|secret|token|credential|private.key|api[_-]?key',line):
            lines.append('[sensitive log line omitted]');continue
        line=re.sub(r'[A-Za-z0-9+/=_-]{48,}','[opaque value omitted]',line)
        lines.append(re.sub(r'[\x00-\x08\x0b-\x1f\x7f]','',line))
    return '\n'.join(lines).encode()[:8192].decode('utf-8',errors='ignore')

class HostDiagnostics:
    def __init__(self,project,*,run=bounded_run):
        if project.get('maintenance') is not True:raise PolicyError('Maintenance diagnostics not authorized')
        self.services=project.get('diagnostic_services',{});self.run=run
        if not isinstance(self.services,dict) or len(self.services)>2:raise PolicyError('At most two named diagnostic services')
        for alias,spec in self.services.items():
            if (not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}',alias) or not isinstance(spec,dict)
                or set(spec)!={'unit','scope'} or spec['scope'] not in ('system','user')
                or not isinstance(spec['unit'],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{0,100}\.service',spec['unit'])):
                raise PolicyError('Invalid registered diagnostic service')
    def _state(self,spec):
        raw=self.run(['/usr/bin/systemctl','--'+spec['scope'],'show','--no-pager',
            '--property='+','.join(PROPERTIES),'--',spec['unit']],limit=4096).decode('utf-8',errors='replace')
        state={}
        for line in raw.splitlines():
            key,sep,value=line.partition('=')
            if sep and key in PROPERTIES and re.fullmatch(r'[A-Za-z0-9_.@-]{0,128}',value):state[key]=value
        if state.get('Id')!=spec['unit'] or not {'LoadState','ActiveState','MainPID','InvocationID'}<=state.keys():
            raise QueryError('invalid_state')
        return state
    def _journal(self,spec,state,version=False):
        invocation=state.get('InvocationID','')
        if not re.fullmatch(r'[a-f0-9]{32}',invocation):raise QueryError('no_current_invocation')
        field='_SYSTEMD_USER_UNIT' if spec['scope']=='user' else '_SYSTEMD_UNIT'
        args=['/usr/bin/journalctl','--no-pager','--quiet','--output=json','--output-fields='+','.join(FIELDS),
              '--lines='+('1' if version else '40'),field+'='+spec['unit'],'_SYSTEMD_INVOCATION_ID='+invocation]
        if spec['scope']=='user':args.append('_UID='+str(os.getuid()))
        args+=['--grep=^'+PREFIX] if version else ['--since=-15min']
        raw=self.run(args).decode('utf-8',errors='replace');records=[]
        for line in raw.splitlines():
            try:item=json.loads(line)
            except ValueError:raise QueryError('invalid_journal') from None
            if (not isinstance(item,dict) or item.get(field)!=spec['unit'] or item.get('_SYSTEMD_INVOCATION_ID')!=invocation
                or (spec['scope']=='user' and item.get('_UID')!=str(os.getuid()))):continue
            if isinstance(item.get('MESSAGE'),str):records.append(item)
        return records
    def _version(self,records,state):
        for record in records:
            if record.get('_PID')!=state['MainPID'] or not record['MESSAGE'].startswith(PREFIX):continue
            try:version=json.loads(record['MESSAGE'][len(PREFIX):])
            except ValueError:continue
            if valid_identity(version):
                return {'status':'process_reported',**version,'pid':state['MainPID'],'invocation_id':state['InvocationID'],
                        'source':'current-process journal report; not independent binary attestation'}
        return {'status':'unverified','reason':'current_process_version_report_missing'}
    def collect(self):
        results={}
        for alias,spec in self.services.items():
            item={'observed_at':time.time(),'unit':spec['unit'],'scope':spec['scope'],
                  'version':{'status':'unverified'},'logs':{'status':'unavailable'}}
            results[alias]=item
            try:
                before=self._state(spec);item.update(status='observed',systemd=before)
                for kind in ('logs','version'):
                    try:
                        records=self._journal(spec,before,kind=='version')
                        if kind=='version':item[kind]=self._version(records,before)
                        else:
                            messages=[]
                            for r in records[:40]:
                                stamp=r.get('__REALTIME_TIMESTAMP','')
                                stamp=stamp if isinstance(stamp,str) and re.fullmatch(r'[0-9]{1,20}',stamp) else 'unknown'
                                messages.append('[unix_us='+stamp+'] '+r['MESSAGE'])
                            item[kind]={'status':'observed' if records else 'no_records_accessible','text':scrub_messages(messages),
                                        'complete_history':False,
                                        'window_seconds':900,'max_lines':40,'max_bytes':8192,'source':'journald current invocation'}
                    except (QueryError,OSError) as exc:
                        if str(exc)=='cleanup_unproven':raise
                        item[kind]={'status':'unverified' if kind=='version' else 'unavailable','reason':str(exc) if isinstance(exc,QueryError) else 'command_unavailable'}
                after=self._state(spec)
                if before!=after or before.get('ActiveState')!='active' or before.get('MainPID')=='0':
                    item['status']='changed_or_inactive';item['version']={'status':'unverified','reason':'service_changed_or_inactive'}
            except (QueryError,OSError) as exc:
                if str(exc)=='cleanup_unproven':raise
                item.update(status='unavailable',reason=str(exc) if isinstance(exc,QueryError) else 'command_unavailable',version={'status':'unverified'})
        return results
