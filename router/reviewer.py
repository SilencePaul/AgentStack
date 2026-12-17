"""One independent read-only reviewer for an existing MR; no development Team."""
import copy
from .isolated_worker import IsolatedWorker
from .handoff import binding_note,consume,canonical,local_gate_allowed,staged_tree

class ReviewWorker:
    def __init__(self,command,task,run_dir,on_event,worker_factory=IsolatedWorker):
        self.task=copy.deepcopy(task);self.result=None;self.child=None
        self.factory=worker_factory;self.command=command;self.run_dir=run_dir;self.on_event=on_event
    def start(self):
        task=self.task;spec=task['project']['mr_review'];policy=task['project'].get('policy',{})
        instruction=('ROLE: reviewer. Read the actual diff and necessary context. Do not edit source, '
          'publish, create/merge MRs, or notify. Return one version-1 router-handoff JSON block with '
          'role=reviewer, task_id, attempt, mr{project_id,iid,head_sha,target}, verdict PASS/BLOCKED, '
          'author_items, technical_blockers, manual_items, checks, ci{state,sha,basis}, '
          'review{files:[relative reviewed paths],summary:concrete review explanation}. '
          'No prose verdict can substitute for that block. Report real code blockers separately from technical blockers. '
          'Copy the pinned identity values verbatim; block shape: {"version":1,"role":"reviewer",'
          '"task_id":"<pinned>","attempt":<pinned>,"mr":{"project_id":<pinned>,"iid":<pinned>,'
          '"head_sha":"<pinned>","target":"<pinned>"},"verdict":"PASS|BLOCKED","author_items":[],'
          '"technical_blockers":[],"manual_items":[],"checks":[{"name":"...","applicable":true,'
          '"command":"...","exit_code":0,"evidence":"...","sha":"<head>"}],'
          '"ci":{"state":"unknown","sha":null,"pipeline_id":null,"project_id":<pinned>,"basis":"..."},'
          '"review":{"files":["relative/path"],"summary":"..."}}. ')
        if policy.get('require_tests',True):instruction+='Use only this project’s configured checks; report missing required evidence. '
        else:instruction+='This project does not require CI or local replacement tests when no CI exists. Code review evidence is mandatory, tests are not. '
        if policy.get('required_checks'):
            instruction+=('The project requires these checks; report each one applicable with its raw '
                          'command and exit code: '+', '.join(policy['required_checks'])+'. ')
        if policy.get('ci_required') is False:
            instruction+=('This path has no CI gate ('+str(policy.get('ci_basis') or '')
                          +'); state the CI you actually read and never claim a pipeline you did not. ')
        task['goal']=instruction+'\n'+binding_note(task['id'],task['attempt'],spec,'/evidence/review.json')+'\nTASK DATA:\n'+task['goal']
        task['task_kind']='mr_review';task['role_tools']=['Read','Glob','Grep','Bash','Skill']
        self.child=self.factory(self.command,task,self.run_dir,self.on_event);self.child.start()
    def poll(self):
        if self.result:return self.result
        result=self.child.poll()
        if result is None:return None
        if result['status'] not in ('succeeded','reported_unverified'):
            self.result=result;return result
        raw=self.child.handoff_text or self.child.result_summary or ''
        view=consume(raw,task_id=self.task['id'],attempt=self.task['attempt'],mr=self.task['project']['mr_review'],required=True,
                     local_gate_allowed=local_gate_allowed(self.task['project']['mr_review']),
                     require_tests=self.task['project'].get('policy',{}).get('require_tests',True),
                     policy=self.task['project'].get('policy') or {},
                     tree=staged_tree(self.task.get('project')))
        valid=view['valid'] and view['verdict'] is not None
        # BLOCKED is a completed review that does not approve the MR; it is not an
        # execution failure and never counts as an admissible success.
        status=('reported_unverified' if valid and view['verdict']=='PASS' else
                'review_blocked' if valid and view['verdict']=='BLOCKED' else 'failed')
        self.result={**result,'status':status,'verdict':(view['verdict'] if valid else None),
                     'review_payload':canonical(view['payload']) if valid else '',
                     'summary':raw if valid else 'Invalid review handoff: '+str(view['errors']+view['pass_errors'])}
        return self.result
    def stop(self,reason,deadline=None):
        # The close-out budget is owned above this wrapper: dropping it here meant a
        # frozen Runner turned the 10s cancel into a 45s socket wait, and the unit was
        # SIGKILLed before the hold could be written.
        if self.child:self.child.stop(reason,deadline=deadline);self.result=self.child.result
        return self.result
