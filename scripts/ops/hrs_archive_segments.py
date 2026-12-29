"""按主键升序对冻结的 HRS JSONL 做离线分段演练，每次只推进一段。

advance 输出的 head 是下一次的 --after。把最终 head 单独保存，供 restore 校验。
仅证明同一份导出的字节与主键顺序，不证明上游完整性或允许删除来源。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import BinaryIO
import zlib

if __package__:
    from . import hrs_archive_drill as drill
else:
    import hrs_archive_drill as drill


VERSION = "hrs-jsonl-segments-v1"
KEYS = {
    "decision_evidence": ("evidence_id",),
    "equity_evidence": ("account_id", "evidence_sha256"),
}
MAX_ROWS = 100_000
MAX_RAW = 64 * 1024**2
MAX_COMPRESSED = MAX_RAW + 1024**2
MAX_RECEIPT = 64 * 1024
MAX_KEY = 1024


def _object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("JSON 字段重复")
        result[name] = value
    return result


def _key(line: bytes, family: str) -> list[str]:
    if not line.endswith(b"\n"):
        raise ValueError("记录缺少换行符")
    row = json.loads(line.decode(), object_pairs_hook=_object, parse_constant=drill._invalid_constant)
    if not isinstance(row, dict):
        raise ValueError("每行须为 JSON 对象")
    key = [row.get(field) for field in KEYS[family]]
    if any(not isinstance(v, str) or not v or "\0" in v or len(v.encode()) > MAX_KEY for v in key):
        raise ValueError("缺失或无效的证据主键")
    return key


def _segment(reader: BinaryIO, writer: BinaryIO, family: str, previous: dict,
             rows: int, budget: int, *, restoring=False) -> dict:
    """只读一段，最多多看一个字节判定边界。下一段从已提交的偏移重新开始。"""
    digest = hashlib.sha256()
    last = previous.get("last_key")
    count = size = 0
    while count < rows and size < budget:
        line = reader.readline(min(drill.MAX_LINE_BYTES, budget - size) + 1)
        if not line:
            break
        if len(line) > drill.MAX_LINE_BYTES:
            raise ValueError("单行超过上限")
        if len(line) > budget - size:
            if restoring or not count:
                raise ValueError("单行超过分段预算")
            break
        key = _key(line, family)
        if last is not None and key <= last:
            raise ValueError("证据主键重复、冲突或未按升序导出")
        if not count:
            first = key
        last = key
        digest.update(line)
        writer.write(line)
        size += len(line)
        count += 1
    if not count:
        raise ValueError("空归档段")
    start = previous.get("end", 0)
    return {
        "start": start, "end": start + size, "rows": count,
        "total_rows": previous.get("total_rows", 0) + count,
        "first_key": first, "last_key": last, "raw_sha256": digest.hexdigest(),
    }


def _identity(raw: BinaryIO) -> dict:
    info = os.fstat(raw.fileno())
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= drill.MAX_BYTES:
        raise ValueError("需要非空且大小合规的冻结普通文件")
    return dict(device=info.st_dev, inode=info.st_ino, size=info.st_size,
                mtime_ns=info.st_mtime_ns, ctime_ns=info.st_ctime_ns)


def _encode(record: dict) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _head(record: dict) -> str:
    return f"{record['number']}-{hashlib.sha256(_encode(record)).hexdigest()}"


def _read(directory: Path, number: int) -> dict:
    path = directory / f"{number}.json"
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("回执不是普通文件")
    with path.open("rb") as stream:
        data = stream.read(MAX_RECEIPT + 1)
    if len(data) > MAX_RECEIPT:
        raise ValueError("回执超限")
    record = json.loads(data)
    if not isinstance(record, dict) or _encode(record) != data:
        raise ValueError("回执格式错误")
    return record


def _pinned(directory: Path, family: str, head: str) -> dict:
    if not re.fullmatch(r"[1-9][0-9]{0,11}-[a-f0-9]{64}", head):
        raise ValueError("检查点格式错误")
    number = int(head.split("-")[0])
    record = _read(directory, number)
    if (record.get("number") != number or record.get("version") != VERSION
            or record.get("family") != family or _head(record) != head):
        raise ValueError("检查点摘要、版本或证据类型不匹配")
    return record


def _gzip_stats(stream: BinaryIO) -> dict:
    size = os.fstat(stream.fileno()).st_size
    if not 0 < size <= MAX_COMPRESSED:
        raise ValueError("压缩段大小不合规")
    return {"gzip_bytes": size, "gzip_sha256": drill._archive_digest(stream)}


def _check_gzip(stream: BinaryIO, record: dict) -> dict:
    stats = _gzip_stats(stream)
    if any(record[key] != value for key, value in stats.items()):
        raise ValueError("压缩段损坏或不匹配")
    return stats


def _open_segment(directory: Path, number: int):
    path = directory / f"{number}.gz"
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("压缩段不是普通文件")
    return path.open("rb")


def _publish(tmp, target: Path) -> None:
    """先同步再无覆盖发布。崩溃重试只接受逐字节相同的既有文件。"""
    tmp.flush()
    os.fsync(tmp.fileno())
    try:
        os.link(tmp.name, target)
    except FileExistsError:
        if not stat.S_ISREG(target.lstat().st_mode):
            raise
        with target.open("rb") as prior:
            if (os.fstat(prior.fileno()).st_size != os.fstat(tmp.fileno()).st_size
                    or drill._archive_digest(prior) != drill._archive_digest(tmp)):
                raise FileExistsError("归档文件已存在且内容冲突") from None
    fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _record(family, source, previous, stats, compressed):
    return {
        "version": VERSION, "family": family, "source": source,
        "number": previous.get("number", 0) + 1,
        "parent": _head(previous) if previous else None,
        **compressed, **stats,
    }


def advance(source: Path, directory: Path, family: str, *, after: str | None = None,
            rows: int = 10_000, budget: int = MAX_RAW) -> dict:
    if (family not in KEYS or type(rows) is not int or not 0 < rows <= MAX_ROWS
            or type(budget) is not int or not 0 < budget <= MAX_RAW):
        raise ValueError("证据类型或段预算无效")
    previous = _pinned(directory, family, after) if after is not None else {}
    with source.open("rb") as raw:
        identity = _identity(raw)
        if previous:
            if previous["source"] != identity:
                raise ValueError("冻结来源已变化")
            if previous["end"] >= identity["size"]:
                raise ValueError("检查点已到文件末尾")
            with _open_segment(directory, previous["number"]) as prior:
                _check_gzip(prior, previous)
            raw.seek(previous["end"])
        directory.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory) as tmp:
            with gzip.GzipFile(filename="", fileobj=tmp, mode="wb", mtime=0, compresslevel=6) as gz:
                stats = _segment(raw, gz, family, previous, rows, budget)
            tmp.flush()
            record = _record(family, identity, previous, stats, _gzip_stats(tmp))
            if _identity(raw) != identity or not os.path.samestat(source.stat(), os.fstat(raw.fileno())):
                raise ValueError("冻结来源已变化")
            number = record["number"]
            try:
                committed = _read(directory, number)
            except FileNotFoundError:
                pass
            else:
                if _encode(committed) != _encode(record):
                    raise FileExistsError("已有分段回执冲突")
            _publish(tmp, directory / f"{number}.gz")
        # 回执是提交点。中断产生的孤立压缩段不能单独推进进度。
        with tempfile.NamedTemporaryFile(dir=directory) as tmp:
            tmp.write(_encode(record))
            _publish(tmp, directory / f"{number}.json")
    return {"head": _head(record), "done": record["end"] == identity["size"],
            "rows": record["total_rows"], "raw_bytes": record["end"]}


def restore(directory: Path, destination: Path, family: str, head: str) -> dict:
    if family not in KEYS:
        raise ValueError("未知证据类型")
    terminal = _pinned(directory, family, head)
    source = terminal["source"]
    if (type(source["size"]) is not int or not 0 < source["size"] <= drill.MAX_BYTES
            or terminal["end"] != source["size"]):
        raise ValueError("检查点尚未覆盖完整来源")
    previous = {}
    with drill._new_file(destination) as tmp:
        for number in range(1, terminal["number"] + 1):
            record = _read(directory, number)
            with _open_segment(directory, number) as compressed:
                compressed_stats = _check_gzip(compressed, record)
                remaining = source["size"] - previous.get("end", 0)
                with gzip.GzipFile(fileobj=compressed, mode="rb") as gz:
                    stats = _segment(gz, tmp, family, previous, MAX_ROWS, min(remaining, MAX_RAW),
                                     restoring=True)
                    if gz.read(1):
                        raise ValueError("解压记录超限")
                actual = _record(family, source, previous, stats, compressed_stats)
                if _encode(actual) != _encode(record):
                    raise ValueError("段内容、连续范围或父摘要不匹配")
                previous = actual
        if _head(previous) != head:
            raise ValueError("最终检查点不匹配")
    return {"head": head, "rows": previous["total_rows"], "raw_bytes": previous["end"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True, dest="command")
    for name in ("advance", "restore"):
        sub = commands.add_parser(name)
        sub.add_argument("family", choices=KEYS)
        if name == "advance":
            sub.add_argument("source", type=Path)
            sub.add_argument("directory", type=Path)
            sub.add_argument("--after")
            sub.add_argument("--rows", type=int, default=10_000)
            sub.add_argument("--bytes", type=int, dest="budget", default=MAX_RAW)
        else:
            sub.add_argument("directory", type=Path)
            sub.add_argument("destination", type=Path)
            sub.add_argument("--head", required=True)
    args = vars(parser.parse_args())
    command = args.pop("command")
    try:
        result = (advance if command == "advance" else restore)(**args)
    except (ValueError, OSError, EOFError, RecursionError, zlib.error, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
