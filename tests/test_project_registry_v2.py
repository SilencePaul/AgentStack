import tempfile,unittest
from pathlib import Path
from router.project_registry import ProjectRegistry
from router.execution import PolicyError
class RegistryTests(unittest.TestCase):
 def config(self):return {'version':1,'runner_socket':'/run/agentstack/runner.sock','projects':{'hr':{'policy':{'version':1,'actions':['merge_mr','notify'],'require_tests':False},'execution':{'config_version':'1'},'workflow':'mr_review'}}}
 def test_configuration_is_a_snapshot_and_d365_remains_paused(self):
  cfg=self.config();cfg['projects']['d365-nano']={'policy':{'version':1,'actions':[]},'execution':{},'workflow':'mr_review'}
  r=ProjectRegistry(cfg);cfg['projects']['hr']['policy']['actions'].append('create_mr')
  self.assertNotIn('create_mr',r.entry('hr')['policy']['actions'])
  self.assertTrue(r.entry('d365-nano')['policy']['paused'])
 def test_unknown_actions_rejected(self):
  cfg=self.config();cfg['projects']['hr']['policy']['actions']=['shell_root']
  with self.assertRaises(PolicyError):ProjectRegistry(cfg)
