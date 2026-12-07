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


def saved_image(path,config,raw=None):
    encoded=raw or json.dumps(config).encode();name=hashlib.sha256(encoded).hexdigest()+'.json'
    with tarfile.open(path,'w') as out:
        for filename,data in [(name,encoded),('manifest.json',json.dumps([dict(Config=name,RepoTags=[],Layers=[str(i)+'/layer.tar' for i in range(len(config['rootfs']['diff_ids']))])]).encode())]+[(str(i)+'/layer.tar',b'layer') for i in range(len(config['rootfs']['diff_ids']))]:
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


def oci_material(config, raw=None):
    raw=raw or json.dumps(config).encode()
    def desc(data,kind):return dict(mediaType='application/vnd.oci.image.'+kind+'.v1+json',digest='sha256:'+hashlib.sha256(data).hexdigest(),size=len(data))
    cfgdesc=desc(raw,'config')
    manifest=json.dumps(dict(schemaVersion=2,mediaType='application/vnd.oci.image.manifest.v1+json',config=cfgdesc,
        layers=[dict(mediaType='application/vnd.oci.image.layer.v1.tar',digest=d,size=5) for d in config['rootfs']['diff_ids']])).encode()
    platform=dict(architecture='amd64',os='linux')
    manifestdesc=dict(desc(manifest,'manifest'),platform=platform)
    attestation=json.dumps(dict(schemaVersion=2,config=dict(mediaType=cfgdesc['mediaType'],digest='sha256:'+'0'*64,size=2),layers=[])).encode()
    attdesc=dict(desc(attestation,'manifest'),platform=dict(architecture='unknown',os='unknown'),annotations={'vnd.docker.reference.type':'attestation-manifest'})
    index=json.dumps(dict(schemaVersion=2,mediaType='application/vnd.oci.image.index.v1+json',manifests=[manifestdesc,attdesc])).encode()
    root=desc(index,'index')
    blobs={cfgdesc['digest']:raw,manifestdesc['digest']:manifest,attdesc['digest']:attestation,root['digest']:index}
    return root,blobs,cfgdesc


def oci_saved_image(path,config,raw=None):
    root,blobs,cfg=oci_material(config,raw)
    layers=[str(i)+'/layer.tar' for i in range(len(config['rootfs']['diff_ids']))]
    files=[('manifest.json',json.dumps([dict(Config='blobs/sha256/'+cfg['digest'].split(':')[1],RepoTags=[],Layers=layers)]).encode()),
           ('index.json',json.dumps(dict(schemaVersion=2,manifests=[root])).encode())]
    files += [('blobs/sha256/'+key.split(':')[1],data) for key,data in blobs.items()]
    files += [(p,b'layer') for p in layers]
    with tarfile.open(path,'w') as archive:
        for name,data in files:
            entry=tarfile.TarInfo(name);entry.size=len(data);archive.addfile(entry,io.BytesIO(data))
    return root


class Docker:
    def __init__(self,tmp_path,*,bad_tree=False,bad_config=False,bad_base=False,modern_ids=False):
        self.tmp=tmp_path;self.calls=[];self.bad_tree=bad_tree;self.bad_config=bad_config;self.bad_base=bad_base
        self.config=image_config();self.loaded=None;self.loaded_raw=None;self.modern_ids=modern_ids
    def __call__(self,*args,timeout=180):
        self.calls.append(args)
        assert args[0]=='docker'
        assert args[1] not in ('run','start','exec')
        if args[1:3]==('image','inspect'):
            name=args[3]
            if name==BASE:
                return json.dumps([{'Id':'sha256:'+'1'*64,'RootFS':{'Layers':['sha256:'+('9' if self.bad_base else 'd')*64]},'RepoDigests':[BASE]}])
            if name==PARENT:
                row={'Id':'sha256:'+self.parent_id,'RootFS':{'Layers':self.config['rootfs']['diff_ids']},'Config':self.config['config'],'Os':'linux','Architecture':'amd64','RepoDigests':[PARENT]}
                if self.modern_ids:row['Descriptor']=oci_material(self.config)[0]
                return json.dumps([row])
            cfg=copy.deepcopy(self.loaded)
            if self.bad_config:cfg['config']['User']='root'
            row={'Id':'sha256:'+self.flat_id,'RootFS':{'Layers':cfg['rootfs']['diff_ids']},'Config':cfg['config'],'Os':'linux','Architecture':'amd64','RepoDigests':[REPO+'@sha256:'+'2'*64]}
            if self.modern_ids:row['Descriptor']=oci_material(self.loaded,self.loaded_raw)[0]
            return json.dumps([row])
        if args[1:3]==('image','save'):
            config=self.config if args[-1]==PARENT else self.loaded
            raw=None if args[-1]==PARENT else self.loaded_raw
            (oci_saved_image if self.modern_ids else saved_image)(Path(args[args.index('--output')+1]),config,raw);return ''
        if args[1]=='create':return ('3' if args[-1]==PARENT else '4')*64
        if args[1]=='export':
            layer(Path(args[args.index('--output')+1]),mode=0o600 if self.bad_tree and args[-1]=='4'*64 else 0o640);return ''
        if args[1]=='load':
            with tarfile.open(args[-1]) as archive:
                name=json.load(archive.extractfile('manifest.json'))[0]['Config'];self.loaded_raw=archive.extractfile(name).read();self.loaded=json.loads(self.loaded_raw);self.flat_id=name[:-5]
                if self.modern_ids:self.flat_id=oci_material(self.loaded,self.loaded_raw)[0]['digest'].split(':')[1]
            return ''
        return ''
    @property
    def parent_id(self):return (oci_material(self.config)[0]['digest'].split(':')[1] if self.modern_ids else hashlib.sha256(json.dumps(self.config).encode()).hexdigest())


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


def test_containerd_index_ids_bind_through_platform_manifest_to_raw_config(tmp_path):
    from scripts.flatten_release_image import flatten_hrs_image,validate_flatten_proof
    docker=Docker(tmp_path,modern_ids=True)
    result=flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=receipt(),runner=docker)
    assert result['parent_image_id']!='sha256:'+result['parent_identity']['config_sha256']
    assert result['flat_image_id']!='sha256:'+result['config_sha256']
    assert result['parent_identity']['kind']=='oci_descriptor'
    assert len(result['parent_identity']['descriptor_chain'])==2
    assert result['flat_identity']['config_sha256']==result['config_sha256']
    # The approved load tag is used: configSHA is not a portable Docker image ID.
    assert not any(c[:3]==('docker','image','inspect') and c[-1]=='sha256:'+result['config_sha256'] for c in docker.calls)


def test_oci_descriptor_chain_rejects_tampered_size_digest_platform_and_config(tmp_path):
    from scripts.flatten_release_image import saved_image_identity,FlattenError
    config=image_config();path=tmp_path/'parent.tar';root=oci_saved_image(path,config)
    inspected=dict(Id=root['digest'],Descriptor=root,RootFS={'Layers':config['rootfs']['diff_ids']})
    identity=saved_image_identity(path,inspected)
    assert identity['image_id']==root['digest']
    changed=copy.deepcopy(inspected);changed['Descriptor']['size']+=1
    with pytest.raises(FlattenError):saved_image_identity(path,changed)
    changed=copy.deepcopy(inspected);changed['Id']='sha256:'+'9'*64
    with pytest.raises(FlattenError):saved_image_identity(path,changed)


@pytest.mark.parametrize('fault',['wrong_platform','ambiguous_platform','wrong_config_size','wrong_config_digest','corrupt_blob'])
def test_oci_archive_rejects_untrusted_chain_even_with_self_consistent_outer_index(tmp_path,fault):
    from scripts.flatten_release_image import saved_image_identity,FlattenError
    config=image_config();path=tmp_path/'oci.tar';root=oci_saved_image(path,config)
    with tarfile.open(path,'r:') as archive:
        files={member.name:archive.extractfile(member).read() for member in archive if member.isreg()}
    index=json.loads(files['blobs/sha256/'+root['digest'].split(':')[1]])
    selected=index['manifests'][0]
    if fault=='wrong_platform':selected['platform']['architecture']='arm64'
    elif fault=='ambiguous_platform':index['manifests'].append(copy.deepcopy(selected))
    elif fault in ('wrong_config_size','wrong_config_digest'):
        manifest=json.loads(files['blobs/sha256/'+selected['digest'].split(':')[1]])
        if fault=='wrong_config_size':manifest['config']['size']+=1
        else:manifest['config']['digest']='sha256:'+'8'*64
        raw=json.dumps(manifest).encode();selected['size']=len(raw);selected['digest']='sha256:'+hashlib.sha256(raw).hexdigest()
        files['blobs/sha256/'+selected['digest'].split(':')[1]]=raw
    else:
        files['blobs/sha256/'+selected['digest'].split(':')[1]]=b'X'*selected['size']
    raw=json.dumps(index).encode();root['size']=len(raw);root['digest']='sha256:'+hashlib.sha256(raw).hexdigest()
    files['blobs/sha256/'+root['digest'].split(':')[1]]=raw
    files['index.json']=json.dumps(dict(schemaVersion=2,manifests=[root])).encode()
    altered=tmp_path/'altered.tar'
    with tarfile.open(altered,'w') as archive:
        for name,data in files.items():
            entry=tarfile.TarInfo(name);entry.size=len(data);archive.addfile(entry,io.BytesIO(data))
    inspected=dict(Id=root['digest'],Descriptor=root,RootFS={'Layers':config['rootfs']['diff_ids']})
    with pytest.raises(FlattenError):saved_image_identity(altered,inspected)


def test_receipt_chain_revalidation_rejects_mutated_descriptor_bytes(tmp_path):
    from scripts.flatten_release_image import flatten_hrs_image,validate_flatten_proof,FlattenError
    docker=Docker(tmp_path,modern_ids=True);build=receipt()
    proof=flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=build,runner=docker)
    parent=json.loads(docker('docker','image','inspect',PARENT))[0]
    base=json.loads(docker('docker','image','inspect',BASE))[0]
    flat=json.loads(docker('docker','image','inspect',TAG))[0]
    altered=copy.deepcopy(proof);altered['flat_identity']['descriptor_chain'][-1]['document_base64']='e30='
    with pytest.raises(FlattenError):validate_flatten_proof(altered,build,parent_inspect=parent,base_inspect=base,flat_inspect=flat)


def test_roundtrip_failure_reports_only_bounded_paths_field_names_and_hashes(tmp_path):
    from scripts.flatten_release_image import flatten_hrs_image,FlattenError
    docker=Docker(tmp_path,bad_tree=True)
    with pytest.raises(FlattenError) as error:
        flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=receipt(),runner=docker)
    message=str(error.value)
    assert 'source_entry_count' in message and 'flat_tree_sha256' in message
    assert 'app/data' in message and 'mode' in message
    assert '"facts"' not in message and 'K=V' not in message


SCAFFOLD_PATHS=('.dockerenv','dev','dev/console','etc','etc/mtab')


def scaffold_tar(path, *, stamp=100, mutation=None, pax_mtime=False):
    with tarfile.open(path,'w',format=tarfile.PAX_FORMAT) as archive:
        for name in (*SCAFFOLD_PATHS,'app/data'):
            entry=tarfile.TarInfo(name);entry.mode=0o755;entry.mtime=stamp if name in SCAFFOLD_PATHS else 100
            data=b''
            if name in ('dev','etc'):entry.type=tarfile.DIRTYPE
            elif name=='dev/console':entry.type=tarfile.CHRTYPE;entry.devmajor=5;entry.devminor=1
            elif name=='etc/mtab':entry.type=tarfile.SYMTYPE;entry.linkname='/proc/mounts'
            else:data=b'original' if name=='app/data' else b''
            if pax_mtime:entry.pax_headers['mtime']=str(entry.mtime)+'.125'
            if mutation and mutation[0]==name:
                field,value=mutation[1:]
                if field=='content':data=value
                elif field=='pax':entry.pax_headers.update(value)
                else:setattr(entry,field,value)
            if entry.isreg():entry.size=len(data)
            archive.addfile(entry,io.BytesIO(data) if entry.isreg() else None)
    return path


def test_only_fixed_docker_scaffold_mtime_is_normalized(tmp_path):
    from scripts.flatten_release_image import filesystem_proof,require_same_filesystem
    left=scaffold_tar(tmp_path/'a.tar',stamp=100,pax_mtime=True)
    right=scaffold_tar(tmp_path/'b.tar',stamp=200,pax_mtime=True)
    require_same_filesystem(left,right)
    proof=filesystem_proof(left)
    assert proof['entry_count']==6
    assert proof['metadata_normalization']==dict(version=1,mtime_only_paths=list(SCAFFOLD_PATHS),fields=['mtime','pax.mtime'])


@pytest.mark.parametrize('path',SCAFFOLD_PATHS)
def test_scaffold_mode_is_still_checked(tmp_path,path):
    from scripts.flatten_release_image import require_same_filesystem,FlattenError
    with pytest.raises(FlattenError):require_same_filesystem(scaffold_tar(tmp_path/'a.tar'),scaffold_tar(tmp_path/'b.tar',stamp=200,mutation=(path,'mode',0o777)))


@pytest.mark.parametrize('mutation',[
    ('.dockerenv','content',b'changed'),('dev','type',tarfile.FIFOTYPE),
    ('dev/console','devminor',2),('etc','type',tarfile.FIFOTYPE),('etc/mtab','linkname','/wrong'),
    ('app/data','mtime',200),('dev','pax',{'SCHILY.xattr.security.capability':'changed'}),
])
def test_scaffold_nonmtime_metadata_and_application_mtime_stay_strict(tmp_path,mutation):
    from scripts.flatten_release_image import require_same_filesystem,FlattenError
    with pytest.raises(FlattenError):require_same_filesystem(scaffold_tar(tmp_path/'a.tar'),scaffold_tar(tmp_path/'b.tar',stamp=200,mutation=mutation))


def test_server_rejects_missing_or_broadened_mtime_normalization_policy(tmp_path):
    from scripts.flatten_release_image import flatten_hrs_image,validate_flatten_proof,FlattenError
    docker=Docker(tmp_path,modern_ids=True);build=receipt()
    proof=flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=build,runner=docker)
    inspected={name:json.loads(docker('docker','image','inspect',ref))[0] for name,ref in [('parent',PARENT),('base',BASE),('flat',TAG)]}
    for change in ('missing','extra_path','extra_field'):
        altered=copy.deepcopy(proof)
        if change=='missing':altered.pop('metadata_normalization',None)
        else:
            policy=altered.setdefault('metadata_normalization',dict(version=1,mtime_only_paths=list(SCAFFOLD_PATHS),fields=['mtime','pax.mtime']))
            if change=='extra_path':policy['mtime_only_paths'].append('app/data')
            else:policy['fields'].append('mode')
        with pytest.raises(FlattenError):validate_flatten_proof(altered,build,parent_inspect=inspected['parent'],base_inspect=inspected['base'],flat_inspect=inspected['flat'])
