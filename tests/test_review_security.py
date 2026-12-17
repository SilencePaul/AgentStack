import tempfile,unittest,hashlib,json
from pathlib import Path
from router.execution import TaskEnvelope,PolicyError
from router.container_runner import ContainerRunner
from router.learning_lifecycle import LearningLifecycle
from router.learning import LearningStore
from test_container_runner import Backend
class Findings(unittest.TestCase):
 def test_generic_start_cannot_inject_preparation_prompt(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d).resolve();(root/'work').mkdir();(root/'skills').mkdir()
   e=TaskEnvelope.from_dict(dict(task_id='t',attempt=1,kind='prepare',project_id='hr',config_version='1',authorization=['read','edit'],head='a'*40,workspace=str(root/'work'),skills=str(root/'skills'),skill_version='1',context_digest=hashlib.sha256(b'evil').hexdigest(),image='image@sha256:'+'a'*64,allowed_hosts=[]))
   r=ContainerRunner(root/'db',Backend());self.addCleanup(r.close)
   with self.assertRaisesRegex(PolicyError,'dedicated'):r.start(e,'evil')
 def test_preflight_has_durable_hold_before_external_probe(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d).resolve();(root/'work').mkdir();(root/'skills').mkdir()
   e=TaskEnvelope.from_dict(dict(task_id='t',attempt=1,kind='mr_review',project_id='hr',config_version='1',authorization=['read'],head='a'*40,workspace=str(root/'work'),skills=str(root/'skills'),skill_version='1',context_digest=hashlib.sha256(b'prompt').hexdigest(),image='image@sha256:'+'a'*64,allowed_hosts=[]))
   b=Backend();r=ContainerRunner(root/'db',b);self.addCleanup(r.close)
   def probe(e):
    row=r.db.execute('SELECT state FROM executions WHERE id=?',(e.execution_id,)).fetchone()
    self.assertIsNotNone(row)
    raise TimeoutError('control lost')
   b.preflight=probe
   with self.assertRaises(TimeoutError):r.start(e,'prompt')
   self.assertEqual(r._row(e.execution_id)['state'],'cleanup_unproven')
 def test_malformed_learned_candidate_is_policy_error(self):
  with tempfile.TemporaryDirectory() as d:
   s=LearningStore(Path(d)/'learning');self.addCleanup(s.close)
   task={'id':'t','project_id':'hr','project':{'execution':{'config_version':'v1'}}}
   result={'status':'reported_unverified','cleanup_confirmed':True,'background_complete':True,'learning_candidates':[None]}
   with self.assertRaises(PolicyError):LearningLifecycle(s).complete(task,result)
