"""Four-strategy morning report regression. No Docker or external traffic."""
import datetime as dt
import pytest
from ai_tuner.ops import daily_digest as digest, digest_outbox as box, log_retention_check as logs

NOW = dt.datetime(2026,12,15,7,35,tzinfo=box.TZ)


def test_retired_sections_cannot_replace_missing_reports(monkeypatch,tmp_path):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setenv('DIGEST_OUTBOX_DIR',str(tmp_path))
    for key in box.SECTION_KEYS:
        if key != 'grid':
            box.publish(key,key+' body',status='ok',now=NOW)
    items, warnings = digest.collect([tmp_path],NOW.date())
    assert len(items)==5 and 'hrs' not in items and warnings
    assert '未生成' in digest.overview(items)
    def fill(_):
        box.publish('grid','grid body',status='ok',now=NOW)
    monkeypatch.setattr(digest.time,'sleep',fill)
    rows,_=digest.wait_for_sections([tmp_path],NOW.date(),1)
    assert len(rows)==6 and 'grid' in rows
    msg=digest.render(rows,NOW)
    assert '8/8' in msg and 'HRS 生产只读' not in msg
    digest.archive(rows,NOW)
    assert (tmp_path/'hrs.json').exists()


def test_no_retired_observation_query(monkeypatch,tmp_path):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setattr(digest.hrs_observation,'prepare_digest',lambda **kw:pytest.fail('retired'))
    monkeypatch.setattr(digest.mtpcs_observation,'prepare_digest',lambda **kw:'active')
    assert digest.prepare_missing([tmp_path],NOW,dry_run=True)=={'mtpcs':'active'}
    monkeypatch.setenv('TRADING_PORTFOLIO','typo')
    with pytest.raises(ValueError):
        digest.overview({})


def test_only_confirmed_stopped_hrs_is_retired():
    def item(name='trading_system-hrs',service='hrs-strategy',state='exited',restart='unless-stopped'):
        return dict(Name='/'+name, Config={'Labels':{'com.docker.compose.service':service}},
                    State={'Status':state,'Running':state=='running'},
                    HostConfig={'RestartPolicy':{'Name':restart}})
    other=item('grid','grid')
    active,retired,issues=logs.hrs_inventory([item(),other])
    assert active==[other] and len(retired)==1 and not issues
    for bad in (item(state='running'),item(service='other'),item(name='copy'),item(restart='always')):
        active,retired,issues=logs.hrs_inventory([bad])
        assert active==[bad] and not retired and issues


def test_retired_timer_restart_or_unknown_result_is_reported(monkeypatch):
    events=[]
    def query(*args):
        events.append(args[-1])
        return 'ActiveState=inactive\nUnitFileState=disabled\n'
    monkeypatch.setattr(logs,'run',query)
    assert logs.hrs_timer_issues()==[]
    assert set(events)=={'hrs-entry-protocol.timer','trading-hrs-acceptance.timer',
                         'trading-hrs-observation-report.timer'}
    for state in ('ActiveState=active\nUnitFileState=disabled','ActiveState=inactive\nUnitFileState=enabled',''):
        monkeypatch.setattr(logs,'run',lambda *args:state)
        assert len(logs.hrs_timer_issues())==3
