import datetime as dt

from ai_tuner.ops.log_retention_check import TZ, render


def test_report_flags_unhealthy_and_short_retention():
    now = dt.datetime(2026, 11, 13, 9, tzinfo=TZ)
    report = render({
        "now": now,
        "configured": {"kline-service", "grid-executor"},
        "required": {"kline-service", "grid-executor"},
        "optional": set(),
        "rows": [
            {"service": "kline-service", "state": "running", "health": "healthy", "driver": "journald", "first": now - dt.timedelta(days=3), "last": now, "current_error": False, "history_first": now - dt.timedelta(days=3), "history_last": now, "history_error": False, "config_files": ""},
            {"service": "grid-executor", "state": "running", "health": "unhealthy", "driver": "journald", "first": now - dt.timedelta(hours=2), "last": now, "current_error": False, "history_first": now - dt.timedelta(hours=2), "history_last": now, "history_error": False, "config_files": ""},
        ],
        "journal": "Archived and active journals take up 300.0M in the file system.",
        "free": 16_000_000_000,
    })
    assert "2 个服务可查窗口不足 14 天" in report
    assert "grid-executor 状态 running/unhealthy" in report
    assert "根分区剩余不足" not in report


def test_new_service_retention_waits_for_start_date():
    now = dt.datetime(2026, 11, 13, 9, tzinfo=TZ)
    report = render({
        "now": now,
        "configured": {"execution-facts-collector"},
        "required": {"execution-facts-collector"},
        "optional": set(),
        "rows": [{"service": "execution-facts-collector", "state": "running", "health": "healthy", "driver": "journald", "first": now - dt.timedelta(days=3), "last": now, "current_error": False, "history_first": now - dt.timedelta(days=3), "history_last": now, "history_error": False, "config_files": ""}],
        "journal": "Archived and active journals take up 300.0M in the file system.",
        "free": 16_000_000_000,
    })
    assert "可查窗口不足 14 天" not in report


def test_collect_keeps_current_instance_and_retention_separate(monkeypatch, tmp_path):
    import json
    import subprocess

    from ai_tuner.ops import log_retention_check as check

    now = dt.datetime(2026, 11, 20, 9, tzinfo=TZ)
    old = now - dt.timedelta(days=15)
    drivers = {
        "market-cap-service": "json-file",
        "hrs-acceptance-reporter": "json-file",
        "grid-strategy": "journald",
        "kline-service": "journald",
    }
    containers = [
        {
            "Id": service + "-id",
            "Name": "/" + service,
            "Config": {"Labels": {"com.docker.compose.service": service}},
            "State": {"Status": "running", "Health": {"Status": "healthy"}},
            "HostConfig": {"LogConfig": {"Type": driver}},
        }
        for service, driver in drivers.items()
    ]
    containers[2]["Config"]["Labels"] = {}
    config = {
        "name": "trading_system",
        "services": {
            service: {"container_name": service}
            for service in ("grid-strategy", "kline-service")
        },
    }

    def fake_run(*args):
        if args[0] == 'systemd-analyze':
            return '[Journal]\nStorage=persistent\nSystemMaxUse=8G\nSystemKeepFree=5G\nMaxRetentionSec=21day\n'
        if args[-1] == "--profiles":
            return ""
        # --services 返回默认清单（与 config 中 services 一致，因为无 profile）
        if args[-1] == "--services":
            return "grid-strategy\nkline-service\n"
        if args[-2:] == ("--format", "json"):
            return json.dumps(config)
        if args[:3] == ("docker", "ps", "-aq"):
            return "market-id reporter-id kline-id"
        if args[:3] == ("docker", "ps", "-a"):
            return "grid-strategy\n"
        if args == ("docker", "inspect", "grid-strategy"):
            return json.dumps([containers[2]])
        if args[:2] == ("docker", "inspect"):
            return json.dumps(containers[:2] + containers[3:])
        if args == ("journalctl", "--disk-usage"):
            return "300M"
        if args[0] == "df":
            return "Avail\n16000000000"
        raise AssertionError(args)

    def fake_journal(field, value, *, latest):
        if field == "CONTAINER_NAME":
            return now if latest else old
        assert field == "CONTAINER_ID_FULL"
        if value == "kline-service-id":
            raise subprocess.CalledProcessError(1, "journalctl")
        assert value == "grid-strategy-id"
        return None

    def fake_docker_logs(container_id):
        if container_id == "market-cap-service-id":
            return now - dt.timedelta(hours=2), now - dt.timedelta(hours=1)
        assert container_id == "hrs-acceptance-reporter-id"
        return None, None

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(check, "run", fake_run)
    monkeypatch.setattr(check, "journal_time", fake_journal)
    monkeypatch.setattr(check, "docker_log_range", fake_docker_logs, raising=False)
    report = check.render(check.collect(tmp_path, now))

    assert "容器: 4 个；基础 Compose: 2 个；可选 profile 服务: 0 个" in report
    assert "当前实例 11-20 07:00 → 11-20 08:00" in report
    assert "hrs-acceptance-reporter 当前实例无日志" in report
    assert "grid-strategy 当前实例无日志" in report
    assert "kline-service 当前实例日志查询失败" in report
    assert "kline-service 当前实例无日志" not in report
    assert "服务 journal 11-05 09:00 → 11-20 09:00" in report
    assert "可查窗口不足 14 天" not in report


def test_docker_log_range_uses_full_id_and_reads_both_streams(monkeypatch):
    from ai_tuner.ops import log_retention_check as check

    def fake_run(args, **kwargs):
        assert args == ["docker", "logs", "--timestamps", "full-id"]
        assert kwargs["stderr"] == check.subprocess.STDOUT
        return check.subprocess.CompletedProcess(args, 0, stdout=(
            "2026-11-20T00:23:57.123456789Z stderr\n"
            "2026-11-19T15:20:02.123456789Z stdout\n"
        ))

    monkeypatch.setattr(check.subprocess, "run", fake_run)
    first, last = check.docker_log_range("full-id")
    assert first == dt.datetime(2026, 11, 19, 23, 20, 2, 123456, tzinfo=TZ)
    assert last == dt.datetime(2026, 11, 20, 8, 23, 57, 123456, tzinfo=TZ)


def test_collect_replaced_label_does_not_hide_unlabelled_live_instance(monkeypatch, tmp_path):
    import json
    from ai_tuner.ops import log_retention_check as check

    now = dt.datetime(2026, 11, 26, 9, tzinfo=TZ)
    old = {"Id": "a" * 64, "Name": "/hrs-before-release",
           "Config": {"Labels": {"com.docker.compose.service": "hrs"}},
           "State": {"Status": "exited", "Health": {"Status": "unhealthy"}},
           "HostConfig": {"LogConfig": {"Type": "journald"}, "RestartPolicy": {"Name": "no"}}}
    live = {**old, "Id": "b" * 64, "Name": "/hrs", "Config": {"Labels": {}},
            "State": {"Status": "running", "Health": {"Status": "healthy"}}}
    (tmp_path / '.ops').mkdir()
    (tmp_path / '.ops/container_retirements.json').write_text(json.dumps({"version": 1, "entries": [
        {"id": old["Id"], "name": "hrs-before-release", "successor": "hrs", "reason": "已替换"}]}))

    def fake_run(*args):
        if args[0] == 'systemd-analyze':
            return '[Journal]\nStorage=persistent\nSystemMaxUse=8G\nSystemKeepFree=5G\nMaxRetentionSec=21day\n'
        if args[-1] == '--profiles': return ''
        if args[-1] == '--services': return 'hrs\n'
        if args[-2:] == ('--format', 'json'):
            return json.dumps({"name": "trading_system", "services": {"hrs": {"container_name": "hrs"}}})
        if args[:3] == ('docker', 'ps', '-aq'): return old['Id']
        if args[:3] == ('docker', 'ps', '-a'): return 'hrs\nhrs-before-release'
        if args == ('docker', 'inspect', 'hrs'): return json.dumps([live])
        if args[:2] == ('docker', 'inspect'): return json.dumps([old])
        if args[0] == 'journalctl': return '300M'
        if args[0] == 'df': return 'Avail\n16000000000'
        raise AssertionError(args)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(check, 'run', fake_run)
    monkeypatch.setattr(check, 'journal_range', lambda *args: (now-dt.timedelta(days=15), now))
    data = check.collect(tmp_path, now)
    assert len(data['rows']) == 1
    assert data['rows'][0]['state'] == 'running'
    assert data['retired'] == ['hrs-before-release']
    assert check.evaluate(data) == []
    assert '退役实例: 1' in check.render(data)


def test_inventory_drift_is_reported():
    from ai_tuner.ops.log_retention_check import evaluate
    data = {'now': dt.datetime.now(TZ), 'rows': [],
            'configured': {'hrs', 'income-attribution'},
            'required': {'hrs'}, 'optional': {'income-attribution'},
            'free': 16_000_000_000, 'journal': '300M',
            'inventory_issues': ['退役登记状态漂移或接替实例缺失: hrs-before-release']}
    assert '退役登记状态漂移或接替实例缺失: hrs-before-release' in evaluate(data)
    # income-attribution 在 optional 里，不在 rows 和 required 里，不应报 missing
    assert '缺少容器: hrs' in evaluate(data)
    assert 'income-attribution' not in evaluate(data)


def test_optional_service_not_in_rows_does_not_trigger_missing(monkeypatch, tmp_path):
    """income-attribution 仅 optional 且不在 rows → 不报 missing；required 服务缺失才报。"""
    import json
    from ai_tuner.ops import log_retention_check as check

    now = dt.datetime(2026, 11, 30, 9, tzinfo=TZ)
    containers = [
        {
            "Id": "kline-service-id", "Name": "/kline-service",
            "Config": {"Labels": {"com.docker.compose.service": "kline-service"}},
            "State": {"Status": "running", "Health": {"Status": "healthy"}},
            "HostConfig": {"LogConfig": {"Type": "journald"}},
        },
    ]

    def fake_run(*args):
        if args[0] == 'systemd-analyze':
            return '[Journal]\nStorage=persistent\nSystemMaxUse=8G\nSystemKeepFree=5G\nMaxRetentionSec=21day\n'
        if args[-1] == '--profiles': return 'attribution'
        # --services 默认清单不含 income-attribution（它在 attribution profile 里）
        if args[-1] == '--services': return 'kline-service\n'
        if args[-2:] == ('--format', 'json'):
            return json.dumps({
                "name": "trading_system",
                "services": {
                    "kline-service": {"container_name": "kline-service"},
                    "income-attribution": {"container_name": "income-attribution"},
                }
            })
        if args[:3] == ('docker', 'ps', '-aq'): return 'kline-service-id'
        if args[:3] == ('docker', 'ps', '-a'): return 'kline-service\n'
        if args[:2] == ('docker', 'inspect'): return json.dumps(containers)
        if args == ('journalctl', '--disk-usage'): return '300M'
        if args[0] == 'df': return 'Avail\n16000000000'
        raise AssertionError(args)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(check, 'run', fake_run)
    monkeypatch.setattr(check, 'journal_time', lambda *args, **kwargs: now)
    data = check.collect(tmp_path, now)

    # required 只有 kline-service（在 rows 里），optional 是 income-attribution
    assert data['required'] == {'kline-service'}
    assert data['optional'] == {'income-attribution'}

    issues = check.evaluate(data)
    # income-attribution 未启用，不在 rows 里，但它是 optional → 不报 missing
    assert not any('income-attribution' in issue for issue in issues)
    # 也不能报 "缺少容器" 因为 required 服务 kline-service 在 rows 里
    assert not any('缺少容器' in issue for issue in issues)

    rendered = check.render(data)
    assert '可选 profile 服务: 1 个' in rendered
    assert '未启用的可选 profile 服务: income-attribution' in rendered


def test_optional_service_present_is_still_checked_for_health(tmp_path, monkeypatch):
    """optional 服务在 rows 里仍然被检查健康/日志/窗口。"""
    from ai_tuner.ops.log_retention_check import evaluate
    now = dt.datetime.now(TZ)
    data = {
        "now": now,
        "configured": {"kline-service", "income-attribution"},
        "required": {"kline-service"},
        "optional": {"income-attribution"},
        "rows": [
            {"service": "kline-service", "state": "running", "health": "healthy", "driver": "journald",
             "first": now - dt.timedelta(days=1), "last": now, "current_error": False,
             "history_first": now - dt.timedelta(days=1), "history_last": now, "history_error": False, "config_files": ""},
            {"service": "income-attribution", "state": "running", "health": "unhealthy", "driver": "journald",
             "first": now - dt.timedelta(hours=1), "last": now, "current_error": False,
             "history_first": now - dt.timedelta(hours=1), "history_last": now, "history_error": False, "config_files": ""},
        ],
        "journal": "300M", "free": 16_000_000_000,
    }
    issues = evaluate(data)
    # optional 服务虽然不报 missing，但仍要检查健康
    assert any('income-attribution 状态 running/unhealthy' in issue for issue in issues)


def test_market_cap_idle_requires_exact_profile_identity_and_live_response(monkeypatch):
    from ai_tuner.ops import log_retention_check as check
    import json
    state = {'Status':'running','Health':{'Status':'healthy'}}
    item = {'Id':'a'*64,'Name':'/trading_system-market-cap','State':state,
            'Config':{'Cmd':['python','-m','services.market_cap.main'],
                      'Labels':{'com.docker.compose.service':'market-cap-service'}}}
    stats = dict(status='ok', assets=42, requests=0, cache_hits=0, coingecko_calls=0,
                 coinmarketcap_calls=0, coingecko_429=0, coinmarketcap_429=0)
    calls = []
    def probe(*args):
        calls.append(args)
        return json.dumps(stats)
    monkeypatch.setattr(check,'run',probe)
    monkeypatch.setenv('TRADING_PORTFOLIO','legacy')
    assert not check.quiet_worker_heartbeat(item,'trading_system')
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    assert check.quiet_worker_heartbeat(item,'trading_system')
    assert len(calls)==1 and calls[0][:3]==('docker','exec',item['Id'])
    for k, v in [('requests',1),('requests',False),('assets',0),('coingecko_429',1),
                 ('status','error')]:
        old=stats[k]
        stats[k]=v
        assert not check.quiet_worker_heartbeat(item,'trading_system')
        stats[k]=old
    stats.update(requests=72, cache_hits=1242, coingecko_calls=37, coinmarketcap_calls=2,
                 coingecko_429=2)
    coverage = 'shared_market_cap_coverage ' + ' '.join(
        f'{key}={value}' for key, value in stats.items() if key not in ('status','assets'))
    monkeypatch.setattr(check, 'run', lambda *a: coverage if a[1]=='logs' else json.dumps(stats))
    assert check.quiet_worker_heartbeat(item, 'trading_system')
    stats['requests'] += 1
    assert not check.quiet_worker_heartbeat(item, 'trading_system')
    stats['requests'] -= 1
    item['Config']['Cmd']=['other']
    assert not check.quiet_worker_heartbeat(item,'trading_system')


def test_research_health_duplicate_keeps_real_failure_and_other_successors(monkeypatch):
    from ai_tuner.ops import log_retention_check as check
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    name='trading_system-mtpcs-direction-shadow'
    now=dt.datetime(2026,12,17,7,35,tzinfo=TZ)
    data=dict(now=now,configured=set(),journal='2G',free=20_000_000_000,
              inventory_issues=['生命周期登记的接替实例未通过健康检查: '+name,
                                '生命周期登记的接替实例未通过健康检查: other'],
              rows=[dict(service='mtpcs-direction-shadow', container_name=name, state='running',
                         health='unhealthy',driver='journald',current_error=False,history_error=False,
                         first=now,last=now,history_first=now,history_last=now)])
    issues=check.evaluate(data)
    matching=[x for x in issues if name in x]
    assert len(matching)==1 and 'unhealthy' in matching[0] and '研究' in matching[0]
    assert any('other' in x for x in issues)
    assert any('不足 14 天' in x for x in issues)
