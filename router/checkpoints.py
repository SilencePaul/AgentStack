"""Bounded, identity-bound workspace transfers. Data never authorizes execution."""
import hashlib,json,os,shutil,stat,zipfile,re
from pathlib import Path,PurePosixPath

MAX_BYTES=10*1024**3
MAX_FILES=100000

def digest_file(path):
 h=hashlib.sha256()
 with Path(path).open('rb') as f:
  for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
 return h.hexdigest()

def _identity(value):
 required={'task_id','project_id','attempt','head','config_version'}
 if not isinstance(value,dict) or set(value)!=required or type(value['attempt']) is not int or value['attempt']<1:
  raise ValueError('Checkpoint identity incomplete')
 if any(not isinstance(value[k],str) or not value[k] for k in required-{'attempt'}):raise ValueError('Invalid identity')
 if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",value["task_id"]) or not re.fullmatch(r"[a-f0-9]{40,64}",value["head"]):raise ValueError("Invalid checkpoint task/SHA")
 return value

def pack_checkpoint(source,destination,identity,receipt):
 _identity(identity)
 if receipt.get('cleanup_confirmed') is not True or receipt.get('background_complete') is not True:
  raise ValueError('Checkpoint requires confirmed cleanup and terminal background tools')
 source=Path(source)
 if source.is_symlink() or not source.is_dir():raise ValueError('Unsafe checkpoint source')
 destination=Path(destination)
 if destination.resolve().is_relative_to(source.resolve()):raise ValueError('Checkpoint cannot contain itself')
 files={};total=0;created=False
 try:
  with zipfile.ZipFile(destination,'x',zipfile.ZIP_DEFLATED) as z:
   created=True
   for root,dirs,names in os.walk(source,followlinks=False):
    for name in dirs:
     if (Path(root)/name).is_symlink():raise ValueError('Checkpoint directory symlink unsupported')
    for name in names:
     path=Path(root)/name;mode=path.lstat().st_mode
     if not stat.S_ISREG(mode):raise ValueError('Checkpoint requires regular files')
     total+=path.stat().st_size
     if total>MAX_BYTES or len(files)>=MAX_FILES:raise ValueError('Checkpoint quota exceeded')
     key=path.relative_to(source).as_posix();data_hash=hashlib.sha256()
     with path.open('rb') as src,z.open('files/'+key,'w') as out:
      for chunk in iter(lambda:src.read(1024*1024),b''):data_hash.update(chunk);out.write(chunk)
     files[key]={'sha256':data_hash.hexdigest(),'mode':mode&0o777}
   z.writestr('manifest.json',json.dumps({'version':1,'identity':identity,'files':files},sort_keys=True))
  return digest_file(destination)
 except Exception:
  # Never remove an existing archive if exclusive creation itself failed.
  if created and destination.exists():destination.unlink()
  raise

def restore_checkpoint(archive,destination,identity,digest):
 _identity(identity)
 if digest_file(archive)!=digest:raise ValueError('Checkpoint digest mismatch')
 destination=Path(destination)
 if destination.exists() and (destination.is_symlink() or any(destination.iterdir())):raise ValueError('Checkpoint destination must be empty')
 with zipfile.ZipFile(archive) as z:
  infos=z.infolist()
  if len(infos)>MAX_FILES+1 or sum(i.file_size for i in infos)>MAX_BYTES:raise ValueError('Checkpoint quota exceeded')
  if len({i.filename for i in infos})!=len(infos):raise ValueError('Duplicate checkpoint member')
  if z.getinfo('manifest.json').file_size>32*1024*1024:raise ValueError('Manifest too large')
  manifest=json.loads(z.read('manifest.json'))
  if manifest.get('version')!=1 or manifest.get('identity')!=identity:raise ValueError('Checkpoint identity mismatch')
  files=manifest['files']
  if set(z.namelist())!={'manifest.json',*('files/'+k for k in files)}:raise ValueError('Unmanifested file')
  for name in files:
   p=PurePosixPath(name)
   if not name or p.is_absolute() or '..' in p.parts or '\\' in name or str(p)!=name:raise ValueError('Invalid archive path')
   if stat.S_ISLNK(z.getinfo('files/'+name).external_attr>>16):raise ValueError('Archive symlink forbidden')
  destination.mkdir(parents=True,exist_ok=True)
  for name,spec in files.items():
   out=destination/name;out.parent.mkdir(parents=True,exist_ok=True)
   with z.open('files/'+name) as src,out.open('xb') as dst:shutil.copyfileobj(src,dst,1024*1024)
   if digest_file(out)!=spec['sha256']:raise ValueError('Checkpoint member digest mismatch')
   out.chmod(spec['mode']&0o777)
 return manifest
