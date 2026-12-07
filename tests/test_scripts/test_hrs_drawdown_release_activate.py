"""发布状态机不能重启已提交终止证明的前任。"""
import pytest


def rows():
    return [dict(family='hrs',consumer=dict(container='trading_system-hrs',container_id='a'*64)),
            dict(family='ai-tuner',consumer=dict(container='ai-tuner',container_id='b'*64))]


class Ops:
    def __init__(self,fail=None):self.events=[];self.fail=fail
    def call(self,name,*args):
        self.events.append(name)
        if name==self.fail:raise RuntimeError('private-secret')
    def preflight(self,rows):self.call('preflight')
    def stage(self,row):self.call('stage');return dict(row,new_id=row['consumer']['container_id'][0]*63+'c')
    def stop(self,row):self.call('stop')
    def terminal_stop(self,row):self.call('terminal_stop')
    def start(self,row):self.call('start')
    def successor(self,row):self.call('successor')
    def certify(self,row):self.call('certify')
    def verify(self,row):self.call('verify')
    def finish(self,rows):self.call('finish')
    def fail_closed(self,rows):self.call('fail_closed')


def test_all_preflights_and_staging_precede_mutation_and_hrs_stop_precedes_boundary():
    from scripts.hrs_drawdown_release import activate
    ops=Ops();activate(rows(),ops)
    assert ops.events[:3]==['preflight','stage','stage']
    assert ops.events[3:10]==['stop','terminal_stop','start','successor','certify','verify','stop']
    assert ops.events[-1]=='finish'


@pytest.mark.parametrize('failure',['terminal_stop','start','successor','certify','verify','finish'])
def test_failed_activation_stops_candidates_without_automatic_old_restart(failure):
    from scripts.hrs_drawdown_release import activate
    ops=Ops(failure)
    with pytest.raises(RuntimeError):activate(rows(),ops)
    assert ops.events[-1]=='fail_closed'
    assert not any('restart' in e for e in ops.events)


def test_staging_failure_never_stops_old_services():
    from scripts.hrs_drawdown_release import activate
    ops=Ops('stage')
    with pytest.raises(RuntimeError):activate(rows(),ops)
    assert 'stop' not in ops.events
    assert ops.events[-1]=='fail_closed'


def test_consumer_scope_refuses_omitted_running_grid_worker():
    from scripts.hrs_drawdown_release import validate_consumer_scope
    with pytest.raises(RuntimeError):validate_consumer_scope(['trading_system-hrs','trading_system-grid-executor'],['trading_system-hrs'])
    validate_consumer_scope(['trading_system-hrs','trading_system-hrs-research-observer'],['trading_system-hrs'])


def test_candidate_receipts_require_exact_build_identity_and_manifest(tmp_path):
    from scripts.hrs_drawdown_release import load_receipts
    with pytest.raises(RuntimeError):load_receipts(tmp_path,dict(source_sha='a'*40,plan_sha256='b'*64,version='x',services={}))


def test_receipts_support_multiple_independent_hrs_base_variants(tmp_path):
    import json
    from scripts.hrs_drawdown_release import load_receipts, _prepare
    specs={f:dict(family=f,expected={}) for f in _prepare.FAMILIES}
    specs['hrs-observer']=dict(family='hrs',expected={})
    version='GIT_SHA='+'a'*40+'\nDEPLOY_ID=00000101\nBUILD_RUN_ID=123\nBUILD_RUN_ATTEMPT=1\n'
    manifest=dict(source_sha='a'*40,plan_sha256='b'*64,version=version,services=specs)
    for name,spec in specs.items():
        receipt=dict(spec,service=name,image='ghcr.io/bearflower/trading-'+spec['family']+'@sha256:'+'c'*64,
            source_sha=manifest['source_sha'],plan_sha256=manifest['plan_sha256'],version=version,run_id='123',run_attempt='1',image_id='sha256:'+'d'*64)
        (tmp_path/(name+'.json')).write_text(json.dumps(receipt))
    images=load_receipts(tmp_path,manifest)
    assert set(images)==set(specs)
    for name in specs:
        path=tmp_path/(name+'.json');body=json.loads(path.read_text());body['run_id']='999';path.write_text(json.dumps(body))
    with pytest.raises(RuntimeError):load_receipts(tmp_path,manifest)


def test_candidate_metadata_must_match_ci_receipt_config_identity():
    from scripts.hrs_drawdown_release import validate_candidate_identity
    metadata=dict(Id='sha256:'+'a'*64,Config=dict(Labels={'org.opencontainers.image.revision':'c'*40}))
    receipt=dict(image_id='sha256:'+'b'*64,source_sha='c'*40)
    with pytest.raises(RuntimeError):validate_candidate_identity(metadata,receipt)


def test_additive_compose_overlay_pins_each_actual_consumer_variant():
    from scripts.hrs_drawdown_release import compose_overlay
    first=dict(family='hrs',variant='hrs-main',consumer=dict(service='hrs-strategy',container='trading_system-hrs'))
    other=dict(family='hrs',variant='hrs-observer',consumer=dict(service='hrs-acceptance-reporter',container='trading_system-hrs-acceptance'))
    images={'hrs-main':'digest-main','hrs-observer':'digest-observer'}
    overlay=compose_overlay([first,other],images)
    assert overlay==dict(services={'hrs-strategy':dict(image='digest-main',restart='no'),'hrs-acceptance-reporter':dict(image='digest-observer')})


def test_compose_comparison_rejects_unrelated_environment_rewrite():
    from scripts.hrs_drawdown_release import validate_effective_compose
    before=dict(services={'hrs-strategy':dict(image='old',environment={'A':'1'},restart='unless-stopped')})
    after=dict(services={'hrs-strategy':dict(image='new',environment={'A':'2'},restart='no')})
    with pytest.raises(RuntimeError):validate_effective_compose(before,after,dict(services={'hrs-strategy':dict(image='new',restart='no')}))


def test_bundle_inventory_requires_all_executable_dependencies(tmp_path):
    from scripts.hrs_drawdown_release import verify_bundle_inventory
    path=tmp_path/'scripts/hrs_drawdown_release.py';path.parent.mkdir();path.write_text('x')
    import hashlib
    with pytest.raises(RuntimeError):verify_bundle_inventory(tmp_path,{'scripts/hrs_drawdown_release.py':hashlib.sha256(b'x').hexdigest()})


def test_stage_validation_failure_still_fences_created_candidate(tmp_path,monkeypatch):
    import scripts.hrs_drawdown_release as mod
    ops=object.__new__(mod.ProductionOps);ops.state=tmp_path;ops.owned_state=True;ops.mutated=[];ops.created_ids=['new-id']
    calls=[]
    monkeypatch.setattr(mod,'run',lambda *args,**kwargs:calls.append(args) or '')
    monkeypatch.setattr(mod,'inspect',lambda ident:dict(State=dict(Running=False)))
    ops.fail_closed([])
    assert ('docker','update','--restart=no','new-id') in calls


def test_missing_historical_compose_source_is_preserved_as_missing(tmp_path):
    from scripts.hrs_drawdown_release import validate_stack_sources
    missing=tmp_path/'retired-overlay.json'
    validate_stack_sources({str(missing):None})
    missing.write_text('{}')
    with pytest.raises(RuntimeError):validate_stack_sources({str(missing):None})


def test_compose_config_renders_all_profiles_without_starting_services(tmp_path,monkeypatch):
    import scripts.hrs_drawdown_release as mod
    ops=object.__new__(mod.ProductionOps);ops.project=tmp_path
    files=[str(tmp_path/'semantic-compose.yml'),str(tmp_path/'compose.images.json')]
    calls=[]
    def render(*args,**kwargs):
        calls.append(args)
        return '{"services":{"ai-tuner-funding-schedule":{"image":"candidate"}}}'
    monkeypatch.setattr(mod,'run',render)
    result=ops.compose_config(files)
    assert result['services']['ai-tuner-funding-schedule']['image']=='candidate'
    command=calls[0]
    assert command[:2]==('docker','compose')
    assert command[command.index('--profile')+1]=='*'
    assert command[-3:]==('config','--format','json')
    assert [command[i+1] for i,arg in enumerate(command) if arg=='-f']==files
    assert not any(arg in ('up','start','restart') for arg in command)


@pytest.fixture
def ci_label_stage(tmp_path,monkeypatch):
    """模拟 Docker create 合并镜像 Labels，保留真实严格运行配置校验器。"""
    import copy
    import json
    import scripts.hrs_drawdown_release as mod
    ops=object.__new__(mod.ProductionOps)
    ops.bundle=tmp_path;ops.state=tmp_path/'state';ops.state.mkdir();ops.created_ids=[]
    ops.source='a'*40
    variant='hrs-main';ref='ghcr.io/bearflower/trading-hrs@sha256:'+'b'*64
    base='ghcr.io/bearflower/trading-hrs@sha256:'+'c'*64
    image_id='sha256:'+'d'*64
    metadata=dict(Id=image_id,Created='2026-12-07T00:00:00Z',Config=dict(Labels={
        'org.opencontainers.image.revision':ops.source,'codex.hrs_drawdown_budget.base_image':base}))
    path='shared/entry_risk_policy.py';expected={path:'e'*64}
    version='GIT_SHA='+ops.source+'\n'
    ops.images={variant:ref};ops.manifest=dict(version=version,services={variant:dict(base_image=base,expected=expected)})
    old=dict(Id='f'*64,Name='/trading_system-hrs',Config=dict(Env=['UNCHANGED=value'],Labels={'user.keep':'original'},
        Image='old-image',Cmd=['python','-m','strategies.hrs.main']),HostConfig=dict(RestartPolicy={'Name':'unless-stopped','MaximumRetryCount':0}),
        NetworkSettings=dict(Networks={}),Mounts=[])
    ops.before={'trading_system-hrs':old}
    receipts=tmp_path/'release-candidates';receipts.mkdir()
    (receipts/(variant+'.json')).write_text(json.dumps(dict(image_id=image_id,source_sha=ops.source)))
    def run(*args,**kwargs):
        if args[:3]==('docker','image','inspect'):return json.dumps([metadata])
        if args[:2]==('docker','pull'):return ''
        if '/app/VERSION' in args:return version
        if 'sha256sum' in args:return expected[path]+'  /app/'+path
        raise AssertionError(args)
    created=[];actual={}
    def create(name,body):
        created.append(copy.deepcopy(body))
        config={k:copy.deepcopy(v) for k,v in body.items() if k not in ('HostConfig','NetworkingConfig')}
        config['Labels']={**metadata['Config']['Labels'],**config['Labels']}
        actual.update(Config=config,HostConfig=copy.deepcopy(body['HostConfig']),NetworkSettings=dict(Networks={}))
        return 'new-candidate'
    monkeypatch.setattr(mod,'run',run);monkeypatch.setattr(mod,'create_container',create)
    monkeypatch.setattr(mod,'inspect',lambda ident:copy.deepcopy(actual))
    row=dict(family='hrs',variant=variant,consumer=dict(container='trading_system-hrs'))
    return ops,row,metadata,created,actual,old


def test_stage_binds_reviewed_ci_base_label_before_exact_docker_validation(ci_label_stage):
    import copy
    ops,row,metadata,created,actual,old=ci_label_stage
    original=copy.deepcopy(old)
    staged=ops.stage(row)
    key='codex.hrs_drawdown_budget.base_image'
    assert created[0]['Labels'][key]==metadata['Config']['Labels'][key]
    assert actual['Config']['Labels']==staged['body']['Labels']
    assert staged['body']['Labels']['user.keep']=='original'
    assert actual['HostConfig']==staged['body']['HostConfig']
    assert old==original


@pytest.mark.parametrize('label',[None,'ghcr.io/bearflower/trading-hrs@sha256:'+'0'*64])
def test_stage_rejects_missing_or_unreviewed_ci_base_label_before_create(ci_label_stage,label):
    ops,row,metadata,created,actual,old=ci_label_stage
    key='codex.hrs_drawdown_budget.base_image'
    if label is None:metadata['Config']['Labels'].pop(key)
    else:metadata['Config']['Labels'][key]=label
    with pytest.raises(RuntimeError,match='candidate reviewed base image label mismatch'):ops.stage(row)
    assert created==[]
