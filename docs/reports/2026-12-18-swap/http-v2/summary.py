from statistics import median
from pathlib import Path
for journal in ('delete','wal'):
 lines=Path('http-'+journal+'.log').read_text().splitlines()
 assert len(lines)==24 and sum(l.startswith('PASS') for l in lines)==12
 for service in ('E455','V10'):
  group=[l.split(' ',4) for l in lines if l.startswith(service)]
  assert len({r[4] for r in group})==1
  for rev in ('old','new'):
   rows=[r for r in group if r[1]==rev]
   assert len(rows)==3
   print(journal,service,rev,median(float(r[2]) for r in rows),median(float(r[3]) for r in rows),max(float(r[3]) for r in rows))
