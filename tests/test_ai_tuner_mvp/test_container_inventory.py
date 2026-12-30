import pytest

from ai_tuner.ops.container_inventory import partition


def container(name, ident, state="running", restart="unless-stopped"):
    return {"Id": ident, "Name": "/" + name, "State": {"Status": state},
            "HostConfig": {"RestartPolicy": {"Name": restart}}}


def registry():
    return {"version": 1, "entries": [{"id": "a" * 64, "name": "app-before-release",
            "successor": "app", "reason": "已替换，保留回滚证据"}]}


def test_only_registered_stopped_identity_is_retired():
    old = container("app-before-release", "a" * 64, "exited", "no")
    live = container("app", "b" * 64)
    unknown = container("other-probe", "c" * 64, "exited", "no")
    active, retired, issues = partition([old, live, unknown], registry())
    assert active == [live, unknown]
    assert retired == [old]
    assert issues == []


@pytest.mark.parametrize("change", ["running", "restart", "id", "name", "missing_successor"])
def test_retirement_drift_remains_visible(change):
    old = container("app-before-release", "a" * 64, "exited", "no")
    live = container("app", "b" * 64)
    if change == "running": old["State"]["Status"] = "running"
    if change == "restart": old["HostConfig"]["RestartPolicy"]["Name"] = "always"
    if change == "id": old["Id"] = "c" * 64
    if change == "name": old["Name"] = "/renamed"
    items = [old] if change == "missing_successor" else [old, live]
    active, retired, issues = partition(items, registry())
    assert old in active
    assert retired == []
    assert issues


def test_stopped_successor_is_still_monitored():
    old = container("app-before-release", "a" * 64, "exited", "no")
    live = container("app", "b" * 64, "exited")
    active, retired, issues = partition([old, live], registry())
    assert active == [live]
    assert retired == [old]


def test_absent_archived_container_is_not_an_incident():
    live = container("app", "b" * 64)
    assert partition([live], registry()) == ([live], [], [])


def test_missing_successor_alerts_even_after_old_container_was_removed():
    assert partition([], registry())[2]


def test_invalid_registry_fails_closed():
    with pytest.raises(ValueError):
        partition([], {"version": 9, "entries": []})


@pytest.mark.parametrize('name',['trading_system-hrs','ai-tuner-snapshot','trading_system-hrs-acceptance'])
def test_absent_archived_hrs_successor_is_optional_only_in_four(name):
    record = registry()
    record['entries'][0]['successor'] = name
    assert partition([], record)[2]
    assert partition([], record, four=True) == ([], [], [])
    assert partition([], registry(), four=True)[2]
    old = container('app-before-release', 'a'*64, 'exited','no')
    assert partition([old], record, four=True)[2]
    assert partition([container(name, 'b'*64)], record, four=True)[0]
    record['entries'][0]['lifecycle'] = 'invalid'
    with pytest.raises(ValueError):
        partition([], record, four=True)


@pytest.mark.parametrize('mode,enabled,expected',[
    ('legacy', False, ['legacy']), ('four-v1', False, []),
    ('four-v1', True, ['ERROR']*3), ('bad', False, ['ERROR'])])
def test_inspection_uses_timer_drift_instead_of_retired_source(mode, enabled, expected):
    import subprocess
    from scripts.ops.render_four_inspection import render
    source = '''# inspection_container_inventory.py" --inspection
record_result() { echo "$1"; }
check_hrs_acceptance_source() { echo legacy; }
systemctl() { echo "UnitFileState=$UNIT"; echo ActiveState=inactive; }
    check_hrs_acceptance_source
'''
    script = render(source)
    result = subprocess.run(['/bin/bash'], input=script, text=True, capture_output=True, check=True,
                            env={'TRADING_PORTFOLIO':mode, 'UNIT':'enabled' if enabled else 'disabled'})
    assert result.stdout.splitlines() == expected
    with pytest.raises(ValueError):
        render(script)


def lab_fixture():
    from ai_tuner.ops.container_inventory import command_sha256
    item = container('four-test', 'd'*64, restart='no')
    item.update(Config={'Entrypoint':['/bin/sh'],'Cmd':['run'],'User':'1000:1000'},
                Mounts=[], RestartCount=0, Image='sha256:'+'c'*64)
    item['HostConfig'].update(Privileged=False, NetworkMode='none', ReadonlyRootfs=True,
                              CapDrop=['ALL'], SecurityOpt=['no-new-privileges'])
    item['State'].update(ExitCode=0, OOMKilled=False, Error='')
    pin = dict(name='four-test',image=item['Image'],network='none',
               command=command_sha256(item),audit=True)
    return item, {item['Id']:pin}


@pytest.mark.parametrize('change',['id','command','mount','privilege','network','restart','oom','image','name'])
def test_lab_identity_changes_stay_in_production_check(change):
    from ai_tuner.ops.container_inventory import split_inspection_labs
    item,pins=lab_fixture()
    if change=='id': item['Id']='e'*64
    if change=='name': item['Name']='/new'
    if change=='command': item['Config']['Cmd']=['other']
    if change=='image': item['Image']='sha256:'+'a'*64
    if change=='mount': item['Mounts']=[{'Destination':'/app'}]
    if change=='privilege': item['HostConfig']['Privileged']=True
    if change=='network': item['HostConfig']['NetworkMode']='bridge'
    if change=='restart': item['RestartCount']=1
    if change=='oom': item['State']['OOMKilled']=True
    active,labs,problems=split_inspection_labs([item],pins)
    assert active==[item] and not labs and problems


def test_registered_experiment_is_inspection_only():
    from ai_tuner.ops.container_inventory import split_inspection_labs
    item,pins=lab_fixture()
    normal=container('app','b'*64)
    assert split_inspection_labs([item,normal],pins)==([normal],[item],[])
    assert partition([item,normal],registry())[0]==[item,normal]
    pins[item['Id']]['audit']=False
    assert split_inspection_labs([item],pins)[0]==[item]


@pytest.mark.parametrize('change',['errors','stage','dropped','stale','failed','extra','missing','incomplete'])
def test_lab_status_only_clean_complete_counts_are_healthy(change):
    from ai_tuner.ops.container_inventory import lab_round_ok
    import json
    row=dict(i=4,ts='2026-12-16T10:05:00+08:00',counts=dict(native=5,attr=5,facts=5),
             sec=58.0,peak=200,mem=120,risk_sec=25.0,ordinary=600,errors={},stage=None)
    now=1797386810
    assert lab_round_ok(json.dumps(row),now,False)
    if change=='errors':row['errors']={'facts':'Deferred'}
    if change=='stage':row['stage']='request_budget'
    if change=='dropped':row['counts']['native']=4
    if change=='stale':now+=600
    if change=='failed':row['risk_sec']=46
    if change=='extra':row['error']='bad'
    if change=='missing':row.pop('errors')
    assert not lab_round_ok(json.dumps(row),now,change=='incomplete')


def test_disappearing_required_lab_still_alerts():
    from ai_tuner.ops.container_inventory import split_inspection_labs
    item, pins = lab_fixture()
    assert split_inspection_labs([], pins)[2]
    pins[item['Id']]['audit'] = False
    assert not split_inspection_labs([], pins)[2]


def test_completed_lab_requires_activity_and_strict_deadline():
    from ai_tuner.ops.container_inventory import lab_round_ok
    import json
    row = dict(i=1439, ts='2026-12-16T17:16:00+08:00',
               counts=dict(native=1440, attr=1440, facts=1440, activity=44, shadow=1, trial=1),
               sec=58.0, peak=200, mem=120, risk_sec=44.99, ordinary=600, errors={}, stage=None)
    assert lab_round_ok(json.dumps(row), 0, True)
    assert not lab_round_ok(json.dumps(dict(row, risk_sec=45)), 0, True)
    row['counts']['activity'] = 43
    assert not lab_round_ok(json.dumps(row), 0, True)


def test_four_retired_grid_and_research_successors_are_registered_not_hidden():
    from ai_tuner.ops.container_inventory import four_retirement_notices, FOUR_RETIRED_SUCCESSORS
    record = registry()
    record['entries'][0]['successor'] = 'trading_system-grid'
    assert partition([], record)[2]
    assert partition([], record, four=True) == ([], [], [])
    assert partition([], registry(), four=True)[2]
    old = container('app-before-release', 'a'*64, 'exited', 'no')
    assert partition([old], record, four=True) == ([], [old], [])
    # 未登记的停用组件逐项出通知，且通知不能声称通知/投影/看板已被替代
    notices = four_retirement_notices([])
    assert len(notices) == len(FOUR_RETIRED_SUCCESSORS)
    joined = '\n'.join(notices)
    assert '无同功能接替' in joined and '网格通知' in joined and '投影' in joined and '看板' in joined
    present = four_retirement_notices([container('trading_system-grid', 'c'*64)])
    assert len(present) == len(FOUR_RETIRED_SUCCESSORS) - 1


def test_lab_preflight_trace_is_not_a_completed_round(tmp_path, monkeypatch):
    import json
    import time
    import subprocess
    from ai_tuner.ops.container_inventory import inspect_labs
    item, pins = lab_fixture()
    path = tmp_path/'four-labs.json'
    path.write_text(json.dumps(pins))
    row = dict(i=4, ts='2026-12-16T10:05:00+08:00', counts=dict(native=5,attr=5,facts=5),
               sec=58.0, peak=200, mem=120, risk_sec=25.0, ordinary=600, errors={}, stage=None)
    trace = 'REJECT 538604.923 330 False True _Boundary 共享额度仍包含上一分钟的边界秒'
    now = 1797386810
    monkeypatch.setattr(time, 'time', lambda: now)
    lines = [json.dumps(row), trace]
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: '\n'.join(lines))
    assert not inspect_labs([item], path)[-1]
    lines.append('REJECT 538605.01 5 False False _Capacity 共享出口额度不足或仍在冷却')
    assert inspect_labs([item], path)[-1]
    lines.pop()
    lines[0] = json.dumps(dict(row, stage='request_budget'))
    assert inspect_labs([item], path)[-1]
    lines[0] = json.dumps(row)
    now += 600
    assert inspect_labs([item], path)[-1]
