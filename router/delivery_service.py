"""Durable publication consumer; independent of model execution and notifications."""
import time
from .artifact_publisher import ArtifactPublisher
from .mr_manager import MRManager
from .execution import PolicyError

class DeliveryService:
 def __init__(self,store,registry,gitlab,runtime):
  self.store=store;self.registry=registry;self.gitlab=gitlab;self.publisher=ArtifactPublisher(registry.client,gitlab,runtime)
 def advance(self,key):
  item=self.store.meta(key)
  if not item or item['state']=='done':return item
  task=self.store.get(item['task_id'])
  if not task or task['attempt']!=item['attempt']:raise PolicyError('Delivery attempt changed')
  manager=MRManager(self.store);manager.authorize(task,'push_branch');manager.authorize(task,'create_mr')
  entry=self.registry.entry(task['project_id']);binding={'gitlab':entry['publication']}
  if item['state']=='queued':
   publication=self.publisher.prepare(task,binding,{'id':task['id']+'-'+str(task['attempt'])})
   item.update(publication=publication,state='prepared');self.store.set_meta(key,item)
  if item['state']=='prepared':
   manager.publish_change(task,binding,item['publication'],self.publisher)
   item['state']='pushed';self.store.set_meta(key,item)
  if item['state']=='pushed':
   mr=manager.ensure_mr(task,item['publication'],self.gitlab,'AgentStack '+task['id'],
      'Independent check evidence: '+item['publication']['evidence_digest'])
   # A new MR is independently reviewed by the existing ingress. Never reuse development PASS to merge.
   item.update(state='done',mr_iid=mr['iid']);self.store.set_meta(key,item)
   self.store.event(task['id'],'mr_published',{'iid':mr['iid'],'sha':item['publication']['sha']})
  return item
 def tick(self):
  with self.store.lock:keys=[r[0] for r in self.store.db.execute("SELECT key FROM metadata WHERE key LIKE 'delivery.intent:%'")]
  for key in keys:
   try:self.advance(key)
   except Exception as exc:self.store.set_meta('delivery.error:'+key,{'kind':type(exc).__name__,'observed_at':time.time()})

def enqueue_delivery(store,task,result):
 if not result.get('cleanup_confirmed') or not result.get('background_complete') or not result.get('delivery',{}).get('cleanup_confirmed'):raise PolicyError('Unclean delivery cannot be published')
 manager=MRManager(store);manager.authorize(task,'push_branch');manager.authorize(task,'create_mr')
 key='delivery.intent:'+task['id']+':'+str(task['attempt'])
 with store.transaction():
  if not store.meta(key):store.set_meta(key,{'task_id':task['id'],'attempt':task['attempt'],'state':'queued'})
 return key
