from pathlib import Path
from hashlib import sha256
import difflib
patch=[]
def get(name,expected):
    src=Path(name).read_bytes()
    assert sha256(src).hexdigest()==expected
    return src.decode()
def save(name,s):
    compile(s,name,'exec')
    Path('optimized',name).write_text(s)
    patch.extend(difflib.unified_diff(Path(name).read_text().splitlines(True),s.splitlines(True),'a/'+name,'b/'+name))
s=get('links15.py','67196f8d20390e53035a6d8a526bd99b53c89004cc795298c59a28582d4138a7')
s=s.replace('def read(root, k, start, end):','''def read(root, k, start, end):
    return dict(iter_days(root, k, start, end))


def iter_days(root, k, start, end):''').replace('        return {}\n    result = {}\n    with closing','        return\n    with closing').replace('            result[day] = p\n    return result','            yield day, p')
fold=s[s.index('    sums = defaultdict'):s.index('    for row, observed, meta in historic:')]
s=s.replace(fold,'').replace('    days = read(root, k, q.start, end)','    days = {}\n'+fold.replace('for p in days.values():','for day, p in iter_days(root, k, q.start, end):\n        require(day not in days)\n        days[day] = money(p["home"][2])').rstrip()).replace('sum(money(p["home"][2]) for p in days.values())','sum(days.values())').replace('done=read(root,k,q.start,q.end)','done={day for day, _ in iter_days(root,k,q.start,q.end)}')
a=s.index('        for day, sha, body in db.execute(')
b=s.index('            p = json.loads(body)',a)
c=s.index('            yield day, p',b)+len('            yield day, p')
from textwrap import dedent,indent
query=s[a:b].replace('for day, sha, body in db.execute(', 'rows = db.execute(').replace('        ):','        ).fetchall()')
s=s[:a]+'        # 在一次查询中取得一致的原始报文，释放读锁后再逐日解码。\n'+query+'    for day, sha, body in rows:\n'+indent(dedent(s[b:c]),'        ')+s[c:]
save('links15.py',s)
s=get('service.py','ba2725e80a65ccaf5d35d6deca6d782729b735b6ebe94e38317453a1cb089a00')
s=s.replace(' for day,p in live.read(V,k,start,latest).items():',' blocked=False\n  for day,p in live.iter_days(V,k,start,latest):\n   if blocked:continue').replace('    break\n   rows=', '    blocked=True\n    continue\n   rows=')
s=s.replace('def render():','''from concurrent.futures import Future
from threading import Lock
_guard=Lock()
_pending=None

def snapshot(path):
 # 只合并同时在途、输入完全相同的公开报表。完成即移除，不缓存后续请求。
 global _pending
 with _guard:
  owner=_pending is None
  if owner:_pending=Future()
  pending=_pending
 if owner:
  try:
   reports=render()
  except BaseException as exc:
   with _guard:_pending=None
   pending.set_exception(exc)
   raise
  else:
   with _guard:_pending=None
   pending.set_result(reports)
 return pending.result()[path]

def render():''').replace('else:data=render()[url.path]','else:data=snapshot(url.path)')
save('service.py',s)
Path('adwatch-memory.patch').write_text(''.join(patch))
