import tempfile,unittest,json
from pathlib import Path
from router.execution import TaskEnvelope,PolicyError
from router.container_runner import ContainerRunner

class Backend:
    def __init__(self):self.calls=[];self.running=False;self.empty=True
    def preflight(self,e):return {'rootless':True,'cgroup':True,'quota':True,'network':True}
    def create(self,e,prompt):self.calls.append('create');return 'cid'
    def start(self,cid):self.calls.append('start');self.running=True
    def inspect(self,cid):return {'running':self.running,'exit_code':0,'oom':False}
    def logs(self,cid,limit):return b'{"type":"result","result":"done"}\n'
    def stop(self,cid):self.running=False
    def cleanup(self,cid):return self.empty

class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve()
        for n in ('work','skills'): (self.root/n).mkdir()
        self.data=dict(task_id='a'*32,attempt=1,kind='mr_review',project_id='hr',config_version='1',
          authorization=['read'],head='b'*40,workspace=str(self.root/'work'),skills=str(self.root/'skills'),
          skill_version='1',context_digest=__import__('hashlib').sha256(b'prompt').hexdigest(),image='image@sha256:'+'c'*64,allowed_hosts=[])
        self.e=TaskEnvelope.from_dict(self.data);self.b=Backend()
        self.r=ContainerRunner(self.root/'state.db',self.b)
    def tearDown(self):self.r.close();self.tmp.cleanup()
    def test_start_retry_does_not_duplicate_container(self):
        a=self.r.start(self.e,'prompt');b=self.r.start(self.e,'prompt')
        self.assertEqual(a,b);self.assertEqual(self.b.calls,['create','start'])
    def test_cleanup_unproven_survives_restart_and_blocks_next_task(self):
        h=self.r.start(self.e,'prompt');self.b.running=False;self.b.empty=False
        result=self.r.collect(h['execution_id'])
        self.assertEqual(result['status'],'cleanup_unproven')
        self.r.close();self.r=ContainerRunner(self.root/'state.db',self.b)
        other=TaskEnvelope.from_dict({**self.data,'task_id':'z'*32})
        with self.assertRaises(PolicyError):self.r.start(other,'prompt')
    def test_background_unfinished_cannot_succeed(self):
        h=self.r.start(self.e,'prompt');self.b.running=False
        self.b.logs=lambda *a:b'{"type":"system","subtype":"task_started","task_id":"left"}\n'
        result=self.r.collect(h['execution_id'])
        self.assertEqual(result['status'],'failed');self.assertTrue(result['cleanup_confirmed'])
    def test_cancel_is_idempotent_and_not_success(self):
        h=self.r.start(self.e,'prompt');a=self.r.cancel(h['execution_id']);b=self.r.cancel(h['execution_id'])
        self.assertEqual(a,b);self.assertEqual(a['status'],'cancelled')
    def test_context_tampering_rejected_before_start(self):
        with self.assertRaises(PolicyError):self.r.start(self.e,'different')
        self.assertFalse(self.b.calls)
    def test_unavailable_preflight_does_not_launch(self):
        self.b.preflight=lambda e: {'quota':False}
        with self.assertRaises(PolicyError):self.r.start(self.e,'prompt')
        self.assertFalse(self.b.calls)

    def test_watchdog_expires_disconnected_execution(self):
        h=self.r.start(self.e,'prompt')
        self.r.db.execute('UPDATE executions SET started=0');self.r.db.commit()
        self.r.watchdog_tick()
        self.assertFalse(self.b.running)
        self.assertEqual(self.r.collect(h['execution_id'])['status'],'timed_out')
