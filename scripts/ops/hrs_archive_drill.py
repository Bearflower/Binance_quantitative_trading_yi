"""Offline drill for frozen, LF-terminated UTF-8 JSONL exports in a local scratch directory.

    python scripts/ops/hrs_archive_drill.py pack decision_evidence rows.jsonl rows.gz
    python scripts/ops/hrs_archive_drill.py restore decision_evidence rows.gz copy.jsonl --receipt rows.json

Retain the JSON printed by pack separately as rows.json. Supply the trusted receipt
for the intended batch on restore. Family is declared by the exporter. This checks
byte identity, not schema, export completeness, provenance or permission to prune.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import BinaryIO
import zlib


FAMILIES = ("decision_evidence", "equity_evidence")
MAX_LINE_BYTES = 8 * 1024**2  # includes LF
MAX_BYTES = 256 * 1024**3
VERSION = "hrs-jsonl-gzip-v1"


@contextmanager
def _new_file(destination: Path):
    # Hard linking publishes a complete file atomically and never replaces an
    # existing entry (even a dangling symlink or a concurrently created file).
    with tempfile.NamedTemporaryFile(dir=destination.parent) as tmp:
        yield tmp
        tmp.flush()
        os.fsync(tmp.fileno())
        os.link(tmp.name, destination)


def _invalid_constant(value):
    raise ValueError("invalid JSON number")


def _copy_rows(source: BinaryIO, target: BinaryIO, budget: int) -> dict:
    digest = hashlib.sha256()
    rows = size = 0
    while line := source.readline(min(MAX_LINE_BYTES, budget - size) + 1):
        size += len(line)
        if size > budget or len(line) > MAX_LINE_BYTES:
            raise ValueError("byte limit exceeded")
        if not line.endswith(b"\n"):
            raise ValueError("unterminated JSONL record")
        if not isinstance(json.loads(line.decode("utf-8"), parse_constant=_invalid_constant), dict):
            raise ValueError("expected a JSON object per line")
        digest.update(line)
        target.write(line)
        rows += 1
    if not rows:
        raise ValueError("empty export")
    return {"rows": rows, "raw_bytes": size, "raw_sha256": digest.hexdigest()}


def _archive_digest(stream: BinaryIO) -> str:
    stream.seek(0)
    digest = hashlib.sha256()
    while chunk := stream.read(1024**2):
        digest.update(chunk)
    stream.seek(0)
    return digest.hexdigest()


def pack(source: Path, archive: Path, family: str) -> dict:
    if family not in FAMILIES:
        raise ValueError("unknown family")
    with source.open("rb") as raw, _new_file(archive) as tmp:
        with gzip.GzipFile(filename="", fileobj=tmp, mode="wb", mtime=0, compresslevel=6) as gz:
            stats = _copy_rows(raw, gz, MAX_BYTES)
        digest = _archive_digest(tmp)
    return {"version": VERSION, "family": family, "gzip_sha256": digest, **stats}


def restore(archive: Path, destination: Path, family: str, receipt: dict) -> dict:
    if (family not in FAMILIES or not isinstance(receipt, dict)
            or receipt.get("version") != VERSION or receipt.get("family") != family
            or type(receipt.get("rows")) is not int or receipt["rows"] <= 0
            or type(receipt.get("raw_bytes")) is not int or not 0 < receipt["raw_bytes"] <= MAX_BYTES):
        raise ValueError("invalid or mismatched receipt")
    with archive.open("rb") as compressed:
        digest = _archive_digest(compressed)
        if digest != receipt.get("gzip_sha256"):
            raise ValueError("archive digest mismatch")
        with _new_file(destination) as tmp:
            with gzip.GzipFile(fileobj=compressed, mode="rb") as gz:
                stats = _copy_rows(gz, tmp, receipt["raw_bytes"])
            actual = {"version": VERSION, "family": family, "gzip_sha256": digest, **stats}
            if actual != receipt:
                raise ValueError("restored export mismatch")
    return actual


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True, dest="command")
    for name in ("pack", "restore"):
        sub = commands.add_parser(name)
        sub.add_argument("family", choices=FAMILIES)
        sub.add_argument("source", type=Path)
        sub.add_argument("destination", type=Path)
        if name == "restore":
            sub.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "pack":
            result = pack(args.source, args.destination, args.family)
        else:
            with args.receipt.open("rb") as f:
                data = f.read(4097)
            if len(data) > 4096:
                raise ValueError("oversized receipt")
            result = restore(args.source, args.destination, args.family, json.loads(data))
    except (ValueError, OSError, EOFError, RecursionError, zlib.error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
