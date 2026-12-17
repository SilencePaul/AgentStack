"""Replay only registered pure queries over immutable observations; never run learned code."""
import json,re,string
from .learning import READ_STEPS
DEPENDENCIES={'inspect_mr':{'inspect_project'},'inspect_head':{'inspect_mr'},'inspect_diff':{'inspect_head'},'inspect_ci':{'inspect_head'}}

def replay_sequence(baseline,candidate,fixtures,*,project_id,config_version):
 if not baseline or not candidate or not fixtures or not set(baseline)<=READ_STEPS or not set(candidate)<=READ_STEPS:return False
 # No omission of required evidence, even when the removed check seemed redundant.
 if set(baseline)!=set(candidate) or len(candidate)>len(baseline):return False
 seen=set()
 for step in candidate:
  if not DEPENDENCIES.get(step,set())<=seen:return False
  seen.add(step)
 for case in fixtures:
  if case.get('project_id')!=project_id or case.get('config_version')!=config_version:return False
  observations=case.get('observations',{})
  if not set(baseline)<=set(observations):return False
  before={step:observations[step] for step in baseline};after={step:observations[step] for step in candidate}
  if json.dumps(before,sort_keys=True)!=json.dumps(after,sort_keys=True):return False
 return True

def validate_template(value):
 if not isinstance(value,str) or len(value)>2000:return False
 try:
  parsed=list(string.Formatter().parse(value))
  fields=[field for _,field,_,_ in parsed if field is not None]
  if sorted(fields)!=['evidence','summary','validation']:return False
  if any(spec or conv for _,_,spec,conv in parsed):return False
  literals=' '.join(lit for lit,_,_,_ in parsed)
  return not re.sub(r'Summary|Validation|Evidence|摘要|验证|证据|[\s#:\-：]','',literals)
 except ValueError:return False

def render_template(template,fields):
 if not validate_template(template):raise ValueError('Unvalidated description template')
 return template.format(**{key:str(fields[key]) for key in ('summary','validation','evidence')})
