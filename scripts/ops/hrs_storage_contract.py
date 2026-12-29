"""Build a separate migration ACL and maintenance contract. Never edit pinned releases."""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NEW = (('trading','hrs_equity_parts','hrs_equity_evidence','equity-parts'),
       ('hrs','hrs_public_bodies','hrs_decision_evidence','public-bodies'))


def build(target):
    base = ROOT/'database/postgres'
    perms = json.loads((base/'permissions.json').read_text())
    scope = json.loads((base/'maintenance_scope.json').read_text())
    for schema, name, parent, migration in NEW:
        old, = (r for r in perms['objects'] if (r['schema'],r.get('name'))==(schema,parent))
        path = f'database/postgres/migrations/2026-12-14-hrs-{migration}.sql'
        if not (ROOT/path).is_file() or old['kind']!='table':
            raise ValueError('unexpected HRS contract')
        perms['objects'].append(dict(schema=schema,name=name,kind='table',owner=old['owner'],
                                     grants=old['grants'],required=True,migration_sources=[path]))
        scope.append(dict(schema=schema,name=name))
    target.mkdir(mode=0o700, exist_ok=False)
    for filename, obj in [('permissions.json',perms),('maintenance_scope.json',scope)]:
        (target/filename).write_text(json.dumps(obj,ensure_ascii=False,indent=2)+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target',type=Path)
    build(parser.parse_args().target)
