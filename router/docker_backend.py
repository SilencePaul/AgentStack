"""Rootless Docker backend. No host-command fallback; all policy is operator-owned."""
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import time
from .execution import PolicyError, checked_root, TaskEnvelope
import hashlib
import re
from urllib.parse import urlparse

LOCAL_FILESYSTEMS={'ext4','xfs','btrfs'}

def local_mount(path, table=None):
    # Parse mountinfo first: never recursively walk a potentially stalled remote filesystem.
    table=Path('/proc/self/mountinfo').read_text() if table is None else table
    target=Path(path)
    rows=[]
    for line in table.splitlines():
        left,right=line.split(' - ',1);fields=left.split();fs=right.split()
        point=Path(fields[4].replace('\\040',' '))
        if point==target or point in target.parents or target in point.parents:
            rows.append({'point':str(point),'type':fs[0],'device':fs[1]})
    ancestors=[r for r in rows if Path(r['point'])==target or Path(r['point']) in target.parents]
    if not ancestors:raise PolicyError('No mount identity for path')
    chosen=max(ancestors,key=lambda r:len(r['point']))
    if chosen['type'] not in LOCAL_FILESYSTEMS or any(r['type'] not in LOCAL_FILESYSTEMS for r in rows):
        raise PolicyError('Remote or unsupported execution filesystem')
    return chosen

def bounded_command(argv, *, timeout=30, limit=1024*1024):
    """Bound Docker control output in memory. Never execute shell text."""
    with subprocess.Popen(argv,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,env={
        'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':str(Path.home()),
        **{k:os.environ[k] for k in ('XDG_RUNTIME_DIR','DOCKER_HOST') if k in os.environ}},
        start_new_session=True) as proc, selectors.DefaultSelector() as selector:
        selector.register(proc.stdout,selectors.EVENT_READ)
        result=bytearray();deadline=time.monotonic()+timeout
        try:
            while selector.get_map():
                remaining=deadline-time.monotonic()
                if remaining<=0:raise PolicyError('Container control timeout')
                for key,_ in selector.select(min(remaining,1)):
                    chunk=os.read(key.fd,65536)
                    if not chunk:selector.unregister(key.fileobj);continue
                    result.extend(chunk)
                    if len(result)>limit:raise PolicyError('Container output limit exceeded')
            code=proc.wait(timeout=max(.1,deadline-time.monotonic()))
            if code:raise PolicyError('Container control failed: '+bytes(result[-400:]).decode('utf8','replace'))
            return bytes(result)
        finally:
            if proc.poll() is None:proc.kill();proc.wait(timeout=5)

class DockerBackend:
    def __init__(self,config,evidence_root,run=bounded_command):
        self.config=config;self.root=Path(evidence_root).resolve();self.root.mkdir(parents=True,exist_ok=True)
        self.run=run;self.docker=config.get('docker','/usr/bin/docker')
    def command(self,*args,**kwargs):return self.run([self.docker,*args],**kwargs)
    def validate_policy(self,e):
        p=self.config.get('projects',{}).get(e.project_id)
        if not p:raise PolicyError('Project not registered in Runner')
        for key in ('image','config_version','skill_version'):
            if getattr(e,key)!=p.get(key):raise PolicyError('Runner policy mismatch: '+key)
        if set(e.allowed_hosts)!=set(p.get('allowed_hosts',[])):raise PolicyError('Network grant mismatch')
        if e.skills!=checked_root(p['skills']):raise PolicyError('Skill root mismatch')
        root=Path(checked_root(p['workspace_root']))
        if Path(e.workspace)==root or not Path(e.workspace).is_relative_to(root):
            raise PolicyError('Workspace outside registered task root')
        expected=root/e.task_id/('attempt-'+str(e.attempt))
        if Path(e.workspace)!=expected:raise PolicyError('Workspace must match task/attempt ownership')
        return p
    def preparation(self,project_id,task_id,attempt,head,target,checkpoint=None):
        p=self.config.get('projects',{}).get(project_id)
        if not p or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}',task_id) or type(attempt) is not int or attempt<1 or not re.fullmatch(r'[0-9a-f]{40,64}',head):
            raise PolicyError('Invalid preparation identity')
        if target!=p.get('target_branch'):raise PolicyError('Target branch differs from Runner project policy')
        remote=urlparse(p['remote'])
        if remote.scheme!='https' or remote.username or remote.password or remote.hostname not in p.get('allowed_hosts',[]):
            raise PolicyError('Registered HTTPS Git remote required')
        local_mount(p['workspace_root']);root=Path(checked_root(p['workspace_root']))
        workspace=root/task_id/('attempt-'+str(attempt))
        if workspace.is_symlink() or workspace.parent.is_symlink():raise PolicyError('Unsafe task root')
        workspace.mkdir(parents=True,exist_ok=True)
        workspace.chmod(0o777)  # Ancestors remain Runner-owned; unprivileged container UID can write its mounted root.
        target=p.get('target_branch')
        if not isinstance(target,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*',target) or '..' in target:
            raise PolicyError('Registered target branch required')
        data={'remote':p['remote'],'head':head,'target':target}
        if checkpoint:
            if checkpoint['manifest']['identity']['config_version']!=p['config_version']:raise PolicyError('Checkpoint configuration expired')
            data['checkpoint']=checkpoint
        prompt=json.dumps(data,sort_keys=True)
        envelope=TaskEnvelope.from_dict(dict(task_id=task_id,attempt=attempt,kind='prepare',project_id=project_id,
            config_version=p['config_version'],authorization=['read','edit'],head=head,workspace=str(workspace),
            skills=p['skills'],skill_version=p['skill_version'],context_digest=hashlib.sha256(prompt.encode()).hexdigest(),
            image=p['image'],allowed_hosts=p.get('allowed_hosts',[]),limits={'timeout':600}))
        return envelope,prompt

    def create_args(self,e,prompt):
        p=self.config['projects'][e.project_id]
        readonly=',readonly' if 'edit' not in e.authorization else ''
        artifacts=Path(e.workspace).parent/('evidence-'+e.execution_id)
        secrets=[]
        secret_key='git_read_token_file' if e.kind=='prepare' else 'model_token_file'
        secret=p.get(secret_key) if e.kind not in ('checkpoint','delivery') else None
        if secret:
            secrets=['--mount','type=bind,source='+secret+',target=/run/secrets/'+secret_key+',readonly']
        if e.kind=='prepare' and Path(prompt).exists():
            checkpoint=json.loads(Path(prompt).read_text()).get('checkpoint')
            if checkpoint:
                archive=Path(checkpoint['workspace']).parent/('evidence-'+checkpoint['execution_id'])/'checkpoint.zip'
                secrets+=['--mount','type=bind,source='+str(archive)+',target=/input/checkpoint.zip,readonly']
        return ['create',*secrets,'--name',e.execution_id,'--label','agentstack.execution='+e.execution_id,
          '--read-only','--user=1000:1000','--cap-drop=ALL','--security-opt=no-new-privileges',
          '--cpus='+str(e.limits.cpus),'--memory='+str(e.limits.memory_bytes),
          '--memory-swap='+str(e.limits.memory_bytes),'--pids-limit='+str(e.limits.pids),
          '--init','--network',p['network'],'--workdir=/workspace',
          '--tmpfs','/tmp:rw,nosuid,nodev,size='+str(e.limits.tmp_bytes),
          '--log-driver=json-file','--log-opt=max-size=64m','--log-opt=max-file=1',
          '--mount','type=bind,source='+e.workspace+',target=/workspace'+readonly,
          '--mount','type=bind,source='+str(artifacts)+',target=/evidence',
          '--mount','type=bind,source='+e.skills+',target=/skills,readonly',
          '--mount','type=bind,source='+str(prompt)+',target=/input/prompt.txt,readonly',
          '--mount','type=bind,source='+str(Path(prompt).with_name('start'))+',target=/input/start,readonly',
          '--env','HOME=/tmp/home','--env','LANG=C.UTF-8',
          '--env','HTTPS_PROXY='+p['proxy'],'--env','HTTP_PROXY='+p['proxy'],
          '--env','NO_PROXY=','--env','QODER_AGENT_TEAMS=0',
          '--env','AGENTSTACK_OUTPUT_BYTES='+str(e.limits.log_bytes),
          '--entrypoint=/usr/local/bin/agentstack-entry',e.image,e.kind]
    def preflight(self,e):
        if os.name!='posix' or not Path('/proc/self/mountinfo').exists():
            raise PolicyError('Linux Runner required')
        # Check mounts BEFORE directory access.
        for path in (e.workspace,e.skills,str(self.root)):local_mount(path)
        p=self.validate_policy(e)
        if e.kind not in ('prepare','checkpoint','delivery') and not p.get('model_token_file'):raise PolicyError('Scoped model token file required')
        for key in ('model_token_file','git_read_token_file'):
            if not p.get(key):continue
            source=Path(p[key]);local_mount(source)
            if source.is_symlink() or not source.is_file() or source.stat().st_size>16384:
                raise PolicyError('Invalid scoped credential file')
            checked_root(source.parent)
            if source.stat().st_mode & 0o222:raise PolicyError('Scoped credential file must be read-only')
            if source.parent.stat().st_mode & 0o077:raise PolicyError('Credential parent must be private to Runner')
        manifest=Path(e.skills)/'manifest.json'
        raw=manifest.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=p.get('skill_manifest_sha256'):raise PolicyError('Skill bundle digest mismatch')
        entries=json.loads(raw)
        if not isinstance(entries,dict) or not 1<=len(entries)<=1000:raise PolicyError('Invalid skill manifest')
        for name,digest in entries.items():
            part=Path(name)
            if part.is_absolute() or '..' in part.parts:raise PolicyError('Invalid skill path')
            file=Path(e.skills)/part
            if file.is_symlink() or not file.resolve().is_relative_to(Path(e.skills)) or file.stat().st_size>1024*1024:
                raise PolicyError('Unsafe skill artifact')
            if hashlib.sha256(file.read_bytes()).hexdigest()!=digest:raise PolicyError('Skill content changed')
        info=json.loads(self.command('info','--format','{{json .}}'))
        if not any('seccomp' in x for x in info.get('SecurityOptions',[])) or not any('rootless' in x for x in info.get('SecurityOptions',[])) or str(info.get('CgroupVersion'))!='2' or info.get('CgroupDriver')!='systemd':
            raise PolicyError('Rootless Docker with delegated cgroup v2/systemd is required')
        network=json.loads(self.command('network','inspect',p['network']))[0]
        if network.get('Internal') is not True:raise PolicyError('Task network must be internal')
        # The registered workspace pool must be a dedicated, bounded filesystem.
        # This is stricter than per-task quota: retained work shares the same hard pool cap.
        mount=local_mount(p['workspace_root'])
        if mount['point']!=p['workspace_root']:raise PolicyError('Workspace pool needs a dedicated quota filesystem')
        disk=os.statvfs(p['workspace_root']);total=disk.f_blocks*disk.f_frsize
        if total>e.limits.workspace_bytes or total<=0:raise PolicyError('Workspace hard storage cap not enforced')
        available={line.split(':')[0]:int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:')}
        if available.get('MemAvailable',0)<e.limits.memory_bytes+4*1024**3:raise PolicyError('Host memory reserve insufficient')
        reserve=checked_root(self.config['reserve_path']);local_mount(reserve)
        if shutil.disk_usage(reserve).free<e.limits.workspace_bytes+10*1024**3:raise PolicyError('Host disk reserve insufficient')
        # Active probe validates limits and network confinement, not a trusted boolean file.
        probe=self.command('run','--name','probe-'+e.execution_id,'--rm','--network',p['network'],'--read-only',
            '--cap-drop=ALL','--security-opt=no-new-privileges','--user=1000:1000',
            '--memory='+str(e.limits.memory_bytes),'--memory-swap='+str(e.limits.memory_bytes),
            '--cpus='+str(e.limits.cpus),'--pids-limit='+str(e.limits.pids),
            '--entrypoint=/usr/local/bin/agentstack-probe',e.image,
            json.dumps({'memory':e.limits.memory_bytes,'pids':e.limits.pids,'cpus':e.limits.cpus,
                        'proxy':p['proxy'],'hosts':list(e.allowed_hosts),'policy_digest':p['proxy_policy_sha256'],'blocked_hosts':p['blocked_hosts']}),timeout=30)
        result=json.loads(probe)
        if result!={'cgroup':True,'network':True}:raise PolicyError('Functional protection probe failed')
        return {'rootless':True,'cgroup':True,'quota':True,'network':True}
    def create(self,e,prompt):
        artifacts=Path(e.workspace).parent/('evidence-'+e.execution_id)
        artifacts.mkdir(mode=0o777,exist_ok=True);artifacts.chmod(0o777)
        directory=self.root/e.execution_id;directory.mkdir(mode=0o700,exist_ok=False)
        source=directory/'prompt.txt';source.write_text(prompt);source.chmod(0o444)
        gate=directory/'start';gate.write_text('');gate.chmod(0o644)
        # Container sees this one immutable prompt file, not the evidence root.
        return self.command(*self.create_args(e,source)).decode().strip()
    def start(self,cid):
        self.command('start',cid)
        value=json.loads(self.command('inspect',cid))[0]
        pid=value['State'].get('Pid',0)
        if pid:
            rows=Path('/proc/'+str(pid)+'/cgroup').read_text().splitlines()
            cgroup=next((r.split(':',2)[2] for r in rows if r.startswith('0::')),None)
            if cgroup and cid in cgroup:
                (self.root/(cid+'.cgroup')).write_text(cgroup)
                identity=value['Config']['Labels']['agentstack.execution']
                if not re.fullmatch(r'as-[0-9a-f]{32}',identity):raise PolicyError('Invalid execution label')
                (self.root/identity/'start').write_text('ready')
                return
        raise PolicyError('Dedicated cgroup not captured before workload start')

    def inspect(self,cid):
        value=json.loads(self.command('inspect',cid))[0]
        state=value['State']
        return {'running':state['Running'],'exit_code':state['ExitCode'],'oom':state.get('OOMKilled',False)}
    def logs(self,cid,limit):return self.command('logs',cid,timeout=10,limit=limit)
    def stop(self,cid):self.command('stop','--time','5',cid,timeout=15)
    def cleanup(self,cid):
        if self.inspect(cid)['running']:self.stop(cid)
        if self.inspect(cid)['running']:return False
        # Verify the recorded cgroup, including descendants which left the shell's process group.
        record=self.root/(cid+'.cgroup')
        if record.exists():
            relative=record.read_text().strip()
            group=Path('/sys/fs/cgroup')/relative.lstrip('/')
            if '..' in Path(relative).parts:raise PolicyError('Invalid cgroup path')
            events=group/'cgroup.events'
            if events.exists() and 'populated 1' in events.read_text():return False
            self.command('rm',cid)
            return True
        # Too-fast exits without a captured group cannot manufacture cleanup proof.
        return False

    def stop_probe(self,identity):
        if not re.fullmatch(r'as-[0-9a-f]{32}',identity):raise PolicyError('Invalid probe identity')
        # Signal is not cleanup proof; caller retains cleanup_unproven until reconciled.
        name='probe-'+identity
        found=self.command('ps','-a','--filter','name=^/'+name+'$','--format','{{.ID}}').strip()
        if found:self.command('stop','--time','2',name,timeout=10)

    def operation(self,e,source,action):
        p=self.validate_policy(e)
        if action=='delivery' and not p.get('checks'):raise PolicyError('Registered independent development checks required')
        identity={k:getattr(e,k) for k in ('task_id','project_id','attempt','head','config_version')}
        prompt=json.dumps({'identity':identity,'source_execution_id':source,'checks':p.get('checks',[]),'scope':p.get('source_scope','.'),'target':p['target_branch']},sort_keys=True)
        data=e.to_dict();data.update(kind=action,authorization=['read','edit'] if action=='delivery' else ['read'],context_digest=hashlib.sha256(prompt.encode()).hexdigest())
        return TaskEnvelope.from_dict(data),prompt
    def _artifact_path(self,e,name):
        allowed={'checkpoint':{'checkpoint.zip','artifact.json'},'delivery':{'change.bundle','artifact.json'}}
        if name not in allowed.get(e.kind,set()):raise PolicyError('Unknown artifact')
        path=Path(e.workspace).parent/('evidence-'+e.execution_id)/name
        local_mount(path)
        if path.is_symlink() or not path.is_file():raise PolicyError('Unsafe artifact file')
        return path
    def artifacts(self,e):
        from .checkpoints import digest_file
        path=self._artifact_path(e,'artifact.json')
        if path.stat().st_size>65536:raise PolicyError('Artifact manifest oversized')
        manifest=json.loads(path.read_text());expected={k:getattr(e,k) for k in ('task_id','project_id','attempt','head','config_version')}
        if manifest.get('identity')!=expected:raise PolicyError('Artifact identity mismatch')
        blob=self._artifact_path(e,manifest['name'])
        if digest_file(blob)!=manifest['sha256']:raise PolicyError('Artifact digest mismatch')
        return [dict(manifest,size=blob.stat().st_size,execution_id=e.execution_id)]
    def read_artifact(self,e,name,offset):
        import base64
        if type(offset) is not int or offset<0:raise PolicyError('Invalid artifact offset')
        path=self._artifact_path(e,name)
        with path.open('rb') as stream:stream.seek(offset);data=stream.read(256*1024)
        return {'data':base64.b64encode(data).decode(),'offset':offset+len(data),'eof':offset+len(data)==path.stat().st_size}
