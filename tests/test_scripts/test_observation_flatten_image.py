"""本次 HRS 三文件候选显式压平，不复用 watermark 身份或丢失 image VOLUME。"""
import copy
import base64
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile

import pytest
from scripts import flatten_release_image as flatten

ROOT=Path(__file__).resolve().parents[2]
PROFILE='daily-dec7-observation-fix'
SOURCE='a'*40
REPO='ghcr.io/bearflower/trading-hrs'
PARENT=REPO+'@sha256:'+'b'*64
BASE=REPO+'@sha256:'+'c'*64
TAG=REPO+':'+PROFILE+'-'+SOURCE+'-123-1-hrs-flat'
FILES=('scripts/hrs_entry_protocol_host.py','ai_tuner/ops/hrs_observation.py','deployment/daily-dec7-observation-fix/legacy_report_entry.py')


def fixture_module():
    spec=importlib.util.spec_from_file_location('flatten_old_fixtures',ROOT/'tests/test_scripts/test_flatten_release_image.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def build_receipt():
    digest=hashlib.sha256(b'# source\n').hexdigest()
    return dict(profile=PROFILE,name='hrs',repository=REPO,base=BASE,source=SOURCE,deploy_id='00000101',
        hashes={p:digest for p in FILES},guards={f'protected/{i}.py':digest for i in range(34)},
        ci_version=dict(GIT_SHA=SOURCE,DEPLOY_ID='00000101',BUILD_RUN_ID='123',BUILD_RUN_ATTEMPT='1'))


def chain_for(config, *, raw=None, index=True):
    raw = raw if raw is not None else json.dumps(config).encode()
    descriptor = dict(mediaType='application/vnd.oci.image.config.v1+json', digest='sha256:'+hashlib.sha256(raw).hexdigest(), size=len(raw))
    manifest = flatten.canonical(dict(schemaVersion=2,mediaType='application/vnd.oci.image.manifest.v1+json',config=descriptor,
        layers=[dict(mediaType='application/vnd.oci.image.layer.v1.tar',digest=d,size=3)for d in config['rootfs']['diff_ids']]))
    md='sha256:'+hashlib.sha256(manifest).hexdigest()
    root=flatten.canonical(dict(schemaVersion=2,mediaType='application/vnd.oci.image.index.v1+json',manifests=[dict(mediaType='application/vnd.oci.image.manifest.v1+json',digest=md,size=len(manifest),platform=dict(os='linux',architecture='amd64'))])) if index else manifest
    ref=REPO+'@sha256:'+hashlib.sha256(root).hexdigest()
    return dict(reference=ref,reference_bytes=base64.b64encode(root).decode(),manifest_bytes=base64.b64encode(manifest).decode(),config_bytes=base64.b64encode(raw).decode())


def image_for(chain, *, opaque=False):
    data=flatten.descriptor_data(chain);raw=data['raw']
    row=dict(Id=data['reference_digest'] if opaque else data['config_id'],Config=copy.deepcopy(raw['config']),
             RootFS=dict(Layers=raw['rootfs']['diff_ids']),Os=raw['os'],Architecture=raw['architecture'],RepoDigests=[chain['reference']])
    if opaque:row['Descriptor']=dict(digest=data['reference_digest'],mediaType=data['reference_node']['mediaType'],size=data['reference_size'])
    return row


_parent_config=fixture_module().image_config();_parent_config['config']['Volumes']={}
_base_config=copy.deepcopy(_parent_config);_base_config['rootfs']['diff_ids']=_base_config['rootfs']['diff_ids'][:1]
PARENT=chain_for(_parent_config)['reference'];BASE=chain_for(_base_config)['reference']


class Docker:
    def __init__(self,tmp,*,volumes=None,bad_tree=False,bad_config=False,opaque=False,volume_target='both'):
        self.tmp=tmp;self.calls=[];self.loaded=None;self.flat_raw=None;self.bad_tree=bad_tree;self.bad_config=bad_config;self.opaque=opaque
        self.parent=copy.deepcopy(_parent_config);self.base=copy.deepcopy(_base_config)
        if volumes is not None:
            if volume_target in ('both','parent'):self.parent['config']['Volumes']=volumes
            if volume_target in ('both','base'):self.base['config']['Volumes']=volumes
        self.parent_chain=chain_for(self.parent);self.base_chain=chain_for(self.base)
        # VOLUME 负例在保存/导出之前停止，原 pinnedref 由 inspect 合同提供。
    def raw(self,reference):
        for chain in [self.parent_chain,self.base_chain,*([self.flat_chain]if self.loaded else [])]:
            data=flatten.descriptor_data(chain)
            if reference==chain['reference']:return base64.b64decode(chain['reference_bytes'])+b'\n'
            if reference==REPO+'@'+data['manifest_digest']:return base64.b64decode(chain['manifest_bytes'])
        raise AssertionError('unexpected registry ref')
    def __call__(self,*args,**kwargs):
        self.calls.append(args);assert args[0]=='docker' and args[1]not in('run','start','exec')
        if args[1:3]==('image','inspect'):
            ref=args[3]
            if ref==PARENT:row=image_for(self.parent_chain,opaque=self.opaque);row['RepoDigests']=[PARENT]
            elif ref==BASE:row=image_for(self.base_chain,opaque=self.opaque);row['RepoDigests']=[BASE]
            else:
                assert ref in (TAG,self.flat_chain['reference']), 'must inspect flat by tag/ref, never config id'
                row=image_for(self.flat_chain,opaque=self.opaque)
                if self.bad_config:row['Config']['User']='root'
            return json.dumps([row])
        if args[1:3]==('image','save'):
            ref=args[-1];config=self.parent if ref==PARENT else self.base if ref==BASE else self.loaded
            raw=json.dumps(config).encode()if ref in(PARENT,BASE)else self.flat_raw
            path=Path(args[args.index('--output')+1]);name=hashlib.sha256(raw).hexdigest()+'.json'
            with tarfile.open(path,'w')as out:
                blobs=[(name,raw),('manifest.json',json.dumps([dict(Config=name,Layers=[str(i)+'/layer.tar'for i in range(len(config['rootfs']['diff_ids']))])]).encode())]
                blobs += [(str(i)+'/layer.tar',b'one')for i in range(len(config['rootfs']['diff_ids']))]
                for n,data in blobs:e=tarfile.TarInfo(n);e.size=len(data);out.addfile(e,io.BytesIO(data))
            return ''
        if args[1]=='create':return ('3'if args[-1]==PARENT else '4')*64
        if args[1]=='export':
            path=Path(args[args.index('--output')+1]);receipt=build_receipt()
            with tarfile.open(path,'w',format=tarfile.PAX_FORMAT)as out:
                version='\n'.join(k+'='+v for k,v in receipt['ci_version'].items())+'\n'
                for name,data in [('app/VERSION',version.encode()),*[(f'app/{p}',b'# source\n')for p in {**receipt['hashes'],**receipt['guards']}]]:
                    e=tarfile.TarInfo(name);e.size=len(data);e.mode=0o600 if self.bad_tree and args[-1]=='4'*64 else 0o640
                    e.uid=1001;e.gid=1002;e.mtime=100;e.pax_headers={'SCHILY.xattr.security.capability':'AQAAAA=='};out.addfile(e,io.BytesIO(data))
            return ''
        if args[1]=='load':
            with tarfile.open(args[-1])as archive:
                n=json.load(archive.extractfile('manifest.json'))[0]['Config'];self.flat_raw=archive.extractfile(n).read();self.loaded=json.loads(self.flat_raw)
            self.flat_chain=chain_for(self.loaded,raw=self.flat_raw,index=False);return ''
        return ''


def test_explicit_observation_profile_flattens_three_files_and_binds_34_guards(tmp_path):
    docker=Docker(tmp_path);receipt=build_receipt()
    proof=flatten.flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=receipt,runner=docker,profile=PROFILE,raw_reader=docker.raw)
    assert proof['profile']==PROFILE and proof['source_hashes']==receipt['hashes']
    assert proof['preserved_guards_sha256']==flatten.digest(receipt['guards'])
    assert len(docker.loaded['rootfs']['diff_ids'])==1
    assert docker.loaded['history'][0]['created_by'].startswith(PROFILE)
    assert not any(c[1] in ('run','start','exec')for c in docker.calls)


@pytest.mark.parametrize('volumes',[{'/app/data':{}},{'/logs':{}}])
def test_image_volume_data_cannot_be_silently_dropped_even_when_exports_would_match(tmp_path,volumes):
    docker=Docker(tmp_path,volumes=volumes)
    with pytest.raises(flatten.FlattenError,match='Volumes'):
        flatten.flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=build_receipt(),runner=docker,profile=PROFILE,raw_reader=docker.raw)
    assert not any(c[1]in('create','export','push')for c in docker.calls)


@pytest.mark.parametrize('fault',['bad_tree','bad_config'])
def test_observation_fidelity_mismatch_never_pushes(tmp_path,fault):
    docker=Docker(tmp_path,**{fault:True})
    with pytest.raises(flatten.FlattenError):flatten.flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=build_receipt(),runner=docker,profile=PROFILE,raw_reader=docker.raw)
    assert not any(c[1]=='push'for c in docker.calls)


def test_watermark_receipt_or_tag_cannot_masquerade_as_observation_profile(tmp_path):
    docker=Docker(tmp_path);receipt=build_receipt();receipt['hashes']=fixture_module().receipt()['hashes']
    with pytest.raises(flatten.FlattenError):flatten.flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=receipt,runner=docker,profile=PROFILE,raw_reader=docker.raw)
    assert not docker.calls


def test_workflow_uses_only_flat_digest_for_offline_run_and_published_image_receipt():
    import yaml
    text=(ROOT/'.github/workflows/daily-dec7-observation-fix.yml').read_text();workflow=yaml.safe_load(text)
    steps=workflow['jobs']['build']['steps'];names=[s.get('name','')for s in steps]
    assert 'Flatten exact final HRS candidate' in names
    assert names.index('Flatten exact final HRS candidate')<names.index('Verify immutable source and CI VERSION offline')
    assert '--profile daily-dec7-observation-fix' in text and 'flat_repo_digest' in text
    offline=next(s for s in steps if s.get('name')=='Verify immutable source and CI VERSION offline')
    assert '${{ steps.image.outputs.digest }}' not in str(offline.get('env',{}))
    assert 'hrs-flatten-proof.json' in text and 'hrs-flatten-receipt.json' in text


@pytest.mark.parametrize('size',[4.0,True,-1])
def test_descriptor_size_requires_nonnegative_integer(size):
    raw=b'1234';digest='sha256:'+hashlib.sha256(raw).hexdigest()
    with pytest.raises(flatten.FlattenError):flatten.exact_blob(raw,digest,size)


def test_same_profile_runs_on_containerd_index_id_daemon_without_config_id_inspect(tmp_path):
    docker=Docker(tmp_path,opaque=True)
    proof=flatten.flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=build_receipt(),runner=docker,profile=PROFILE,raw_reader=docker.raw)
    assert proof['parent_image_id']==flatten.descriptor_data(proof['descriptor_chains']['parent'])['config_id']
    assert not any(c[:3]==('docker','image','inspect') and c[3]==proof['flat_image_id']for c in docker.calls)


@pytest.mark.parametrize('fault',['id','env','layers','platform','descriptor','root_bytes','manifest_bytes','config_bytes'])
def test_portable_binding_never_ignores_daemon_id_or_raw_oci_chain(fault):
    chain=chain_for(_parent_config);image=image_for(chain,opaque=True)
    if fault=='id':image['Id']='sha256:'+'9'*64
    elif fault=='env':image['Config']['Env']=['CHANGED=1']
    elif fault=='layers':image['RootFS']['Layers']=['sha256:'+'9'*64]
    elif fault=='platform':image['Architecture']='arm64'
    elif fault=='descriptor':image['Descriptor']['size']+=1
    else:
        key={'root_bytes':'reference_bytes','manifest_bytes':'manifest_bytes','config_bytes':'config_bytes'}[fault]
        chain[key]=base64.b64encode(base64.b64decode(chain[key])+b' ').decode()
    with pytest.raises(flatten.FlattenError):flatten.normalize_image_inspect(image,chain)


def test_raw_reader_may_remove_only_sha_verified_display_newline():
    chain=chain_for(_parent_config)
    data=flatten.descriptor_data(chain)
    root=base64.b64decode(chain['reference_bytes']);manifest=base64.b64decode(chain['manifest_bytes'])
    result=flatten.capture_descriptor_chain(chain['reference'],base64.b64decode(chain['config_bytes']),raw_reader=lambda ref:(root if ref==chain['reference']else manifest)+b'\n')
    assert result==chain
    with pytest.raises(flatten.FlattenError):flatten.exact_blob(b' '+root+b'\n',data['reference_digest'],display_newline=True)


def server_fixture(tmp_path,monkeypatch):
    docker=Docker(tmp_path,opaque=True);receipt=build_receipt()
    proof=flatten.flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'build',build_receipt=receipt,runner=docker,profile=PROFILE,raw_reader=docker.raw)
    spec=importlib.util.spec_from_file_location('flat_server_adapter',ROOT/'deployment/daily-dec7-observation-fix/activate.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    monkeypatch.setattr(module,'BUNDLE',tmp_path)
    monkeypatch.setattr(module,'load',lambda *a:flatten)
    for path in FILES:
        target=tmp_path/path;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(b'# source\n')
    folder=tmp_path/'release-candidates';folder.mkdir()
    (folder/'hrs-flatten-proof.json').write_text(json.dumps(proof));(folder/'hrs-flatten-receipt.json').write_text(json.dumps(receipt))
    plan=dict(services=[dict(files={p:None for p in FILES},guard_files=receipt['guards'],base_image=BASE)])
    docker.calls.clear()
    return module,docker,receipt,proof,plan


def test_server_normalizes_only_validated_oci_identity_and_keeps_flat_mapping(tmp_path,monkeypatch):
    from types import SimpleNamespace
    module,docker,receipt,proof,plan=server_fixture(tmp_path,monkeypatch)
    result=module.verify_flat_image(SimpleNamespace(run=docker),plan,SOURCE,proof['flat_repo_digest'],receipt['ci_version'])
    assert result['image']==proof['flat_repo_digest']
    assert result['actual_daemon_image_ids']['parent']!=result['parent_config_id']
    assert not any(c[1]in('run','start','exec','create','export')for c in docker.calls)


@pytest.mark.parametrize('fault',['deep_mapping','ci_version','guard_binding','unknown_daemon_id','local_volumes'])
def test_server_blocks_before_version_run_or_host_cas_on_any_flat_binding_fault(tmp_path,monkeypatch,fault):
    from types import SimpleNamespace
    module,docker,receipt,proof,plan=server_fixture(tmp_path,monkeypatch);version=copy.deepcopy(receipt['ci_version']);image=proof['flat_repo_digest']
    if fault=='deep_mapping':image=PARENT
    elif fault=='ci_version':version['BUILD_RUN_ID']='999'
    elif fault=='guard_binding':plan['services'][0]['guard_files']['protected/0.py']='9'*64
    def run(*args,**kwargs):
        out=docker(*args,**kwargs)
        if args[:3]==('docker','image','inspect'):
            data=json.loads(out)
            if fault=='unknown_daemon_id':data[0]['Id']='sha256:'+'9'*64
            if fault=='local_volumes':data[0]['Config']['Volumes']={'/hidden':{}}
            out=json.dumps(data)
        return out
    with pytest.raises(RuntimeError):module.verify_flat_image(SimpleNamespace(run=run),plan,SOURCE,image,version)
    assert not any(c[1]in('run','start','exec','create','export')for c in docker.calls)


def test_profile_cli_bootstraps_without_pythonpath_and_rejects_wrong_receipt_before_docker(tmp_path):
    import os,subprocess,sys
    receipt=build_receipt();receipt['profile']='risk-watermark';path=tmp_path/'receipt.json';path.write_text(json.dumps(receipt))
    env={k:v for k,v in os.environ.items()if k!='PYTHONPATH'}
    result=subprocess.run([sys.executable,str(ROOT/'scripts/flatten_release_image.py'),'--profile',PROFILE,'--receipt',str(path),
        '--parent-image',PARENT,'--target-tag',TAG,'--proof-output',str(tmp_path/'proof.json')],cwd=tmp_path,env=env,text=True,capture_output=True)
    assert result.returncode!=0 and 'explicit observation build profile required' in result.stderr
    assert 'ModuleNotFoundError' not in result.stderr
    assert not (tmp_path/'proof.json').exists()


def test_default_loaded_archive_keeps_approved_tag_with_actual_daemon_identity(tmp_path):
    fixture=fixture_module()
    docker=fixture.Docker(tmp_path,modern_ids=True)
    def run(*args,**kwargs):
        if args[:2]==('docker','load'):
            with tarfile.open(args[-1])as archive:
                manifest=json.load(archive.extractfile('manifest.json'))
                assert manifest[0]['RepoTags']==[fixture.TAG]
        return docker(*args,**kwargs)
    proof=flatten.flatten_hrs_image(fixture.PARENT,fixture.BASE,fixture.SOURCE,fixture.TAG,tmp_path/'out',build_receipt=fixture.receipt(),runner=run)
    assert proof['parent_image_id']==proof['parent_identity']['image_id']
    assert proof['flat_image_id']==proof['flat_identity']['image_id']
    assert proof['flat_image_id']!='sha256:'+proof['config_sha256']


@pytest.mark.parametrize('fault',['missing','extra_path','extra_field'])
def test_observation_server_rejects_broadened_scaffold_mtime_policy(tmp_path,monkeypatch,fault):
    from types import SimpleNamespace
    module,docker,receipt,proof,plan=server_fixture(tmp_path,monkeypatch)
    assert 'parent_identity' not in proof and 'flat_identity' not in proof
    if fault=='missing':proof.pop('metadata_normalization')
    elif fault=='extra_path':proof['metadata_normalization']['mtime_only_paths'].append('app/strategy.py')
    else:proof['metadata_normalization']['fields'].append('uid')
    (tmp_path/'release-candidates/hrs-flatten-proof.json').write_text(json.dumps(proof))
    with pytest.raises(RuntimeError,match='filesystem evidence incomplete'):
        module.verify_flat_image(SimpleNamespace(run=docker),plan,SOURCE,proof['flat_repo_digest'],receipt['ci_version'])
    assert not any(c[1]in('run','start','exec','create','export')for c in docker.calls)


@pytest.mark.parametrize('count',[32,33,35])
def test_observation_receipt_cannot_drop_watermark_files_or_expand_guard_set(tmp_path,count):
    receipt=build_receipt();h=next(iter(receipt['guards'].values()))
    receipt['guards']={f'protected/{i}.py':h for i in range(count)}
    docker=Docker(tmp_path)
    with pytest.raises(flatten.FlattenError,match='exact preserved observation guard receipt required'):
        flatten.flatten_hrs_image(PARENT,BASE,SOURCE,TAG,tmp_path/'out',build_receipt=receipt,runner=docker,profile=PROFILE,raw_reader=docker.raw)
    assert docker.calls==[]


def _rechain_with_layer_media_type(chain, media_type):
    """仅替换层描述符 mediaType，重建索引与清单的摘要绑定。"""
    manifest = json.loads(base64.b64decode(chain['manifest_bytes']))
    manifest['layers'][0]['mediaType'] = media_type
    encoded = flatten.canonical(manifest)
    md = 'sha256:'+hashlib.sha256(encoded).hexdigest()
    root = flatten.canonical(dict(schemaVersion=2,mediaType='application/vnd.oci.image.index.v1+json',
        manifests=[dict(mediaType='application/vnd.oci.image.manifest.v1+json',digest=md,size=len(encoded),
                        platform=dict(os='linux',architecture='amd64'))]))
    return dict(reference=REPO+'@sha256:'+hashlib.sha256(root).hexdigest(),
                reference_bytes=base64.b64encode(root).decode(),
                manifest_bytes=base64.b64encode(encoded).decode(),config_bytes=chain['config_bytes'])


def test_registry_manifest_accepts_uncompressed_docker_layer_media_type():
    # 已压平的继承基底由 docker load/push 产生未压缩层，注册表 mediaType 为 diff.tar。
    chain = _rechain_with_layer_media_type(chain_for(_base_config), 'application/vnd.docker.image.rootfs.diff.tar')
    assert flatten.descriptor_data(chain)['manifest_digest'] == 'sha256:'+hashlib.sha256(base64.b64decode(chain['manifest_bytes'])).hexdigest()


def test_registry_manifest_rejects_unknown_layer_media_type():
    chain = _rechain_with_layer_media_type(chain_for(_base_config), 'application/vnd.example.unknown.layer')
    with pytest.raises(flatten.FlattenError,match='OCI layer descriptors mismatch'):
        flatten.descriptor_data(chain)
