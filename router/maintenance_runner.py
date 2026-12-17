"""Maintenance uses the same isolated executor; no host shell or MR capability."""
from .isolated_worker import IsolatedWorker
from .execution import PolicyError

def maintenance_worker(command,task,run_dir,on_event):
    project=task['project']
    if project.get('mr_review') or set(project.get('policy',{}).get('actions',[]))-{'notify'}:
        raise PolicyError('Maintenance cannot inherit MR or notification grants')
    scoped={**task,'task_kind':'maintenance','role':'maintenance'}
    return IsolatedWorker(command,scoped,run_dir,on_event)

def diagnostic_snapshot(project=None):
    """Fixed local kernel queries only; no path traversal or user shell arguments."""
    from pathlib import Path
    import platform,time
    result={'observed_at':time.time(),'kernel':platform.release(),'host_id':platform.node(),'platform':platform.system()}
    for name in ('meminfo','loadavg','pressure/memory','pressure/io'):
        path=Path('/proc')/name
        try:
            with path.open() as stream:result[name]=stream.read(16384)
        except OSError:result[name]='unavailable'
    if project is not None:
        from .host_diagnostics import HostDiagnostics
        result['services']=HostDiagnostics(project).collect()
    return result

class MaintenanceIntake:
    """Dedicated maintenance thread. Authenticated transport supplies event identity."""
    def __init__(self,store,config):self.store=store;self.config=config
    def receive(self,event,request):
        import json
        c=self.config
        if (event.get('user_id') not in c['users'] or event.get('channel_id')!=c['channel_id']
            or event.get('root_id')!=c['root_id'] or not event.get('id')):
            raise PolicyError('Maintenance sender/channel/thread binding mismatch')
        if set(request)!={'operation','goal'} or request['operation'] not in ('diagnose','edit_project','test_project'):
            raise PolicyError('Maintenance operation not authorized; no deploy/merge/host shell fallback')
        if not isinstance(request['goal'],str) or not 1<=len(request['goal'])<=20000:raise PolicyError('Invalid maintenance request')
        key='maintenance:'+c['host_id']+':'+event['id']
        with self.store.transaction():
            existing=self.store.db.execute('SELECT id FROM tasks WHERE source_key=?',(key,)).fetchone()
            if existing:return self.store.get(existing[0])
            task=self.store.submit(c['project_id'],request['goal'],key,
              {'channel_id':c['channel_id'],'root_id':c['root_id'],'source_user_id':event['user_id'],'allow_questions':True},_maintenance=True)
            project={**task['project'],'task_kind':'maintenance','workflow':'maintenance',
                     'readonly_execution':request['operation']=='diagnose',
                     'maintenance_context':{'host_id':c['host_id'],'operation':request['operation'],
                         'source_event_id':event['id'],'deployment_authorized':False}}
            self.store.db.execute('UPDATE tasks SET project=? WHERE id=?',(json.dumps(project),task['id']))
            self.store.set_meta('maintenance.admission:'+task['id'],{'project_id':c['project_id'],'source_key':key,'event':event,'operation':request['operation'],'host_id':c['host_id']})
            self.store.event(task['id'],'maintenance_received',{'host_id':c['host_id'],'operation':request['operation']})
            return self.store.get(task['id'])


def maintenance_context(entry,request,head,observation):
    """Operator facts and fresh observations stay distinct from model claims."""
    configured=entry.get('maintenance_context',{})
    expected=configured.get('expected_hostname')
    if expected and observation.get('host_id')!=expected:
        raise PolicyError('Maintenance host identity mismatch')
    versions={alias:value.get('version',{'status':'unverified'}) for alias,value in observation.get('services',{}).items()}
    known=bool(versions) and all(v.get('status')=='process_reported' for v in versions.values())
    return {**configured,**request,'host_observation':observation,
        'source_sha':head,'runtime_version':'process_reported' if known else 'unverified','runtime_versions':versions,
        'config_version':entry['execution']['config_version'],
        'skill_version':entry['execution']['skill_version'],
        'allowed_operations':['diagnose','edit_project','test_project'],
        'environment':{'execution':'isolated Linux container','workspace':'/workspace',
            'skills':'/skills','evidence':'/evidence','host_shell':False},
        'diagnostic_scope':['meminfo','loadavg','pressure/memory','pressure/io','registered service state/logs/runtime version'],
        'deployment_authorized':False,
        'handoff_requirements':['Observed facts and their timestamp/source',
            'Distinguish checkout SHA from deployed version; unknown means unverified',
            'Record completed work, outstanding questions and evidence references',
            'State proposed patch, local checks and Linux checks still required',
            'Do not infer service recovery from communication or process exit']}
