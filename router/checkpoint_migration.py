"""Explicit offline checkpoint import. Does not queue or resume business tasks."""
import hashlib,json,shutil,zipfile
from pathlib import Path
from .execution import TaskEnvelope,PolicyError,checked_root
from .checkpoints import digest_file,_identity
from .docker_backend import local_mount

def import_checkpoint(runner,archive,identity,digest,receipt):
 _identity(identity)
 if receipt.get('identity')!=identity or receipt.get('cleanup_confirmed') is not True or receipt.get('background_complete') is not True or not receipt.get('observed_by'):
  raise PolicyError('Identity-bound operator cleanup attestation required for legacy import')
 with runner.lock:
  if runner.db.execute("SELECT 1 FROM executions WHERE state IN ('starting','running','cleanup_unproven')").fetchone():raise PolicyError('Runner must be quiescent for migration')
  archive=Path(archive);local_mount(archive)
  if archive.is_symlink() or digest_file(archive)!=digest:raise PolicyError('Checkpoint archive digest mismatch')
  with zipfile.ZipFile(archive) as z:
   if z.getinfo('manifest.json').file_size>32*1024*1024:raise PolicyError('Manifest quota')
   manifest=json.loads(z.read('manifest.json'))
   if manifest.get('identity')!=identity:raise PolicyError('Checkpoint archive identity mismatch')
  b=runner.backend;p=b.config['projects'][identity['project_id']]
  if identity['config_version']!=p['config_version']:raise PolicyError('Checkpoint configuration expired')
  local_mount(p['workspace_root'])
  workspace=Path(checked_root(p['workspace_root']))/identity['task_id']/('attempt-'+str(identity['attempt']))
  if workspace.is_symlink() or workspace.parent.is_symlink():raise PolicyError('Unsafe import workspace')
  workspace.mkdir(parents=True,exist_ok=True)
  e=TaskEnvelope.from_dict({**identity,'kind':'checkpoint','workspace':str(workspace),'skills':p['skills'],'skill_version':p['skill_version'],
       'image':p['image'],'allowed_hosts':p['allowed_hosts'],'authorization':['read'],'context_digest':hashlib.sha256(('legacy:'+digest).encode()).hexdigest()})
  existing=runner.db.execute('SELECT id FROM executions WHERE id=?',(e.execution_id,)).fetchone()
  if existing:return e.execution_id
  directory=workspace.parent/('evidence-'+e.execution_id);directory.mkdir(exist_ok=True)
  target=directory/'checkpoint.zip'
  if target.exists():
   if digest_file(target)!=digest:raise PolicyError('Existing import artifact differs')
  else:
   with archive.open('rb') as src,target.open('xb') as dst:shutil.copyfileobj(src,dst,1024*1024)
  target.chmod(0o444)
  artifact={'version':1,'identity':identity,'name':'checkpoint.zip','sha256':digest,'size':target.stat().st_size,'execution_id':e.execution_id}
  (directory/'artifact.json').write_text(json.dumps(artifact))
  result={'status':'reported_unverified','cleanup_confirmed':True,'background_complete':True,'artifacts':[artifact],'reason':'Explicit legacy import; business remains paused'}
  runner.db.execute('INSERT INTO executions(id,envelope,state,started,result,output) VALUES(?,?,?,?,?,?)',(e.execution_id,json.dumps(e.to_dict()),'reported_unverified',0,json.dumps(result),b''));runner.db.commit()
  return e.execution_id

def attach_to_copy(store,task_id,execution_id):
 task=store.get(task_id)
 if store.meta('paused')!='1' or task['status'] not in ('interrupted','waiting_input') or not execution_id.startswith('as-'):raise PolicyError('Migration requires paused state and interrupted/waiting task')
 old=task.get('continuation') or {}
 # Re-run phases against the preserved workspace; old PASS claims never grant publication.
 new={**old,'version':2,'runner_checkpoint':execution_id,'index':0,'reports':[], 'answers':old.get('answers',[])}
 with store.transaction():
  store.set_meta('checkpoint.legacy:'+task_id,old)
  store.db.execute('UPDATE tasks SET continuation=? WHERE id=?',(json.dumps(new),task_id))
 return new

def stage_imported_copy(store,task_id):
 """Explicit offline operator action. Queue one imported task but keep global pause."""
 with store.transaction():
  task=store.get(task_id)
  checkpoint=(task or {}).get('continuation') or {}
  if (store.meta('paused')!='1' or not task or task['status'] not in ('interrupted','waiting_input')
      or store.meta('checkpoint.legacy:'+task_id) is None or checkpoint.get('version')!=2
      or not checkpoint.get('runner_checkpoint')):
   raise PolicyError('Only an explicitly imported task in a paused copy can be staged')
  store.db.execute("UPDATE tasks SET status='queued' WHERE id=?",(task_id,))
  store.event(task_id,'imported_checkpoint_staged',{'runner_checkpoint':checkpoint['runner_checkpoint'],'still_paused':True})
 return store.get(task_id)
