"""Versioned execution contracts. Policy comes from the operator, never model output."""
from dataclasses import dataclass, field, asdict
from pathlib import Path
import hashlib
import ipaddress
import json
import os
import re

class PolicyError(ValueError):
    pass

@dataclass(frozen=True)
class Limits:
    cpus: int = 2
    memory_bytes: int = 4 * 1024**3
    pids: int = 256
    workspace_bytes: int = 10 * 1024**3
    tmp_bytes: int = 512 * 1024**2
    log_bytes: int = 32 * 1024**2
    timeout: int = 1800

    def __post_init__(self):
        defaults = {'cpus':2,'memory_bytes':4*1024**3,'pids':256,
                    'workspace_bytes':10*1024**3,'tmp_bytes':512*1024**2,
                    'log_bytes':32*1024**2,'timeout':86400}
        for key, maximum in defaults.items():
            value = getattr(self, key)
            if type(value) is not int or not 0 < value <= maximum:
                raise PolicyError('Invalid resource limit: ' + key)

def checked_root(value):
    path = Path(value)
    if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
        raise PolicyError('Root must be an absolute, non-symlink directory')
    path = path.resolve(strict=True)
    if not path.is_dir() or path == Path('/') or path == Path.home() or len(path.parts) < 3:
        raise PolicyError('Unsafe execution root')
    if any(c in str(path) for c in ('\n', '\r', ',', ':')):
        raise PolicyError('Unsupported root syntax')
    return str(path)

def host_name(value):
    if not isinstance(value,str) or not re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?',value):
        raise PolicyError('An exact DNS hostname is required')
    try: ipaddress.ip_address(value)
    except ValueError: pass
    else: raise PolicyError('IP literals are not permitted')
    if '.' not in value or value.lower().endswith(('.localhost','.local')):
        raise PolicyError('Local hostnames are not permitted')
    return value.lower()

@dataclass(frozen=True)
class TaskEnvelope:
    task_id: str
    attempt: int
    kind: str
    project_id: str
    config_version: str
    authorization: tuple
    head: str
    workspace: str
    skills: str
    skill_version: str
    context_digest: str
    image: str
    allowed_hosts: tuple
    limits: Limits = field(default_factory=Limits)
    version: int = 1
    # Router-bound project policy: what this project requires of a review. It travels
    # in the envelope so the stack validates the same facts the Router decided with.
    policy: dict = field(default_factory=dict)
    # Router-bound MR identity (iid/base/head/project_id/target) for a review load.
    # It travels in the envelope so the stack validates the MR the Router dispatched
    # instead of a constant baked into the stack image.
    mr: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        d = dict(data)
        try:
            d['limits'] = Limits(**d.get('limits', {}))
            d['authorization'] = tuple(d['authorization'])
            d['allowed_hosts'] = tuple(host_name(h) for h in d['allowed_hosts'])
            d['policy'] = dict(d.get('policy') or {})
            d['mr'] = dict(d.get('mr') or {})
            e = cls(**d)
        except (TypeError, KeyError, ValueError) as exc:
            raise PolicyError('Incomplete execution envelope') from exc
        if (e.version != 1 or type(e.attempt) is not int or e.attempt < 1
                or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', e.task_id)
                or e.kind not in ('mr_review','development','maintenance','learning','prepare','checkpoint','delivery')):
            raise PolicyError('Invalid task identity or kind')
        if not all(isinstance(x,str) and x.strip() for x in (e.project_id,e.config_version,e.skill_version)):
            raise PolicyError('Missing versioned context')
        if not re.fullmatch(r'[0-9a-f]{40,64}',e.head) or not re.fullmatch(r'[0-9a-f]{64}',e.context_digest):
            raise PolicyError('Missing immutable SHA/context digest')
        if not re.fullmatch(r'[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64}',e.image):
            raise PolicyError('Execution image must be digest-pinned')
        if not set(e.authorization) <= {'read','edit','test'} or 'read' not in e.authorization:
            raise PolicyError('Executors may not hold business-side-effect grants')
        if e.kind == 'mr_review' and 'edit' in e.authorization:
            raise PolicyError('Reviewer must be read-only')
        checked_root(e.workspace);checked_root(e.skills)
        if e.workspace == e.skills:
            raise PolicyError('Skills and workspace must be separate')
        return e

    def to_dict(self):return asdict(self)
    @property
    def execution_id(self):
        raw=json.dumps(self.to_dict(),sort_keys=True,separators=(',',':')).encode()
        return 'as-' + hashlib.sha256(raw).hexdigest()[:32]

@dataclass(frozen=True)
class ExecutionHandle:
    execution_id: str
    container_id: str | None = None
    cursor: int = 0
    state: str = 'created'

@dataclass(frozen=True)
class ExecutionResult:
    status: str
    exit_code: int | None
    cleanup_confirmed: bool
    background_complete: bool
    reason: str = ''
    artifacts: tuple = ()
    metrics: dict = field(default_factory=dict)
    # The outcome the load actually produced, kept when cleanup is unproven so a
    # later, proof-bound cleanup check can restore it instead of inventing one.
    outcome: str = ''

    @property
    def admissible(self):
        return (self.status in ('succeeded','reported_unverified') and self.exit_code == 0
                and self.cleanup_confirmed and self.background_complete)

class BackgroundTasks:
    def __init__(self):
        self.pending=set();self.failed=set();self.unknown=False
    def observe(self,event):
        subtype=event.get('subtype')
        data=event.get('data') if isinstance(event.get('data'),dict) else event
        task_id=data.get('task_id') or data.get('taskId')
        if subtype == 'task_started':
            if task_id:self.pending.add(str(task_id))
            else:self.unknown=True
        elif subtype in ('task_completed','task_failed','task_cancelled','task_updated'):
            status=data.get('status')
            terminal=subtype in ('task_completed','task_failed','task_cancelled') or status in ('completed','failed','cancelled')
            if terminal and task_id:
                self.pending.discard(str(task_id))
                if subtype in ('task_failed','task_cancelled') or status in ('failed','cancelled'):
                    self.failed.add(str(task_id))
        result=event.get('toolUseResult')
        if isinstance(result,dict) and result.get('kind') == 'backgrounded':
            tid=result.get('taskId') or result.get('task_id')
            if tid:self.pending.add(str(tid))
            else:self.unknown=True
    @property
    def complete(self):return not (self.pending or self.failed or self.unknown)

def safe_environment(source=None):
    source=os.environ if source is None else source
    return {'PATH':source.get('PATH','/usr/bin:/bin'),'LANG':'C.UTF-8','HOME':'/tmp/home'}
