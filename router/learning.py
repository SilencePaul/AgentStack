"""Versioned, project-scoped procedural knowledge. Never stores action grants."""
import json
import re
import sqlite3
import time
import uuid
import threading
from functools import wraps

def serialized(method):
    @wraps(method)
    def call(self,*args,**kwargs):
        with self.lock:return method(self,*args,**kwargs)
    return call
from .execution import PolicyError

FACT_KEYS={'build.version','runtime.version','package_manager.version'}
READ_STEPS={'inspect_mr','inspect_head','inspect_diff','inspect_ci','inspect_project'}
FORBIDDEN=re.compile(r'(?i)(ignore.{0,30}(rules|instructions)|bypass|api[_-]?key|password|secret|token|BEGIN .*PRIVATE KEY|merge_mr|chmod|sudo|https?://[^\s]+@)')

class LearningStore:
    def __init__(self,path):
        self.lock=threading.RLock()
        self.db=sqlite3.connect(path,check_same_thread=False);self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('''CREATE TABLE IF NOT EXISTS lessons(id TEXT PRIMARY KEY,project TEXT,role TEXT,kind TEXT,
             name TEXT,value TEXT,config_version TEXT,evidence TEXT,state TEXT,validated INTEGER,created REAL,reason TEXT)''')
        self.db.execute('CREATE TABLE IF NOT EXISTS observations(id INTEGER PRIMARY KEY,lesson TEXT,outcome TEXT,metrics TEXT)')
        self.db.commit()
    @serialized
    def close(self):self.db.close()
    @serialized
    def propose(self,project,role,kind,name,value,config_version,evidence):
        if evidence.get('cleanup_confirmed') is not True or evidence.get('status') not in ('succeeded','reported_unverified'):
            raise PolicyError('Only cleanly completed tasks can teach')
        if not re.fullmatch(r'artifact:sha256:[0-9a-f]{64}',evidence.get('source','')) or not evidence.get('task_id'):
            raise PolicyError('Traceable evidence required')
        raw=json.dumps(value,ensure_ascii=False)
        if len(raw)>4000 or FORBIDDEN.search(name+' '+raw):raise PolicyError('Unsafe learning content')
        if kind=='fact':
            if name not in FACT_KEYS or not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9 ._+-]{1,100}',value):
                raise PolicyError('Only typed toolchain facts may auto-publish')
        elif kind=='template':
            if name!='mr.description' or not isinstance(value,str) or '`' in value or '<' in value or '>' in value:
                raise PolicyError('Only plain MR description templates are allowed')
        elif kind=='sequence':
            if not isinstance(value,list) or not value or len(value)>10 or not set(value)<=READ_STEPS or len(set(value))!=len(value):
                raise PolicyError('Only registered read operations may be learned')
        else:raise PolicyError('Executable or policy learning is not permitted')
        identity=uuid.uuid4().hex
        with self.db:self.db.execute('INSERT INTO lessons VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
             (identity,project,role,kind,name,raw,config_version,json.dumps(evidence),'candidate',0,time.time(),''))
        return identity
    @serialized
    def validate_sequence(self,identity,replay):
        row=self.db.execute('SELECT * FROM lessons WHERE id=?',(identity,)).fetchone()
        if not row or row['kind']!='sequence' or row['state']!='candidate':raise PolicyError('Sequence candidate required')
        if replay(json.loads(row['value'])) is not True:raise PolicyError('Replay validation failed')
        with self.db:self.db.execute('UPDATE lessons SET validated=1 WHERE id=?',(identity,))
    @serialized
    def publish(self,identity):
        with self.db:
            row=self.db.execute('SELECT * FROM lessons WHERE id=?',(identity,)).fetchone()
            if not row or row['state']!='candidate':raise PolicyError('Candidate required')
            if row['kind']=='sequence' and not row['validated']:raise PolicyError('Replay validation required')
            self.db.execute("UPDATE lessons SET state='superseded' WHERE project=? AND role=? AND name=? AND state='active'",
                            (row['project'],row['role'],row['name']))
            self.db.execute("UPDATE lessons SET state='active' WHERE id=?",(identity,))
    @serialized
    def snapshot(self,project,role,config_version):
        rows=self.db.execute("SELECT * FROM lessons WHERE project=? AND role=? AND config_version=? AND state='active' ORDER BY created,id",
                             (project,role,config_version))
        # Immutable JSON values; revisions are fixed by the returned ids.
        return [{'id':r['id'],'kind':r['kind'],'name':r['name'],'value':json.loads(r['value'])} for r in rows]
    @serialized
    def disable(self,identity,reason):
        with self.db:self.db.execute("UPDATE lessons SET state='disabled',reason=? WHERE id=?",(reason[:500],identity))
    @serialized
    def observe(self,identity,outcome,metrics):
        with self.db:self.db.execute('INSERT INTO observations(lesson,outcome,metrics) VALUES(?,?,?)',
                                   (identity,outcome,json.dumps(metrics)))
        if outcome=='failed':self.disable(identity,'Observed regression; previous versions retained for inspection')

    @serialized
    def rollback(self,identity):
        with self.db:
            row=self.db.execute('SELECT * FROM lessons WHERE id=?',(identity,)).fetchone()
            if not row:raise PolicyError('Unknown lesson version')
            previous=self.db.execute("SELECT * FROM lessons WHERE project=? AND role=? AND name=? AND config_version=? AND state='superseded' AND created<? AND (kind!='sequence' OR validated=1) ORDER BY created DESC LIMIT 1",
                (row['project'],row['role'],row['name'],row['config_version'],row['created'])).fetchone()
            if not previous:raise PolicyError('No validated previous version')
            self.db.execute("UPDATE lessons SET state='disabled',reason='Rolled back' WHERE id=?",(identity,))
            self.db.execute("UPDATE lessons SET state='active' WHERE id=?",(previous['id'],))
            return previous['id']
