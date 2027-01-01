from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from ai_tuner.monitor.xau_shadow_patrol import XAUShadowPatrol, daily_patrol_trigger


UTC = timezone.utc


class FakeDB:
    def __init__(self, now):
        self.now = now
        self.queries = []
        self.calls = []

    async def fetch_all(self, query, *args):
        self.queries.append(query)
        if "shadow_decision_events" in query:
            return [
                dict(profile_id=profile, run_id="run-1", scheduled_at=self.now.replace(minute=0, second=0, microsecond=0),
                     data_quality_reason=None, decision="no_signal", feature_snapshot=json.dumps({"atr_filter": {"history_count": 100, "final_threshold": 0.01}}))
                for profile in ("xau_calibrated", "xau_original", "xau_aggressive")
            ]
        if "shadow_runs" in query:
            return [dict(run_id="run-1", instance_id="mtcps_xau_calibrated_shadow", status="active", started_at=self.now - timedelta(days=1), ended_at=None)]
        return []

    async def fetch_one(self, query, *args):
        self.queries.append(query)
        self.calls.append((query, args))
        if "registered_symbols" in query:
            return dict(expires_at=(self.now + timedelta(days=6)).replace(tzinfo=None), status="active", intervals=["1h", "4h", "1d"])
        if "kline_xauusdt_" in query:
            return {"n": 100, "latest_open_time": self.now}
        return {"n": 0, "recent_gaps": 0}


@pytest.mark.asyncio
async def test_patrol_reads_only_and_sends_full_report():
    now = datetime(2026, 11, 13, 6, 35, tzinfo=UTC)
    db = FakeDB(now)
    notifier = AsyncMock()
    notifier.send.return_value = True
    patrol = XAUShadowPatrol(db, notifier, now=lambda: now)

    result = await patrol.run_once()

    assert result["ok"] is False
    assert "运行身份未核验" in result["message"]
    assert result["sent"] is True
    assert "xau_calibrated" in result["message"]
    assert "续期" in result["message"]
    assert "100" in result["message"]
    notifier.send.assert_awaited_once()
    assert notifier.send.call_args.kwargs["project"] == "xau_monitor"
    assert all(q.lstrip().upper().startswith("SELECT") for q in db.queries)


@pytest.mark.asyncio
async def test_missing_event_or_quality_degradation_is_reported():
    now = datetime(2026, 11, 13, 6, 35, tzinfo=UTC)
    db = FakeDB(now)
    original = db.fetch_all

    async def degraded(query, *args):
        rows = await original(query, *args)
        if "shadow_decision_events" in query:
            rows = [r for r in rows if r["profile_id"] != "xau_calibrated"]
            rows[0]["data_quality_reason"] = "missing_4h"
        return rows

    db.fetch_all = degraded
    notifier = AsyncMock()
    notifier.send.return_value = True
    result = await XAUShadowPatrol(db, notifier, now=lambda: now).run_once()
    assert result["ok"] is False
    assert "缺失" in result["message"]
    assert "missing_4h" in result["message"]


def test_daily_patrol_fires_at_0733_beijing_only():
    cst = ZoneInfo("Asia/Shanghai")
    trigger = daily_patrol_trigger()
    before = datetime(2026, 11, 13, 7, 32, tzinfo=cst)
    after = datetime(2026, 11, 13, 7, 34, tzinfo=cst)
    assert trigger.get_next_fire_time(None, before) == datetime(2026, 11, 13, 7, 33, tzinfo=cst)
    assert trigger.get_next_fire_time(None, after) == datetime(2026, 11, 14, 7, 33, tzinfo=cst)


@pytest.mark.asyncio
async def test_daily_patrol_checks_current_due_hour():
    now = datetime(2026, 11, 13, 23, 45, tzinfo=UTC)
    db = FakeDB(now)
    notifier = AsyncMock()
    notifier.send.return_value = True
    await XAUShadowPatrol(db, notifier, now=lambda: now).run_once()
    gap_call = next(call for call in db.calls if "generate_series" in call[0])
    assert gap_call[1][1] == (now-timedelta(minutes=20)).replace(minute=0,second=0,microsecond=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("total,recent,expected", [
    (11, 0, "历史跨 run 重复超出基线"),
    (2, 1, "过去24小时新增跨 run 重复事件"),
    (11, None, "重复事件时间未核验"),
])
async def test_duplicate_window(total, recent, expected):
    now = datetime(2026, 12, 17, 0, 0, tzinfo=UTC)
    db = FakeDB(now)
    original = db.fetch_one

    async def read(query, *args):
        if "duplicate_hours" in query:
            assert args[-2:] == (now - timedelta(days=1), now)
            return dict(duplicate_hours=total, recent_duplicates=recent)
        return await original(query, *args)

    db.fetch_one = read
    result = await XAUShadowPatrol(db, AsyncMock(), now=lambda: now).run_once()
    assert expected in result["message"]
    assert ("新增跨 run 重复事件" in result["message"]) == bool(recent)


@pytest.mark.asyncio
@pytest.mark.parametrize("post,recent", [(7,0),(7,1),(7,None)])
async def test_post_window_duplicate_is_separate(post,recent):
    now=datetime(2027,1,1,1,0,tzinfo=UTC)
    db=FakeDB(now)
    original=db.fetch_one
    async def read(query,*args):
        if 'AS last_event' in query:
            assert args[0]==datetime(2026,12,23,9,tzinfo=UTC)
            return dict(duplicate_hours=post,recent_duplicates=recent)
        if 'duplicate_hours' in query:
            return dict(duplicate_hours=11,recent_duplicates=0)
        return await original(query,*args)
    db.fetch_one=read
    report=await XAUShadowPatrol(db,AsyncMock(),now=lambda:now).run_once()
    assert '11（历史基线 6）' in report['message']
    assert ('观察期后重复事件未核验' if recent is None else f'观察期后重复 7 小时，近24小时新增 {recent}') in report['message']
