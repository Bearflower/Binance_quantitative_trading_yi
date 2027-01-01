import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parent))
import retired165 as a
import runtime163 as r


class TestRetired(unittest.TestCase):
    def setUp(self):
        self.old = {'retired':['a'*64,'/retired','image','no','digest']}
        self.live = 'b'*64+' live running'
        self.line = 'a'*64+' retired exited'
        self.state = dict(Running=False,Status='exited',Restarting=False,Pid=0)
        self.proc = SimpleNamespace(returncode=1,stdout='[]',stderr=''.join(
            'Error response from daemon: No such container: '+v+'\n' for v in ('retired','a'*64)))

    def run_case(self,listing,identity=None):
        with patch.object(subprocess,'run',return_value=self.proc):
            return a.retired_state(self.old,listing,
                lambda cid:(identity or self.old['retired'],self.state),a.absent)

    def test_existing(self):
        self.assertEqual(self.run_case(self.live+'\n'+self.line),0)

    def test_removed(self):
        self.assertEqual(self.run_case(self.live),1)

    def test_wrong_state(self):
        for row in ('', self.line.replace('exited','running'),self.line.replace('retired','renamed'),
                    self.line.replace('a'*64,'c'*64),self.line+'\n'+self.line):
            with self.subTest(row=row),self.assertRaises(ValueError):self.run_case(row)
        for key,value in [('Running',True),('Pid',3),('Restarting',True)]:
            with patch.dict(self.state,{key:value}),self.assertRaises(ValueError):
                self.run_case(self.line)
        with self.assertRaises(ValueError):
            self.run_case(self.line,self.old['retired'][:-1]+['changed'])

    def test_docker_unavailable(self):
        for field,value in [('returncode',0),('stdout','[{}]'),('stderr','permission denied'),
                            ('stderr',self.proc.stderr.splitlines()[0]),('stderr','timeout')]:
            with patch.object(self.proc,field,value),self.assertRaises(ValueError):
                self.run_case(self.live)

    def test_archive_and_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            records={}
            for i in range(7):
                records[str(i)]=dict(Id=str(i)*64,Name='/'+str(i),Image='sha256:'+'a'*64,
                    Config=dict(Cmd=['run']),HostConfig={'RestartPolicy':{'Name':'no'}},
                    Mounts=[dict(Type='bind',Source='/data',Destination='/db',RW=False)])
            runtime=SimpleNamespace(doc=r.doc,identity=r.identity,
                m={'old':{k:r.identity(v) for k,v in records.items()}})
            def put(name,data):
                path=root/name
                path.write_bytes(data)
                path.chmod(0o600)
                return hashlib.sha256(data).hexdigest()
            pin=dict(images={records['0']['Image']:put('a'*64+'.tar',b'proof')},scripts={})
            def write():
                pin['roles']=put('roles.json',json.dumps(records).encode())
                put('pin',json.dumps(pin).encode())
            write()
            with patch.object(a,'VAULT',root),patch.object(a,'PIN',root/'pin'), \
                 patch.object(a,'UID',root.stat().st_uid):
                a.evidence(runtime)
                with patch.dict(records['0']['Mounts'][0],RW=True), self.assertRaises(ValueError):
                    write()
                    a.evidence(runtime)
                write()
                put('a'*64+'.tar',b'other')
                with self.assertRaises(ValueError):a.evidence(runtime)
                put('a'*64+'.tar',b'proof')
                (root/'roles.json').chmod(0o644)
                with self.assertRaises(ValueError):a.evidence(runtime)


if __name__=='__main__':
    unittest.main()
