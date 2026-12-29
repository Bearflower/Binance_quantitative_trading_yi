"""仅使用合成快照。"""
import json
import subprocess
import sys

import pytest

from scripts.ops import release_disk_inventory as audit


OLD, LIVE, OTHER = ("sha256:" + c * 64 for c in "abc")
FIRST, SECOND = "1" * 64, "2" * 64
CANDIDATES = "no_container_reference_candidates"


@pytest.fixture
def snapshot(tmp_path):
    images = [
        dict(ID=i, Repository="private", Tag=t, Digest="<none>", Size="42GB")
        for i, t in [(OLD, "rollback"), (LIVE, "latest"), (OTHER, "x"), (OTHER, "y")]
    ]
    images.append(dict(images[-1], Digest=OLD))
    containers = [dict(ID=FIRST, State="exited", Image="private:latest", Command="secret"),
                  dict(ID=SECOND, State="running")]
    inspections = [dict(Id=SECOND, Image=LIVE), dict(Id=FIRST, Image=OLD)]
    files = [tmp_path / name for name in ("images", "containers", "inspect")]
    for path, rows in zip(files, (images, containers, inspections)):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return files


def run(files, *args):
    result = subprocess.run([sys.executable, audit.__file__, *files, *args],
                            text=True, capture_output=True)
    assert not result.stderr
    for value in ("private", "secret", "42GB"):
        assert value not in result.stdout
    report = json.loads(result.stdout)
    assert result.returncode == int(bool(report["blockers"]))
    return report


def test_stopped_rollback_and_tag_aliases(snapshot):
    report = run(snapshot, "--expected-rows", "5", "2", "2")
    assert report["blockers"] == []
    assert report["retain"] == [{"image_id": OLD, "container_ids": [FIRST]},
                                {"image_id": LIVE, "container_ids": [SECOND]}]
    assert report[CANDIDATES] == [{"image_id": OTHER, "tag_count": 2}]


@pytest.mark.parametrize("index", range(3))
def test_truncated_or_missing(snapshot, index):
    path = snapshot[index]
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
    for _ in range(2):
        report = audit.inventory(*snapshot, (5, 2, 2))
        assert report["blockers"] and not report[CANDIDATES]
        if snapshot[2].exists():
            assert LIVE in str(report["retain"])
        else:
            assert report["retain"] == []
        path.unlink(missing_ok=True)


@pytest.mark.parametrize("index,extra,reason", [
    (1, dict(ID=FIRST), "containers_duplicate"),
    (1, dict(ID="3" * 64), "container_set_mismatch"),
    (2, dict(Id=FIRST, Image=OTHER), "inspect_duplicate"),
    (2, dict(Id=FIRST, Image=LIVE[:18]), "inspect_invalid"),
    (2, dict(Id=FIRST, Image=LIVE, Env=["secret"]), "inspect_invalid"),
    (2, dict(Id="4" * 64, Image="sha256:" + "d" * 64), "referenced_image_missing"),
    (0, dict(ID=OLD, Repository="private", Tag="x", Digest="<none>"), "tag_conflict"),
    (0, dict(ID=123, Repository="private", Tag="x", Digest="<none>"), "images_invalid"),
])
def test_inconsistent_identity(snapshot, index, extra, reason):
    counts = [5, 2, 2]
    counts[index] += 1
    with snapshot[index].open("a") as stream:
        print(json.dumps(extra), file=stream)
    report = audit.inventory(*snapshot, counts)
    assert reason in report["blockers"]
    assert report[CANDIDATES] == []
    assert "secret" not in str(report)


def test_empty_requires_confirmation(snapshot):
    for path in snapshot[1:]:
        path.write_bytes(b"")
    assert not run(snapshot)[CANDIDATES]
    assert len(audit.inventory(*snapshot, (5, 0, 0))[CANDIDATES]) == 3


def test_malformed_input_is_redacted(snapshot):
    snapshot[2].write_bytes(b'secret\xff\n{"Id":"secret","Id":"secret"}\n')
    report = run(snapshot, "--expected-rows", "5", "2", "2")
    assert "inspect_invalid" in report["blockers"]
    assert not report[CANDIDATES]


def test_oversize_line_hides_candidates(snapshot):
    with snapshot[0].open('ab') as handle:
        handle.write(json.dumps(dict(ID=LIVE, Repository='private', Tag='x'*100000,
                                     Digest='<none>')).encode()+b'\n')
    report = audit.inventory(*snapshot, (6, 2, 2))
    assert 'images_invalid' in report['blockers'] and not report[CANDIDATES]
