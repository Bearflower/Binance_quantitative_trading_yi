"""HRS-only flattening preserves filesystem/config and never runs an image."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tarfile

import pytest

SOURCE='a'*40
REPO='ghcr.io/bearflower/trading-hrs'
PARENT=REPO+'@sha256:'+'b'*64
BASE=REPO+'@sha256:'+'c'*64
TAG=REPO+':risk-watermark-'+SOURCE+'-123-1-hrs-flat'
FILES=('ai_tuner/monitor/evidence_jobs.py','ai_tuner/monitor/risk_incidents.py','scripts/collect_execution_facts.py','scripts/continuous_execution_facts.py')

def receipt():
    return dict(name='hrs',repository=REPO,base=BASE,source=SOURCE,deploy_id='00000101',hashes={p:hashlib.sha256(b'# source\n').hexdigest() for p in FILES})


def layer(path, *, mode=0o640, capability='AQAAAA==', duplicate=False):
    with tarfile.open(path,'w',format=tarfile.PAX_FORMAT) as out:
        for name,data in [('app/VERSION',('GIT_SHA='+SOURCE+'\nDEPLOY_ID=00000101\n').encode()),('app/data',b'facts')]+[('app/'+name,b'# source\n') for name in FILES]:
            entry=tarfile.TarInfo(name);entry.size=len(data);entry.mode=mode;entry.uid=1001;entry.gid=1002;entry.mtime=100
            if name=='app/data':entry.pax_headers={'SCHILY.xattr.security.capability':capability}
            out.addfile(entry,io.BytesIO(data))
        link=tarfile.TarInfo('app/link');link.type=tarfile.SYMTYPE;link.linkname='/app/data';out.addfile(link)
        hard=tarfile.TarInfo('app/hard');hard.type=tarfile.LNKTYPE;hard.linkname='app/data';hard.mode=mode;hard.uid=1001;hard.gid=1002;hard.mtime=100
        hard.pax_headers={'SCHILY.xattr.security.capability':capability};out.addfile(hard)
        if duplicate:
            entry=tarfile.TarInfo('./app/data');entry.size=0;out.addfile(entry)
    return path


def image_config():
    return dict(architecture='amd64',os='linux',created='2026-12-07T00:00:00Z',
        config=dict(User='1001',Env=['K=V'],Cmd=['python','main.py'],Entrypoint=['/entry'],WorkingDir='/app',
            Volumes={'/logs':{}},Healthcheck={'Test':['CMD','true'],'Interval':123},StopSignal='SIGTERM',
            OnBuild=['RUN true'],Labels={'org.opencontainers.image.revision':SOURCE},ExposedPorts={'80/tcp':{}}),
        rootfs={'type':'layers','diff_ids':['sha256:'+'d'*64,'sha256:'+'e'*64]},
        history=[{'created_by':'before'},{'created_by':'patch'}])


def saved_image(path,config):
    encoded=json.dumps(config).encode();name=hashlib.sha256(encoded).hexdigest()+'.json'
    with tarfile.open(path,'w') as out:
        for filename,data in [(name,encoded),('manifest.json',json.dumps([dict(Config=name,RepoTags=[],Layers=['one/layer.tar','two/layer.tar'])]).encode()),('one/layer.tar',b'one'),('two/layer.tar',b'two')]:
            entry=tarfile.TarInfo(filename);entry.size=len(data);out.addfile(entry,io.BytesIO(data))
    return path


def test_tree_fidelity_detects_modes_ownership_links_and_pax(tmp_path):
    from scripts.flatten_release_image import filesystem_proof
    original=filesystem_proof(layer(tmp_path/'a.tar'))
    assert original==filesystem_proof(layer(tmp_path/'same.tar'))
    assert original!=filesystem_proof(layer(tmp_path/'mode.tar',mode=0o600))
    assert original!=filesystem_proof(layer(tmp_path/'cap.tar',capability='DIFFERENT'))
    assert original['entry_count']==8


def test_duplicate_or_escaping_paths_are_rejected(tmp_path):
    from scripts.flatten_release_image import filesystem_proof,FlattenError
    with pytest.raises(FlattenError):filesystem_proof(layer(tmp_path/'dup.tar',duplicate=True))
    path=tmp_path/'escape.tar'
    with tarfile.open(path,'w') as out:out.addfile(tarfile.TarInfo('../escape'))
    with pytest.raises(FlattenError):filesystem_proof(path)


def test_flat_archive_preserves_all_config_and_platform_fields(tmp_path):
    from scripts.flatten_release_image import build_flat_archive
    config=image_config();before=copy.deepcopy(config)
    proof=build_flat_archive(saved_image(tmp_path/'parent.tar',config),layer(tmp_path/'merged.tar'),tmp_path/'flat.tar',source=SOURCE)
    with tarfile.open(tmp_path/'flat.tar') as archive:
        manifest=json.load(archive.extractfile('manifest.json'))[0]
        flat=json.load(archive.extractfile(manifest['Config']))
        assert flat['config']==config['config']
        assert {k:v for k,v in flat.items() if k not in ('rootfs','history')}=={k:v for k,v in config.items() if k not in ('rootfs','history')}
        assert flat['rootfs']['diff_ids']==[proof['flat_diff_id']]
        assert len(flat['history'])==1
        assert hashlib.sha256(archive.extractfile(manifest['Layers'][0]).read()).hexdigest()==proof['flat_diff_id'].split(':')[1]
    assert config==before
    assert proof['source']==SOURCE and proof['deploy_id']=='00000101'


def test_wrong_source_and_missing_version_block_archive(tmp_path):
    from scripts.flatten_release_image import build_flat_archive,FlattenError
    saved=saved_image(tmp_path/'parent.tar',image_config());merged=layer(tmp_path/'merged.tar')
    with pytest.raises(FlattenError):build_flat_archive(saved,merged,tmp_path/'flat.tar',source='f'*40)


class Docker:
    def __init__(self,tmp_path,*,bad_tree=False,bad_config=False,bad_base=False):
        self.tmp=tmp_path;self.calls=[];self.bad_tree=bad_tree;self.bad_config=bad_config;self.bad_base=bad_base
        self.config=image_config();self.loaded=None
    def __call__(self,*args,timeout=180):
        self.calls.append(args)
        assert args[0]=='docker'
        assert args[1] not in ('run','start','exec')
        if args[1:3]==('image','inspect'):
            name=args[3]
            if name==BASE:
                return json.dumps([{'Id':'sha256:'+'1'*64,'RootFS':{'Layers':['sha256:'+('9' if self.bad_base else 'd')*64]},'RepoDigests':[BASE]}])
            if name==PARENT:
                return json.dumps([{'Id':'sha256:'+self.parent_id,'RootFS':{'Layers':self.config['rootfs']['diff_ids']},'Config':self.config['config'],'Os':'linux','Architecture':'amd64','RepoDigests':[PARENT]}])
            cfg=copy.deepcopy(self.loaded)
            if self.bad_config:cfg['config']['User']='root'
            return json.dumps([{'Id':'sha256:'+self.flat_id,'RootFS':{'Layers':cfg['rootfs']['diff_ids']},'Config':cfg['config'],'Os':'linux','Architecture':'amd64','RepoDigests':[REPO+'@sha256:'+'2'*64]}])
        if args[1:3]==('image','save'):
            saved_image(Path(args[args.index('--output')+1]),self.config);return ''
        if args[1]=='create':return ('3' if args[-1]==PARENT else '4')*64
        if args[1]=='export':
            layer(Path(args[args.index('--output')+1]),mode=0o600 if self.bad_tree and args[-1]=='4'*64 else 0o640);return ''
        if args[1]=='load':
            with tarfile.open(args[-1]) as archive:
                name=json.load(archive.extractfile('manifest.json'))[0]['Config'];self.loaded=json.load(archive.extractfile(name));self.flat_id=name[:-5]
            return ''
        return ''
    @property
    def parent_id(self):return hashlib.sha256(json.dumps(self.config).encode()).hexdigest()


def test_full_flow_never_starts_container_and_binds_roundtrip_proof(tmp_path):
    from scripts.flatten_release_image import flatten_hrs_image
    docker=Docker(tmp_path)
    result=flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=receipt(),runner=docker)
    assert result['parent_repo_digest']==PARENT
    assert result['base_repo_digest']==BASE
    assert result['parent_image_id']=='sha256:'+docker.parent_id
    assert result['flat_image_id']=='sha256:'+docker.flat_id
    assert result['flat_repo_digest']==REPO+'@sha256:'+'2'*64
    assert result['tree_sha256'] and result['config_sha256']
    assert result['excluded_paths']==['etc/hostname','etc/hosts','etc/resolv.conf']
    assert any(c[:2]==('docker','push') for c in docker.calls)
    assert len([c for c in docker.calls if c[:2]==('docker','rm')])==2
    assert json.loads((tmp_path/'out'/'flatten-receipt.json').read_text())==result


@pytest.mark.parametrize('fault',['bad_tree','bad_config','bad_base'])
def test_fidelity_or_lineage_failure_never_pushes(tmp_path,fault):
    from scripts.flatten_release_image import flatten_hrs_image,FlattenError
    docker=Docker(tmp_path,**{fault:True})
    with pytest.raises(FlattenError):flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=receipt(),runner=docker)
    assert not any(c[:2]==('docker','push') for c in docker.calls)
    assert not (tmp_path/'out'/'flatten-receipt.json').exists()


@pytest.mark.parametrize('target',[TAG.replace('trading-hrs','trading-ai-tuner'),TAG.replace('-hrs-flat','-collector-flat'),REPO+':latest'])
def test_only_exact_hrs_watermark_flat_target_allowed(tmp_path,target):
    from scripts.flatten_release_image import flatten_hrs_image,FlattenError
    docker=Docker(tmp_path)
    with pytest.raises(FlattenError):flatten_hrs_image(PARENT,BASE,SOURCE,target,tmp_path/'out',build_receipt=receipt(),runner=docker)
    assert docker.calls==[]


@pytest.mark.parametrize('field,value',[('uid',0),('gid',0),('mtime',999),('linkname','/different')])
def test_tree_rejects_changed_security_relevant_metadata(tmp_path,field,value):
    from scripts.flatten_release_image import filesystem_proof
    original=layer(tmp_path/'source.tar');altered=tmp_path/'changed.tar'
    with tarfile.open(original,'r:') as source, tarfile.open(altered,'w',format=tarfile.PAX_FORMAT) as target:
        for entry in source:
            if entry.name==('app/link' if field=='linkname' else 'app/data'):setattr(entry,field,value)
            target.addfile(entry,source.extractfile(entry) if entry.isreg() else None)
    assert filesystem_proof(original)!=filesystem_proof(altered)


def test_exact_host_file_exclusions_do_not_exclude_other_etc_files(tmp_path):
    from scripts.flatten_release_image import filesystem_proof
    def write(path,host,other):
        with tarfile.open(path,'w') as archive:
            for name,data in [('etc/hosts',host),('etc/passwd',other)]:
                entry=tarfile.TarInfo(name);entry.size=len(data);archive.addfile(entry,io.BytesIO(data))
        return filesystem_proof(path)
    original=write(tmp_path/'a.tar',b'one',b'uid')
    assert original==write(tmp_path/'b.tar',b'two',b'uid')
    assert original!=write(tmp_path/'c.tar',b'two',b'root')


@pytest.mark.parametrize('target',['../escape','/absolute','absent','cycle'])
def test_bad_hardlink_targets_are_rejected(tmp_path,target):
    from scripts.flatten_release_image import filesystem_proof,FlattenError
    path=tmp_path/'bad.tar'
    with tarfile.open(path,'w') as archive:
        entry=tarfile.TarInfo('cycle');entry.type=tarfile.LNKTYPE;entry.linkname=target;archive.addfile(entry)
    with pytest.raises(FlattenError):filesystem_proof(path)


def test_save_rejects_multiple_image_manifests(tmp_path):
    from scripts.flatten_release_image import read_saved_config,FlattenError
    path=tmp_path/'ambiguous.tar'
    data=json.dumps([{'Config':'one'},{'Config':'two'}]).encode()
    with tarfile.open(path,'w') as archive:
        entry=tarfile.TarInfo('manifest.json');entry.size=len(data);archive.addfile(entry,io.BytesIO(data))
    with pytest.raises(FlattenError):read_saved_config(path)


def test_saved_raw_config_must_match_inspected_image_id(tmp_path):
    from scripts.flatten_release_image import flatten_hrs_image,FlattenError
    docker=Docker(tmp_path)
    def runner(*args,**kwargs):
        result=docker(*args,**kwargs)
        if args[:3]==('docker','image','inspect') and args[3]==PARENT:
            data=json.loads(result);data[0]['Id']='sha256:'+'9'*64;return json.dumps(data)
        return result
    with pytest.raises(FlattenError,match='config identity'):flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=receipt(),runner=runner)
    assert not any(c[:2]==('docker','create') for c in docker.calls)


def test_proof_rejects_mutated_platform_config_layer_and_source_bindings(tmp_path):
    from scripts.flatten_release_image import flatten_hrs_image,validate_flatten_proof,FlattenError
    docker=Docker(tmp_path);build=receipt()
    proof=flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=build,runner=docker)
    parent=json.loads(docker('docker','image','inspect',PARENT))[0]
    base=json.loads(docker('docker','image','inspect',BASE))[0]
    flat=json.loads(docker('docker','image','inspect',TAG))[0]
    validate_flatten_proof(proof,dict(build,image=proof['flat_repo_digest'],flatten_proof=proof),parent_inspect=parent,base_inspect=base,flat_inspect=flat)
    for field,value in [('User','root'),('Env',['K=OTHER']),('Healthcheck',{'Test':['NONE']}),('StopSignal','SIGKILL'),('Volumes',{})]:
        altered=copy.deepcopy(flat);altered['Config'][field]=value
        with pytest.raises(FlattenError):validate_flatten_proof(proof,build,parent_inspect=parent,base_inspect=base,flat_inspect=altered)
    for key,value in [('flat_diff_id','sha256:'+'9'*64),('config_sha256','9'*64),('source','9'*40),('excluded_paths',['etc'])]:
        altered=copy.deepcopy(proof);altered[key]=value
        with pytest.raises(FlattenError):validate_flatten_proof(altered,build,parent_inspect=parent,base_inspect=base,flat_inspect=flat)


def test_exported_sources_and_deploy_id_match_reviewed_build_receipt(tmp_path):
    from scripts.flatten_release_image import flatten_hrs_image,FlattenError
    for field in ['hashes','deploy_id']:
        build=receipt();build[field]=({p:'9'*64 for p in FILES} if field=='hashes' else '00000099')
        docker=Docker(tmp_path)
        with pytest.raises(FlattenError):flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/field,build_receipt=build,runner=docker)
        assert not any(c[:2]==('docker','push') for c in docker.calls)


def repeated_layer_save(path, *, second_diff=None, omit_blob=False, link_blob=False):
    config=image_config();config['rootfs']['diff_ids']=['sha256:'+'d'*64,second_diff or 'sha256:'+'d'*64]
    raw=json.dumps(config).encode();name=hashlib.sha256(raw).hexdigest()+'.json'
    manifest=[dict(Config=name,RepoTags=[],Layers=['deduplicated/layer.tar','deduplicated/layer.tar'])]
    with tarfile.open(path,'w') as archive:
        for filename,data in [(name,raw),('manifest.json',json.dumps(manifest).encode())]:
            entry=tarfile.TarInfo(filename);entry.size=len(data);archive.addfile(entry,io.BytesIO(data))
        if not omit_blob:
            entry=tarfile.TarInfo('deduplicated/layer.tar')
            if link_blob:entry.type=tarfile.SYMTYPE;entry.linkname='other/layer.tar';archive.addfile(entry)
            else:entry.size=3;archive.addfile(entry,io.BytesIO(b'one'))
    return config,hashlib.sha256(raw).hexdigest()


def test_docker_save_reused_layer_blob_preserves_full_ordered_diff_id_sequence(tmp_path):
    from scripts.flatten_release_image import read_saved_config
    path=tmp_path/'repeated.tar';expected,sha=repeated_layer_save(path)
    config,actual=read_saved_config(path)
    assert config==expected and actual==sha
    assert len(config['rootfs']['diff_ids'])==2


@pytest.mark.parametrize('fault',['conflicting_diff','missing_blob','symlink_blob'])
def test_reused_blob_requires_consistent_diff_id_and_regular_member(tmp_path,fault):
    from scripts.flatten_release_image import read_saved_config,FlattenError
    path=tmp_path/'bad.tar'
    repeated_layer_save(path,second_diff='sha256:'+'e'*64 if fault=='conflicting_diff' else None,
                        omit_blob=fault=='missing_blob',link_blob=fault=='symlink_blob')
    with pytest.raises(FlattenError,match='save layer manifest mismatch') as error:read_saved_config(path)
    diagnostic=str(error.value)
    assert 'manifest_layers' in diagnostic and 'unique_layer_paths' in diagnostic
    assert 'path_types' in diagnostic
    assert 'deduplicated/layer.tar' not in diagnostic
