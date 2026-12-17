"""Learning lifecycle owned by Router; learned data cannot write policy files."""
import hashlib,json,re
from .execution import PolicyError

ROLES=('developer','reviewer','tester','lead-plan','lead-report','mr','maintenance')
class LearningLifecycle:
    def __init__(self,store):self.store=store
    def snapshot(self,project,config_version):
        return {role:self.store.snapshot(project,role,config_version) for role in ROLES}
    def complete(self,task,result):
        project=task['project'];version=project.get('execution',{}).get('config_version')
        if not version:return []
        metrics=result.get('execution_result',{}).get('metrics',{})
        for lessons in project.get('learning_snapshot',{}).values():
            for lesson in lessons:self.store.observe(lesson['id'],result['status'],metrics)
        if result.get('cleanup_confirmed') is not True or result.get('background_complete') is not True:return []
        # Terminal reports can propose data; actual publication remains typed/replayed.
        if result['status'] not in ('succeeded','reported_unverified'):return []
        candidates=result.get('learning_candidates',[])
        if not isinstance(candidates,list) or len(candidates)>5:raise PolicyError('Learning candidate limit')
        digest=hashlib.sha256(json.dumps(result,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        evidence={'task_id':task['id'],'cleanup_confirmed':True,'status':result['status'],'source':'artifact:sha256:'+digest}
        ids=[]
        for candidate in candidates:
            if not isinstance(candidate,dict) or not {'project_id','config_version','role','kind','name','value'}<=set(candidate):
                raise PolicyError('Malformed learning candidate')
            if candidate.get('project_id')!=task['project_id'] or candidate.get('config_version')!=version:
                raise PolicyError('Cross-project or expired lesson')
            role=candidate.get('role')
            if role not in ROLES:raise PolicyError('Unknown learning role')
            key=self.store.propose(task['project_id'],role,candidate['kind'],candidate['name'],candidate['value'],version,evidence)
            ids.append(key)
            # Auto-publication needs independently observed facts, not model claims.
            verified=project.get('verified_toolchain',{})
            if candidate['kind']=='fact' and verified.get(candidate['name'])==candidate['value']:
                self.store.publish(key)
            elif candidate['kind']=='sequence':
                from .learning_replay import replay_sequence
                fixtures=project.get('learning_replay',[])
                baseline=project.get('learning_baseline',[])
                if replay_sequence(baseline,candidate['value'],fixtures,project_id=task['project_id'],config_version=version):
                    self.store.validate_sequence(key,lambda steps:replay_sequence(baseline,steps,fixtures,project_id=task['project_id'],config_version=version))
                    self.store.publish(key)
            elif candidate['kind']=='template' and role=='mr':
                from .learning_replay import validate_template
                if validate_template(candidate['value']):self.store.publish(key)
        return ids
