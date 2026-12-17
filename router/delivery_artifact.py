"""Fixed container-side independent checks and immutable Git delivery bundle."""
import json,os,subprocess,time
from pathlib import Path
from .checkpoints import digest_file

HOST_INITS=('systemd','init','tini','dumb-init','runsvdir','containerd-shim','s6-svscan')

def pid_scope():
 """What this process can see via /proc, and whether that view is task-private.

 The background-process gate below is a set difference over *this* /proc, so it is
 only ever an assertion about this PID namespace. On a shared host the same set
difference also sees every unrelated start on the machine: a clean check can fail,
and -- the dangerous direction -- a pass there never proves the acceptance box is
clean. Neither narrowing fixes that: a UID filter cannot tell the task's own
children from a same-UID background process, and a parent-tree walk is exactly
what a setsid/double-fork descendant leaves. Publication is therefore refused
unless the view can be shown private; this is the only entrance.

 Two facts establish privacy: a nested PID namespace (procfs reports more than one
NSpid), or /proc/1 being a non-init process owned by this uid (a private namespace
starts its own PID 1, a shared host's PID 1 is systemd/init). The second test is
what catches ``unshare --pid --fork --mount-proc``, where procfs only ever shows
the innermost pid.
 """
 if not Path('/proc').exists():
  return {'visible':False,'private':False,'basis':'no-proc'}
 depth=0
 try:
  for line in Path('/proc/self/status').read_text().splitlines():
   if line.startswith('NSpid:'):depth=len(line.split())-1;break
 except OSError:depth=0
 if depth>1:return {'visible':True,'private':True,'basis':'nested-pid-namespace'}
 try:cmd=Path('/proc/1/cmdline').read_bytes().replace(b'\0',b' ').decode('utf-8','replace').strip()
 except OSError:cmd=''
 try:uid=Path('/proc/1').stat().st_uid
 except OSError:uid=-1
 name=Path('/proc/1/comm').read_text().strip() if Path('/proc/1/comm').exists() else ''
 if cmd and uid==os.getuid() and name not in HOST_INITS:
  return {'visible':True,'private':True,'basis':'pid-1-is-this-tree'}
 return {'visible':True,'private':False,'basis':'shared-host-init:'+name}

def require_private_pid_scope():
 view=pid_scope()
 if not view['visible'] or not view['private']:
  raise ValueError('Delivery publication requires a private PID namespace (%s); a shared host cannot prove a check left no background process' % view['basis'])
 return view

def build_delivery(workspace,evidence,spec):
 require_private_pid_scope()
 root=Path(workspace);out=Path(evidence);out.mkdir(parents=True,exist_ok=True)
 env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/tmp','GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null','GIT_NO_REPLACE_OBJECTS':'1',
      'GIT_AUTHOR_NAME':'AgentStack','GIT_AUTHOR_EMAIL':'agentstack@localhost','GIT_COMMITTER_NAME':'AgentStack','GIT_COMMITTER_EMAIL':'agentstack@localhost'}
 def git(*args,input=None):
  return subprocess.run(['git','-c','safe.directory='+str(root),'-c','core.hooksPath=/dev/null','-c','core.fsmonitor=false','-c','core.untrackedCache=false',*args],cwd=root,env=env,capture_output=True,text=True,input=input,check=True,timeout=120).stdout.strip()
 if not (root/'.git').is_dir() or (root/'.git').is_symlink():raise ValueError('Normal isolated Git directory required')
 (root/'.git/config').write_text('[core]\nrepositoryformatversion = 0\nbare = false\nautocrlf = false\n')
 identity=spec['identity'];base=identity['head']
 git('merge-base','--is-ancestor',base,'HEAD')
 def stage():
  tracked=git('ls-files','-z')
  for flag in ('--no-skip-worktree','--no-assume-unchanged'):
   git('update-index',flag,'-z','--stdin',input=tracked)
  # Force content hashing, independent of developer-controlled index stat cache.
  git('add','--renormalize','--all');git('add','--all')
 stage();tree=git('write-tree')
 scope=Path(spec['scope'])
 if scope.is_absolute() or '..' in scope.parts or not (root/scope).resolve().is_relative_to(root.resolve()):raise ValueError('Invalid source scope')
 names=git('diff','--name-only','--no-renames',base,tree).splitlines()
 if not names or any(not Path(n).is_relative_to(scope) for n in names):raise ValueError('No publishable changes inside authorized scope')
 checks=spec['checks']
 if not isinstance(checks,list) or not checks:raise ValueError('Independent checks required')
 results=[]
 for index,command in enumerate(checks):
  if not isinstance(command,list) or not command or any(not isinstance(a,str) for a in command):raise ValueError('Checks must be registered argv arrays')
  # Runs only inside the bounded task container. No Router-side tests.
  logpath=out/('check-'+str(index)+'.log')
  def processes():
   if not Path('/proc').exists():return set()
   return {p.name for p in Path('/proc').iterdir() if p.name.isdigit() and (p/'stat').exists()}
  before=processes()
  with logpath.open('wb') as log:
   result=subprocess.Popen(command,cwd=root/scope,env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
   deadline=time.monotonic()+600
   try:
    while result.poll() is None:
     if time.monotonic()>deadline or logpath.stat().st_size>32*1024**2:raise ValueError('Check timeout/output limit')
     time.sleep(.02)
    if logpath.stat().st_size>32*1024**2:raise ValueError('Check output limit')
    if processes()-before:raise ValueError('Check left background processes; no publication: '+','.join(sorted(processes()-before)))
   finally:
    if result.poll() is None:
     import signal
     os.killpg(result.pid,signal.SIGKILL);result.wait()

  results.append({'command':command,'exit_code':result.returncode,'log_sha256':digest_file(out/('check-'+str(index)+'.log'))})
  if result.returncode:raise ValueError('Independent development check failed')
 stage()
 if git('write-tree')!=tree:raise ValueError('Source changed during independent checks')
 sha=git('commit-tree',tree,'-p',base,'-m','AgentStack delivery '+identity['task_id'])
 git('update-ref','refs/heads/agentstack-delivery',sha)
 bundle=out/'change.bundle';git('bundle','create',str(bundle),'refs/heads/agentstack-delivery')
 manifest={'version':1,'identity':identity,'name':'change.bundle','sha256':digest_file(bundle),'commit_sha':sha,'tree_sha':tree,
           'branch':'codex/task-'+identity['task_id'],'target':spec['target'],'scope':spec['scope'],'checks':results}
 (out/'artifact.json').write_text(json.dumps(manifest,sort_keys=True))
 return manifest
