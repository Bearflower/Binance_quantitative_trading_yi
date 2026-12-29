import datetime as dt
import json
import sqlite3

from ai_tuner.ops import daily_digest, digest_outbox, hrs_observation as hrs


def test_quote_pair_requires_same_signal_and_both_successful(tmp_path):
    now = dt.datetime.now(digest_outbox.TZ)
    path = tmp_path / "receipts.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE scan_state(key,value);
            CREATE TABLE receipts(evidence_id,phase,status);
            CREATE TABLE tasks(due_at);
            INSERT INTO receipts VALUES ('a','entry','ok'),('b','exit_6h','ok'),
                ('c','entry','ok'),('c','exit_6h','ok'),('d','entry','missing');
        """)
        db.execute("INSERT INTO scan_state VALUES ('scanned_at',?)", (now.isoformat(),))
        db.execute("INSERT INTO tasks VALUES (?)", ((now-dt.timedelta(minutes=2)).isoformat(),))
    text, warnings = hrs.quotes(now, path)
    assert "同信号双侧齐全 1，缺失 1，待采 1" in text
    assert warnings == ["盘口待采逾期 1"]


def test_unavailable_sources_visible_in_archive_without_blocking_digest(monkeypatch, tmp_path):
    monkeypatch.setenv("DIGEST_OUTBOX_DIR", str(tmp_path))
    def unavailable(_now):
        raise FileNotFoundError
    for name in ("acceptance", "modes", "quotes", "boundary_scans"):
        monkeypatch.setattr(hrs, name, unavailable)
    preview = hrs.prepare_digest(dry_run=True)
    assert not list(tmp_path.iterdir())
    assert preview["status"] == "warn" and "盘口读取失败" in preview["text"]
    assert "同信号双侧齐全 0" not in preview["text"]
    hrs.prepare_digest(dry_run=False)
    now = dt.datetime.now(digest_outbox.TZ)
    entries, errors = daily_digest.collect([tmp_path], now.date())
    assert not errors and entries["hrs_observation"]["text"] == preview["text"]
    daily_digest.archive(entries, now)
    assert (tmp_path / "archive" / str(now.date()) / "hrs_observation.json").is_file()

def test_acceptance_reports_only_the_five_selected_lifecycles(monkeypatch):
    now = dt.datetime.now(digest_outbox.TZ)
    report = {"generated_at": now.isoformat(), "database_snapshot_coherent": True,
              "technical": {"consecutive_complete_hours": 24, "required_complete_hours": 24},
              "financial": {"required_lifecycles": 5, "observed_closed_lifecycles": 9,
                            "samples": [{"status": "RECONCILED", "engineering_status": "READY"}] * 5}}
    monkeypatch.setattr(hrs, "output", lambda args: json.dumps(report))
    text, warnings = hrs.acceptance(now)
    assert "财务对账闭仓 5/5，工程证据 5/5，实际观察闭仓 9" in text and not warnings


def test_scan_boundary_displays_only_due_windows(monkeypatch):
    now = dt.datetime(2026, 12, 1, 7, 35, tzinfo=digest_outbox.TZ)
    monkeypatch.setattr(hrs, "_scan_runtime", lambda: ("reader","start","image","live","time"))
    def read(args, timeout=None):
        if "/usr/bin/sha256sum" in args:
            return hrs.REPORT_PYTHON_SHA256 + " " + hrs.REPORT_PYTHON
        assert args[2:5] == ["--user","65532:65532","reader"]
        assert "hrs_acceptance_reader" in args[-3] and "readonly=True" in args[-3]
        assert args[-2:] == ["2026-11-24", "2026-12-01"]
        return json.dumps({"2026-11-24": ["2026-11-23T16:01:04+00:00", "scan-a"], "2026-12-01": None})
    monkeypatch.setattr(hrs, "output", read)
    text, warnings = hrs.boundary_scans(now)
    assert "00:01:04（scan-a）" in text
    assert warnings == ["2026-12-01 容差内缺首扫描"]


def test_mode_report_joins_separately_released_reader_with_canonical_cash(monkeypatch):
    now = dt.datetime.now(hrs.digest_outbox.TZ)
    live = {"verified_net_count": 0, "observed_closed": 0, "lifecycles": []}
    report = {"full_window_financial_coverage": False,
              "modes": {key: {"live": live} for key in
                        ("standard", "emm", "semi_emm", "lv_rm", "unknown")}}
    monkeypatch.setattr(hrs, 'read_mode_report', lambda when: report)
    def output(args, timeout=20):
        assert args == ['docker', 'exec', 'trading_system-hrs-acceptance',
                        'cat', '/app/logs/hrs-acceptance.json']
        return json.dumps(dict(account_id='default', generated_at=now.isoformat(),
            database_snapshot_coherent=True, financial=dict(status='READY', reasons=[], research_lifecycles=[])))
    monkeypatch.setattr(hrs, "output", output)
    assert "近七日实盘" in hrs.modes(now)[0]


def test_incoherent_snapshot_has_unknown_progress_and_source_error(monkeypatch):
    now = dt.datetime.now(digest_outbox.TZ)
    report = {"generated_at": now.isoformat(), "database_snapshot_coherent": False,
              "source_error_type": "ReportEvidenceLimitExceeded",
              "technical": {"consecutive_complete_hours": 0, "required_complete_hours": 24},
              "financial": {"samples": [], "required_lifecycles": 5, "observed_closed_lifecycles": 0}}
    monkeypatch.setattr(hrs, "output", lambda args: json.dumps(report))
    text, warnings = hrs.acceptance(now)
    assert "进度未知" in text and "ReportEvidenceLimitExceeded" in text
    assert "0/5" not in text and "0/24" not in text and warnings


def test_source_failure_shows_safe_phase_and_stale_code(monkeypatch):
    now=dt.datetime.now(digest_outbox.TZ)
    report=dict(generated_at=now.isoformat(),database_snapshot_coherent=False,source_error_type='ValueError',
                source_error_code='reconciled_source_stale',source_error_phase='financial_source')
    monkeypatch.setattr(hrs,'output',lambda args:json.dumps(report))
    text,_=hrs.acceptance(now)
    assert 'reconciled_source_stale' in text and 'financial_source' in text
    report.update(source_error_code='private_api_key',source_error_phase='postgresql://private')
    assert 'private'not in hrs.acceptance(now)[0]
