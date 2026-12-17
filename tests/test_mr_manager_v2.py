import tempfile,unittest,json
from pathlib import Path
from router.store import Store
from router.mr_manager import MRManager
from router.handoff import canonical
class MRTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.s=Store(self.root/'s.db')
        self.s.add_project('hr',str(self.root));self.task=self.s.submit('hr','review')
        self.mr={'project_id':2080,'iid':1,'head':'a'*40,'target':'dev'}
        self.task['attempt']=1
        self.task['project'].update(mr_review=self.mr,policy={'version':1,'actions':['merge_mr'],'require_tests':False})
        self.manager=MRManager(self.s)
    def tearDown(self):self.s.close();self.tmp.cleanup()
    def result(self):
        body={'version':1,'role':'reviewer','task_id':self.task['id'],'attempt':self.task['attempt'],
              'mr':{'project_id':2080,'iid':1,'head_sha':'a'*40,'target':'dev'},'verdict':'PASS',
              'author_items':[],'technical_blockers':[],'manual_items':[],'checks':[],
              'ci':{'state':'not-applicable-verified','basis':'Project has no CI','sha':'a'*40},
              'review':{'files':['src/a.py'],'summary':'Read actual diff, no blockers'}}
        return {'status':'reported_unverified','cleanup_confirmed':True,'background_complete':True,
                'review_payload':canonical(body)}
    def test_hr_review_without_test_gate_can_be_admitted(self):
        receipt=self.manager.apply_review_result(self.task,self.result())
        self.assertEqual(receipt['verdict'],'PASS')
    def test_failure_text_or_unclean_execution_never_admitted(self):
        for change in ({'status':'failed','summary':'ROUTER_REVIEW: PASS'}, {'cleanup_confirmed':False},
                       {'background_complete':False},{'review_payload':'ROUTER_REVIEW: PASS'}):
            with self.subTest(change=change),self.assertRaises(ValueError):
                self.manager.apply_review_result(self.task,{**self.result(),**change})
    def test_policy_does_not_allow_merge_by_default(self):
        self.task['project']['policy']['actions']=[]
        with self.assertRaises(ValueError):self.manager.authorize(self.task,'merge_mr')
    def test_stale_sha_rejected(self):
        result=self.result();self.task['project']['mr_review']['head']='b'*40
        with self.assertRaises(ValueError):self.manager.apply_review_result(self.task,result)
    def test_create_timeout_reconciles_before_second_create(self):
        class API:
            def __init__(self):self.saved=None;self.creates=0
            def find_mr(self,*a):return self.saved
            def create_mr(self,p,b,t,title,body):
                self.creates+=1;self.saved={'iid':2,'project_id':p,'source_project_id':p,'source_branch':b,'target_branch':t,'sha':'a'*40};raise TimeoutError()
        api=API();self.task['project']['policy']['actions']=['create_mr']
        pub={'branch':'codex/task','sha':'a'*40,'target':'dev','project_id':2080}
        with self.assertRaises(TimeoutError):self.manager.ensure_mr(self.task,pub,api,'title','body')
        mr=self.manager.ensure_mr(self.task,pub,api,'title','body')
        self.assertEqual(mr['iid'],2);self.assertEqual(api.creates,1)

    def test_other_repository_mr_cannot_satisfy_create_recovery(self):
        class API:
            def find_mr(self,*a):return {'iid':2,'project_id':999,'source_project_id':999,'source_branch':'codex/task','target_branch':'dev','sha':'a'*40}
        self.task['project']['policy']['actions']=['create_mr']
        with self.assertRaisesRegex(ValueError,'identity'):
            self.manager.ensure_mr(self.task,{'branch':'codex/task','sha':'a'*40,'target':'dev','project_id':2080},API(),'title','body')
    def test_merge_admission_cannot_be_rebound_to_another_mr(self):
        self.manager.apply_review_result(self.task,self.result())
        intent={'admission_version':1,'sha':'a'*40,'iid':2,'project_id':2080,'target':'dev'}
        with self.assertRaisesRegex(ValueError,'admission'):
            self.manager.advance_merge(self.task,'key',intent,{},None)

    def test_revoked_current_grant_overrides_task_snapshot(self):
        class Registry:
            def current_policy(self,project):return {'version':1,'actions':[],'paused':True}
        self.s.project_registry=Registry()
        with self.assertRaises(ValueError):self.manager.authorize(self.task,'merge_mr')
    def test_update_requires_bound_iid_before_any_read_or_write(self):
        self.task['project']['policy']['actions']=['update_mr']
        class API:
            def mr(self,iid):raise AssertionError('must reject identity before read')
        with self.assertRaisesRegex(ValueError,'identity'):
            self.manager.update_mr(self.task,API(),999,'title')

    def test_merge_only_grant_does_not_restore_title_or_post_note(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from router.gitlab_mr_merge import advance
        class API:
            def __init__(self):self.merged=[]
            def mr(self,iid):return {'title':'Renamed by author'}
            def update_title(self,*args):raise AssertionError('No update grant')
            def note(self,*args):raise AssertionError('No notify grant')
            def merge(self,*args):self.merged.append(args)
        api=API();cfg=SimpleNamespace(app_teams={'hr':{}},baseline='dev')
        intent={'iid':1,'sha':'a'*40,'target':'dev','app_key':'hr','stage':'merging','source_key':'scope',
                'admission_version':1,'actions':['merge_mr'],'mr_title':'Original'}
        with patch('router.gitlab_mr_merge._gate_status',return_value=('merge','checked')):
            advanced=advance(self.s,'scope',intent,cfg,api)
        self.assertEqual(advanced['stage'],'awaiting_dev_pipeline')
        self.assertEqual(len(api.merged),1)
