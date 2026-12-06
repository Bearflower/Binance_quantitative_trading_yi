"""精确接替行情采集器与 HRS 镜像，复用既有 HRS boot 和原子回退门禁。"""
import importlib.util,json,re,sys,time
from pathlib import Path
from datetime import datetime
BUNDLE=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(BUNDLE))

def load(path,name):
 spec=importlib.util.spec_from_file_location(name,BUNDLE/path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def main():
 source,images_json,number,run_id,attempt=sys.argv[1:]
 images=json.loads(images_json)
 if set(images)!={'hrs'}:raise ValueError('exact one-service scope required')
 day5=load('deployment/daily-dec5/activate.py','daily6_guard');d=day5.load_driver()
 plan=json.loads((BUNDLE/'deployment/journal-bounds/plan.json').read_text())
 d.PLAN_RELATIVE='deployment/journal-bounds/plan.json';d.STATE_PREFIX='journal-bounds-'
 state=d.ROOT/'.releases'/('journal-bounds-'+source)
 original=d.verify_predecessor
 def verify(old,spec):
  day5.check_predecessor(old,spec);original(old,spec)
  if spec.get('guard_files'):d.require(d.sources(old['Id'],spec['guard_files'])==spec['guard_files'],'HRS guard drift')
 d.verify_predecessor=verify
 def business(row,state):
  name=row['spec']['name'];started=datetime.fromisoformat(d.inspect(row['new_id'])['State']['StartedAt'].replace('Z','+00:00'))
  if row['spec'].get('guard_files'):
   d.require(d.sources(row['new_id'],row['spec']['guard_files'])==row['spec']['guard_files'],'preserved runtime guard drift')
  if name=='hrs':
   day5.generation(d,row['new_id'],state)
 d.verify_business=business
 original_registry=d.registry_check
 def registry(value):
  for row in getattr(d,'_rollback_rows',[]):
   if row.get('rollback_replacement')and not any(e['id']==row['old']['Id']for e in value['entries']):
    sys.path.insert(0,'/root/inspection');from inspection_container_inventory import lifecycle_entry
    value['entries'].append(lifecycle_entry(d.inspect(row['old']['Id']),successor=row['spec']['container'],lifecycle='retired',reason='原镜像已由新启动身份恢复，原 boot 历史保留',evidence=str(state/'rollback.json')))
  return original_registry(value)
 d.registry_check=registry
 retire=d.register_retirements
 d.register_retirements=lambda rows,state,success:retire(rows if success else[r for r in rows if not r.get('removed_unused_candidate')],state,success)
 def rollback(rows,activated,state,source):
  d._rollback_rows=rows;return day5.rollback(d,rows,activated,state,source)
 d.rollback_targets=rollback
 sys.argv=[sys.argv[0],source,images['hrs'],images['hrs'],number,run_id,attempt]
 d.main(images=images)

if __name__=='__main__':main()
