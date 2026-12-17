"""Reuse the existing planner parser with a Runner-only transport."""
import json
import time
from .isolated_worker import IsolatedWorker
from .execution import PolicyError

class PlannerTransport:
    def __init__(self,registry,project_id):self.registry=registry;self.project_id=project_id
    def __call__(self,args,*,prompt,env,directory,timeout,cancel_event=None):
        entry=self.registry.entry(self.project_id)
        task={'id':directory.name,'attempt':1,'project_id':self.project_id,'goal':prompt,
              'original_user_goal':'Classify the authorized request without executing business actions',
              'task_kind':'learning','tools_disabled':True,'project':{'base_sha':entry.get('head'),'timeout':int(timeout)}}
        task['project']=self.registry.prepare(task)
        worker=IsolatedWorker([],task,directory/'execution',lambda *a:None)
        worker.start()
        while worker.result is None:
            if cancel_event is not None and cancel_event.is_set():worker.stop('Planning cancelled');break
            worker.poll()
            if worker.result is None:time.sleep(.2)
        result=worker.result
        if result.get('cleanup_confirmed') is not True or result['status'] not in ('succeeded','reported_unverified'):
            raise PolicyError('Isolated planner did not complete cleanly: '+result.get('summary',''))
        return json.dumps({'type':'result','result':worker.result_summary})

class ContextRequiredPlanner:
    def __init__(self,cancel_event=None):self.cancel_event=cancel_event
    def plan(self,goal,projects):
        return {'tasks':[],'clarification':'未配置隔离规划项目；请使用 /router run PROJECT_ID GOAL 明确项目，或由管理员登记 planning_project。未启动宿主模型进程。'}
