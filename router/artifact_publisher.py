"""Publish only Runner-tested immutable bundles; never execute project code on Router."""
import base64,hashlib,json,os,shutil,subprocess
from pathlib import Path
from .execution import PolicyError

class ArtifactPublisher:
 def __init__(self,client,gitlab,runtime):self.client=client;self.gitlab=gitlab;self.runtime=Path(runtime)
 def _git(self,root,*args,env=None):
  scoped={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':str(root),'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null','GIT_NO_REPLACE_OBJECTS':'1','GIT_TERMINAL_PROMPT':'0',**(env or {})}
  r=subprocess.run(['git','-c','core.hooksPath=/dev/null','-c','core.fsmonitor=false','-C',str(root),*args],env=scoped,capture_output=True,timeout=120)
  if r.returncode:raise PolicyError('Artifact Git operation failed')
  return r.stdout.decode().strip()
 def prepare(self,task,binding,run):
  path=self.runtime/'runs'/task['id']/('attempt-'+str(task['attempt']))/'result.json'
  result=json.loads(path.read_text());delivery=result.get('delivery') or {}
  if not result.get('cleanup_confirmed') or not result.get('background_complete') or not delivery.get('cleanup_confirmed') or delivery.get('status')!='reported_unverified':raise PolicyError('Clean Runner delivery receipt required')
  manifest=delivery['artifacts'][0];identity=manifest['identity']
  expected={k:task[k] for k in ('project_id','attempt')};expected.update(task_id=task['id'],head=task['project']['base_sha'],config_version=task['project']['execution']['config_version'])
  if identity!=expected or manifest.get('scope')!=task['project'].get('source_scope','.') or manifest['target']!=binding['gitlab']['target_branch'] or not manifest.get('checks') or any(c['exit_code']!=0 for c in manifest['checks']):raise PolicyError('Delivery identity/check mismatch')
  root=self.runtime/'publication'/run['id'];root.mkdir(parents=True,exist_ok=True)
  archive=root/'change.bundle';offset=0;digest=hashlib.sha256()
  if manifest['size']>10*1024**3 or shutil.disk_usage(root).free<manifest['size']+10*1024**3:raise PolicyError('Artifact storage reserve insufficient')
  with archive.open('wb') as f:
   while True:
    part=self.client.call('artifact',execution_id=manifest['execution_id'],name='change.bundle',offset=offset)
    data=base64.b64decode(part['data'],validate=True)
    if part['offset']!=offset+len(data) or part['offset']>manifest['size'] or (not data and not part['eof']):raise PolicyError('Invalid artifact cursor')
    f.write(data);digest.update(data);offset=part['offset']
    if part['eof']:break
  if offset!=manifest['size'] or digest.hexdigest()!=manifest['sha256']:raise PolicyError('Artifact transport digest mismatch')
  repo=root/'repository';repo.mkdir(exist_ok=True)
  if not (repo/'HEAD').exists():self._git(repo,'init','--bare')
  self._git(repo,'fetch',str(archive.resolve()),'refs/heads/agentstack-delivery:refs/heads/delivery')
  sha=self._git(repo,'rev-parse','refs/heads/delivery')
  if sha!=manifest['commit_sha'] or self._git(repo,'rev-parse',sha+'^')!=identity['head'] or self._git(repo,'rev-parse',sha+'^{tree}')!=manifest['tree_sha']:raise PolicyError('Bundle commit differs from tested artifact')
  return {'sha':sha,'branch':manifest['branch'],'target':manifest['target'],'project_id':binding['gitlab']['project_id'],'repository':str(repo),'evidence_digest':manifest['sha256']}
 def push(self,task,binding,publication):
  p=publication;root=Path(p['repository']);remote=task['project']['source_path']
  info=self.gitlab.project(binding['gitlab']['project_id'])
  if info.get('http_url_to_repo')!=remote or not remote.startswith('https://') or '@' in remote:raise PolicyError('Publication remote mismatch')
  token=os.environ.get(self.gitlab.token_env)
  if not token:raise PolicyError('MR executor write token unavailable')
  header='Authorization: Basic '+base64.b64encode(('oauth2:'+token).encode()).decode()
  env={'GIT_CONFIG_COUNT':'1','GIT_CONFIG_KEY_0':'http.extraHeader','GIT_CONFIG_VALUE_0':header}
  ref='refs/heads/'+p['branch']
  if not p['branch'].startswith('codex/task-') or self._git(root,'rev-parse','refs/heads/delivery')!=p['sha']:raise PolicyError('Publication binding changed')
  def read():return self._git(root,'ls-remote','--refs',remote,ref,env=env).split()
  before=read()
  if before:
   if before[0]==p['sha']:return
   raise PolicyError('Existing branch differs; refuse overwrite')
  try:self._git(root,'push',remote,p['sha']+':'+ref,env=env)
  except PolicyError:
   if read()[:1]==[p['sha']]:return
   raise
  if read()[:1]!=[p['sha']]:raise PolicyError('Push readback mismatch')
