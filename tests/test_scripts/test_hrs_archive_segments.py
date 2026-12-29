import gzip
import json
import sys

import pytest

from scripts.ops import hrs_archive_segments as archive


DECISION, EQUITY = archive.KEYS


def row(key, payload="x"):
    return ('{"evidence_id":"%s","payload":"%s","p":1.200}\r\n' % (key, payload)).encode()


@pytest.fixture
def files(tmp_path):
    source, directory, copy = (tmp_path / x for x in ("source", "archive", "copy"))
    source.write_bytes(row("a") + row("b") + row("c"))
    return source, directory, copy


def test_advance_boundaries_and_restore_without_source(files):
    source, directory, copy = files
    original = source.read_bytes()
    first = archive.advance(source, directory, DECISION, budget=len(row("a")) * 2 - 1)
    assert first == {"head": first["head"], "rows": 1, "raw_bytes": len(row("a")), "done": False}
    assert gzip.decompress((directory / "1.gz").read_bytes()) == row("a")
    with pytest.raises(ValueError, match="完整"):
        archive.restore(directory, copy, DECISION, first["head"])
    assert not copy.exists()
    second = archive.advance(source, directory, DECISION, rows=1, after=first["head"])
    third = archive.advance(source, directory, DECISION, after=second["head"])
    assert third["done"] and third["rows"] == 3 and third["raw_bytes"] == len(original)
    with pytest.raises(ValueError, match="末尾"):
        archive.advance(source, directory, DECISION, after=third["head"])
    assert source.read_bytes() == original
    source.rename(source.with_suffix(".offline"))
    assert archive.restore(directory, copy, DECISION, third["head"])["rows"] == 3
    assert copy.read_bytes() == original


def test_equity_composite_key(files):
    source, directory, copy = files
    original = b'{"account_id":"a","evidence_sha256":"1"}\n{"account_id":"b","evidence_sha256":"1"}\n'
    source.write_bytes(original)
    first = archive.advance(source, directory, EQUITY, rows=1)
    with pytest.raises(ValueError, match="类型"):
        archive.advance(source, directory, DECISION, after=first["head"])
    final = archive.advance(source, directory, EQUITY, after=first["head"])
    archive.restore(directory, copy, EQUITY, final["head"])
    assert copy.read_bytes() == original


@pytest.mark.parametrize("bad", [
    row("b"), row("b", "不同内容"), row("a"), b'{"evidence_id":1}\n', b'{"payload":1}\n',
    b'{"evidence_id":"c","evidence_id":"d"}\n', b'{"evidence_id":""}\n',
    b'{"evidence_id":"c","value":Infinity}\n', row("c").rstrip(),
])
def test_reject_conflict_at_boundary(files, bad):
    source, directory, _ = files
    source.write_bytes(row("b") + bad)
    first = archive.advance(source, directory, DECISION, rows=1)
    with pytest.raises(ValueError):
        archive.advance(source, directory, DECISION, after=first["head"])
    assert sorted(p.name for p in directory.iterdir()) == ["1.gz", "1.json"]
    assert source.read_bytes() == row("b") + bad


@pytest.mark.parametrize("kwargs", [
    {"budget": len(row("a")) - 1}, {"budget": archive.MAX_RAW + 1},
    {"rows": 0}, {"rows": True}, {"rows": archive.MAX_ROWS + 1},
])
def test_limits(files, kwargs):
    source, directory, _ = files
    with pytest.raises(ValueError):
        archive.advance(source, directory, DECISION, **kwargs)
    assert not directory.exists() or not list(directory.iterdir())


def test_resume_binds_source_and_previous_segment(files):
    source, directory, copy = files
    first = archive.advance(source, directory, DECISION, rows=1)
    copy.write_bytes(source.read_bytes())
    with pytest.raises(ValueError, match="来源"):
        archive.advance(copy, directory, DECISION, after=first["head"])
    (directory / "1.gz").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="压缩段"):
        archive.advance(source, directory, DECISION, after=first["head"])
    source.write_bytes(row("A") + row("b") + row("c"))
    with pytest.raises(ValueError, match="来源"):
        archive.advance(source, directory, DECISION, after=first["head"])
    assert not (directory / "2.gz").exists()


def test_interruption_and_idempotent_retry(files, monkeypatch):
    source, directory, _ = files
    original = archive._publish

    def interrupt(tmp, target):
        if target.suffix == ".json":
            raise OSError("模拟中断")
        original(tmp, target)

    with monkeypatch.context() as context:
        context.setattr(archive, "_publish", interrupt)
        with pytest.raises(OSError, match="中断"):
            archive.advance(source, directory, DECISION, rows=1)
    assert list(directory.iterdir()) == [directory / "1.gz"]
    inode = (directory / "1.gz").stat().st_ino
    with pytest.raises(FileExistsError):
        archive.advance(source, directory, DECISION, rows=2)
    first = archive.advance(source, directory, DECISION, rows=1)
    assert archive.advance(source, directory, DECISION, rows=1) == first
    assert (directory / "1.gz").stat().st_ino == inode


def test_no_alias_overwrite(files):
    source, directory, copy = files
    original = source.read_bytes()
    directory.mkdir()
    (directory / "1.gz").symlink_to(source)
    with pytest.raises(FileExistsError):
        archive.advance(source, directory, DECISION)
    (directory / "1.gz").unlink()
    batch = archive.advance(source, directory, DECISION)
    copy.symlink_to(source)
    for destination in (source, copy, directory / "1.json"):
        with pytest.raises(FileExistsError):
            archive.restore(directory, destination, DECISION, batch["head"])
    assert source.read_bytes() == original


@pytest.mark.parametrize("damage", [
    "missing", "swap", "start", "first_key", "parent", "total_rows", "raw_sha256", "rows", "head",
])
def test_restore_rejects_gap_or_corruption(files, damage):
    source, directory, copy = files
    head = None
    for _ in range(3):
        head = archive.advance(source, directory, DECISION, rows=1, after=head)["head"]
    path = directory / "2.json"
    if damage == "missing":
        path.unlink()
    elif damage == "swap":
        (directory / "2.gz").write_bytes((directory / "3.gz").read_bytes())
    elif damage == "head":
        head = "3-" + "0" * 64
    else:
        record = json.loads(path.read_bytes())
        record[damage] = True if damage == "rows" else "冲突"
        path.write_bytes(archive._encode(record))
    with pytest.raises((OSError, ValueError)):
        archive.restore(directory, copy, DECISION, head)
    assert not copy.exists()


def test_cli(files, monkeypatch, capsys):
    source, directory, copy = files
    monkeypatch.setattr(sys, "argv", ["segments", "advance", DECISION, str(source), str(directory)])
    archive.main()
    head = json.loads(capsys.readouterr().out)["head"]
    monkeypatch.setattr(sys, "argv", ["segments", "restore", DECISION, str(directory), str(copy),
                                     "--head", head])
    archive.main()
    assert copy.read_bytes() == source.read_bytes()


def test_retry_conflict_does_not_fill_damaged_slot(files):
    source, directory, _ = files
    first = archive.advance(source, directory, DECISION, rows=1)
    (directory / "1.gz").unlink()
    with pytest.raises(FileExistsError):
        archive.advance(source, directory, DECISION, rows=2)
    assert not (directory / "1.gz").exists()
    assert archive.advance(source, directory, DECISION, rows=1) == first


def test_mid_segment_mutation(files, monkeypatch):
    source, directory, _ = files
    original = archive._segment

    def overwrite(*args, **kwargs):
        result = original(*args, **kwargs)
        source.write_bytes(row("other"))
        return result

    monkeypatch.setattr(archive, "_segment", overwrite)
    with pytest.raises(ValueError, match="变化"):
        archive.advance(source, directory, DECISION)
    assert not list(directory.iterdir())


def test_restore_enforces_uncompressed_limit(files, monkeypatch):
    source, directory, copy = files
    batch = archive.advance(source, directory, DECISION)
    monkeypatch.setattr(archive, "MAX_RAW", source.stat().st_size - 1)
    with pytest.raises(ValueError, match="预算"):
        archive.restore(directory, copy, DECISION, batch["head"])
    assert not copy.exists()
