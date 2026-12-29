"""七日巡检归档中的故障模式，全部使用合成证据。"""
import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from ai_tuner.ops import daily_digest as digest, digest_outbox as outbox, hrs_observation as hrs
from ai_tuner.ops import log_retention_check as logs, inspection_log_severity as levels
from strategies.grid.execution import dashboard_snapshot as grid
NOW = dt.datetime(2026,12,13,7,35,tzinfo=outbox.TZ)


@pytest.mark.asyncio
async def test_stale_heartbeat_blocks_before_fill_or_remote_reads(tmp_path):
    path = tmp_path/'beat'
    path.write_text(json.dumps(dict(updated_at_ms=1)))
    client = SimpleNamespace(pm=False, journal_identity=AsyncMock())
    with pytest.raises(grid.SnapshotPending, match='heartbeat stale'):
        await grid.collect(tmp_path/'not_opened', None, path, client, 345121000)
    client.journal_identity.assert_not_called()


def test_grid_reader_and_executor_must_share_real_heartbeat_and_journal():
    def container(name, beat, ro, directory='/grid'):
        return dict(Name='/trading_system-'+name, State={'Running': True},
            Config=dict(Env=['GRID_SUBACCOUNT_MODE=classic','GRID_EXECUTION_DB=/app/data/classic.db',
                             'GRID_EXECUTION_HEARTBEAT=/app/data/'+beat]),
            Mounts=[dict(Type='bind',Source=directory,Destination='/app/data',RW=not ro)])
    executor = container('grid-executor','beat',False)
    observer = container('grid-dashboard-exporter','beat',True)
    assert logs.grid_binding_issues([executor,observer]) == []
    for reader in [container('grid-dashboard-exporter','old',True),
                   container('grid-dashboard-exporter','beat',True,'/other'),
                   container('grid-dashboard-exporter','beat',False)]:
        assert logs.grid_binding_issues([executor,reader])


def test_formatted_warning_is_not_an_untyped_error():
    assert levels.severity('2026-12-13 02:32:48,367 WARNING services.aggtrade_collector.main request timeout')=='warning'
    assert levels.severity('2026-12-13 02:32:48,367 ERROR services.aggtrade_collector.main failed')=='error'


def test_skip_and_missing_not_healthy():
    rows = {k:dict(status='ok',summary='',text='ok') for k in outbox.SECTION_KEYS}
    rows['profit'].update(status='skip',summary='未执行')
    assert '跳过' in digest.overview(rows) and '全部正常' not in digest.overview(rows)
    del rows['xau']
    assert '未生成' in digest.overview(rows)


def test_precomputed_observations_not_run_twice(monkeypatch,tmp_path):
    monkeypatch.setenv('DIGEST_OUTBOX_DIR',str(tmp_path))
    for k in ('mtpcs','hrs_observation'):
        outbox.publish(k,k,status='warn',now=NOW-dt.timedelta(minutes=7))
    for m in (digest.hrs_observation,digest.mtpcs_observation):
        monkeypatch.setattr(m,'prepare_digest',lambda **kw:pytest.fail('重复执行'))
    digest.prepare_missing([tmp_path],NOW,dry_run=False)


def test_report_source_rejects_wrong_key_and_naive_dates(monkeypatch,tmp_path):
    monkeypatch.setenv('DIGEST_OUTBOX_DIR',str(tmp_path))
    for change in [dict(key='profit'),dict(generated_at='2026-12-13T07:34:00'),dict(text=None)]:
        f=outbox.publish('logs','原文',status='ok',now=NOW)
        f.write_text(json.dumps({**json.loads(f.read_text()),**change}))
        rows,warnings=outbox.read_all([tmp_path],NOW.date())
        assert not rows and warnings


def test_no_loss_when_digest_is_larger_than_two_payloads():
    s='行情校验🌏"\\'*9000
    messages=digest.build_messages({'logs':dict(text=s,status='error',summary='超时')}, NOW)
    assert len(messages)>2 and all(digest.payload_bytes(m)<=digest.MAX_PAYLOAD_BYTES for m in messages)
    assert sum(m.count('🌏') for m in messages)==9000


@pytest.mark.asyncio
@pytest.mark.parametrize('minute,kind,expected', [
    (32, 'none', 0), (33, 'none', 1), (35, 'none', 1), (38, 'none', 0),
    (34, 'published', 0), (35, 'archived', 0), (35, 'broken', 0),
])
async def test_only_read_only_xau_can_catch_up_in_morning_window(minute, kind, expected, tmp_path, monkeypatch):
    from ai_tuner.monitor.xau_shadow_patrol import XAUShadowPatrol
    monkeypatch.setenv('DIGEST_OUTBOX_DIR', str(tmp_path))
    if kind == 'published':
        outbox.publish('xau', '完成', status='ok', now=NOW)
    if kind == 'archived':
        archive = tmp_path/'archive'/NOW.date().isoformat()
        archive.mkdir(parents=True)
        (archive/'xau.json').touch()
    if kind == 'broken':
        (tmp_path/'xau.json').write_text('!')
    patrol = XAUShadowPatrol(None, None, now=lambda: NOW.replace(minute=minute))
    patrol.run_once = AsyncMock()
    await patrol.recover_missing()
    assert patrol.run_once.await_count == expected
    if expected:
        patrol.run_once.assert_awaited_once_with(outbox_only=True)


def test_disk_trend_uses_only_consecutive_timestamped_archives(tmp_path):
    def create(days, free):
        stamp = NOW - dt.timedelta(days=days)
        root = tmp_path/'archive'/stamp.date().isoformat()
        root.mkdir(parents=True, exist_ok=True)
        (root/'logs.json').write_text(json.dumps(dict(
            generated_at=stamp.isoformat(), key='logs', status='error',
            text=f'journal: example；根分区剩余: {free} GB')))
    for days, free in enumerate([12.02, 12.83, 13.66, 14.38, 2.09, 7.37], 1):
        create(days, free)
    trend = logs.disk_trend(tmp_path, NOW, 11490000000)
    assert '4 天' in trend and '2.89 GB' in trend and '0.72 GB' in trend
    (tmp_path/'archive'/'2026-12-11'/'logs.json').write_text('bad')
    assert '1 天' in logs.disk_trend(tmp_path, NOW, 11490000000)
    create(1, '9.30')
    assert '增加' in logs.disk_trend(tmp_path, NOW, 11490000000)
    (tmp_path/'archive'/'2026-12-12'/'logs.json').unlink()
    assert not logs.disk_trend(tmp_path, NOW, 11490000000)


@pytest.mark.parametrize('stamp,ok', [
    ('2026-12-12T10:05:00+08:00', True), ('2026-12-12T02:05:00+00:00', True),
    ('2026-12-08T10:05:00+08:00', False), ('2026-12-13T10:05:00+08:00', False),
    ('2026-12-12T10:05:00', False), (None, False),
])
def test_shadow_report_must_cover_last_morning_slot(stamp, ok):
    from ai_tuner.ops import hrs_acceptance as inspector
    assert (inspector.shadow_age_issue({'as_of': stamp}, NOW) is None) == ok


def test_expired_preview_only_shown_as_historical(monkeypatch, tmp_path, capsys):
    from ai_tuner.ops import hrs_acceptance as inspector

    old = dict(status='PREVIEW', as_of='2020-01-01T10:05:00+08:00')
    monkeypatch.setattr(inspector, 'read_shadow', lambda: old)
    monkeypatch.setattr(inspector, 'read_journal', lambda *_: ([], [], [], [], True))
    monkeypatch.setattr(inspector, 'read_hrs_evidence', lambda: None)

    def probe(*args, **kwargs):
        assert json.loads(kwargs['input'])['shadow'] == old
        data = dict(issues=[], samples=[], positions=[], reservations=0, policies=[], monthly=None)
        return SimpleNamespace(returncode=0, stdout=json.dumps(data))

    monkeypatch.setattr(inspector.subprocess, 'run', probe)
    inspector.run_daily(SimpleNamespace(state=tmp_path/'state', dry_run=True))
    report = capsys.readouterr().out
    assert '仅为历史影子结果' in report and '影子核验过期' in report
    assert '全账户自动分配预览状态待确认' in report
    assert '全账户自动分配预览已生成' not in report
