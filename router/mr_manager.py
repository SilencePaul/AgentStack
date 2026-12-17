"""Deterministic MR lifecycle. Model output is evidence, never an action grant."""
import hashlib
import json
from .execution import PolicyError
from .handoff import consume, local_gate_allowed, staged_tree

ACTIONS={'push_branch','create_mr','update_mr','merge_mr','notify'}

class MRManager:
    def __init__(self,store):self.store=store
    def authorize(self,task,action):
        from .business_grant import task_grant
        registry=getattr(self.store,'project_registry',None)
        if self.store.meta('harness.state_version')==1 and registry is None:
            raise PolicyError('Current authoritative project policy required')
        policy=registry.current_policy(task['project_id']) if registry else (task['project'].get('policy') or {})
        if policy.get('version')!=1 or action not in ACTIONS:
            raise PolicyError('Project authorization missing: '+action)
        if policy.get('paused',False):raise PolicyError('Project business execution is paused')
        grant=task_grant(task,action)
        if grant:
            # One explicitly authorised task may merge/notify for its own pinned MR
            # only; the project-wide policy stays read-only for every other task.
            return {**policy,'actions':list(grant['actions']),'authorization':'task-business-grant'}
        if action not in policy.get('actions',[]):
            raise PolicyError('Project authorization missing: '+action)
        return policy
    def request_review(self,task):
        project=task['project'];spec=project.get('mr_review')
        if not spec:raise PolicyError('MR identity required')
        return {**task,'task_kind':'mr_review'}
    def apply_review_result(self,task,result):
        if (result.get('status') not in ('succeeded','reported_unverified')
            or result.get('cleanup_confirmed') is not True or result.get('background_complete') is not True):
            raise PolicyError('Review execution is not cleanly complete')
        spec=task['project'].get('mr_review') or {}
        policy=task['project'].get('policy') or {}
        if policy.get('version')!=1:raise PolicyError('Versioned project policy required')
        # The project policy bound to this task decides what counts as evidence (a
        # project with no CI gate may pass on code review); the validator is not relaxed,
        # it is given the policy the snapshot already carries.
        view=consume(result.get('review_payload',''),task_id=task['id'],attempt=task['attempt'],mr=spec,
                     required=True,local_gate_allowed=local_gate_allowed(spec),
                     require_tests=policy.get('require_tests',True),policy=policy,
                     tree=staged_tree(task.get('project')))
        if not view['valid'] or not view['verdict']:raise PolicyError('Invalid or unevidenced review handoff')
        if view['payload'].get('role')!='reviewer':raise PolicyError('Independent reviewer evidence required')
        receipt={'version':1,'task_id':task['id'],'attempt':task['attempt'],'mr':view['mr'],
                 'verdict':view['verdict'],'payload':view['payload'],'local_gate':view.get('local_gate')}
        self.store.set_meta('mr.review:'+task['id'],receipt)
        return receipt
    def queue_merge(self,task,result):
        self.authorize(task,'merge_mr')
        receipt=self.apply_review_result(task,result)
        if receipt['verdict']!='PASS':return None
        from .gitlab_mr_merge import submit_intent
        spec=task['project']['mr_review']
        policy=task['project'].get('policy') or {}
        intent=dict(iid=spec['iid'],sha=spec['head'],target=spec['target'],project_id=spec.get('project_id'),
                    team_id=spec.get('team_id'),app_key=spec.get('app_key'),mr_title=spec.get('mr_title',''),
                    web_url=spec.get('web_url',''),
                    reply=task.get('reply_to') or {},task_id=task['id'],local_gate=result.get('local_gate'),
                    admission_version=1,review_attempt=task['attempt'],actions=policy['actions'])
        from .business_grant import task_grant
        grant=task_grant(task,'merge_mr')
        if grant:
            # The bound author and the declared CI basis travel with the intent so the
            # merge gate re-checks them live; nothing here is trusted from prose.
            intent.update(author=grant['author'], actions=list(grant['actions']),
                          ci_policy={'required':bool(policy.get('ci_required',True)),
                                     'basis':str(policy.get('ci_basis') or '')[:300]})
        submit_intent(self.store,task['source_key'],intent)
        return intent
    def publish_change(self,task,binding,publication,publisher):
        self.authorize(task,'push_branch')
        if not publication.get('sha') or not publication.get('branch'):raise PolicyError('Publication identity missing')
        return publisher.push(task,binding,publication)
    def ensure_mr(self,task,publication,client,title,description):
        self.authorize(task,'create_mr')
        p=publication
        for lesson in task['project'].get('learning_snapshot',{}).get('mr',[]):
            if lesson['kind']=='template' and lesson['name']=='mr.description':
                from .learning_replay import render_template
                description=render_template(lesson['value'],{'summary':title,'validation':description,'evidence':p.get('evidence_digest','See attached task evidence')})
        identity=[task['id'],p['project_id'],p['branch'],p['target'],p['sha']]
        key='mr.publish:'+hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        # Serialize find/create and persist uncertainty before the API call.
        with self.store.transaction():
            saved=self.store.meta(key)
            mr=client.find_mr(p['project_id'],p['branch'],p['target'])
            if mr is None:
                if saved and saved['state'] in ('creating','created'):
                    raise PolicyError('MR creation outcome uncertain; reconcile before retry')
                self.store.set_meta(key,{'state':'creating','identity':identity})
        if mr is None:
            mr=client.create_mr(p['project_id'],p['branch'],p['target'],title,description)
        if (mr.get('source_branch')!=p['branch'] or mr.get('target_branch')!=p['target'] or mr.get('sha')!=p['sha']
            or str(mr.get('project_id'))!=str(p['project_id'])
            or str(mr.get('source_project_id'))!=str(p.get('source_project_id',p['project_id']))):
            raise PolicyError('MR readback identity mismatch')
        self.store.set_meta(key,{'state':'created','identity':identity,'iid':mr['iid']})
        return mr
    def update_mr(self,task,client,iid,title):
        self.authorize(task,'update_mr')
        expected=task['project']['mr_review']
        if str(iid)!=str(expected['iid']):raise PolicyError('MR identity mismatch before update')
        live=client.mr(iid)
        if str(live.get('project_id'))!=str(expected['project_id']):raise PolicyError('MR project identity mismatch before update')
        if live.get('sha')!=expected['head'] or live.get('target_branch')!=expected['target']:
            raise PolicyError('MR changed before update')
        client.update_title(iid,title)
        result=client.mr(iid)
        if result.get('title')!=title:raise PolicyError('MR title readback failed')
        return result
    def advance_merge(self,task,source_key,intent,cfg,client,**kwargs):
        self.authorize(task,'merge_mr')
        receipt=self.store.meta('mr.review:'+task['id'])
        if (intent.get('admission_version')!=1 or not receipt or receipt['verdict']!='PASS'
            or receipt['attempt']!=task['attempt'] or receipt['mr']['head_sha']!=intent['sha']
            or any(str(receipt['mr'].get(k))!=str(intent.get(k)) for k in ('iid','project_id','target'))
            or any(str(task['project']['mr_review'].get(k))!=str(intent.get(k)) for k in ('iid','project_id','target'))
            or task['project']['mr_review'].get('head')!=intent['sha']):
            raise PolicyError('Missing current independent-review admission')
        from .gitlab_mr_merge import advance
        manager=self
        class AuthorizedClient:
            def __getattr__(self,name):return getattr(client,name)
            def merge(self,*args,**options):
                manager.authorize(task,'merge_mr');return client.merge(*args,**options)
            def update_title(self,*args,**options):
                manager.authorize(task,'update_mr');return client.update_title(*args,**options)
            def note(self,*args,**options):
                manager.authorize(task,'notify');return client.note(*args,**options)
        intent={**intent,'actions':self.authorize(task,'merge_mr')['actions']}
        return advance(self.store,source_key,intent,cfg,AuthorizedClient(),**kwargs)
