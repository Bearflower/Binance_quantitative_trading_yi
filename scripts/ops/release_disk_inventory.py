"""离线盘点已有容器对镜像的引用。仅接收同一 Docker 实例、发布暂停期间的三个 JSONL 文件。

采集格式（由采集方保存，本程序不执行）：
  docker image ls -a --no-trunc --digests --format '{{json .}}' > images.jsonl
  docker ps -a --no-trunc --format '{"ID":{{json .ID}}}' > containers.jsonl
  对清单中的每个完整容器 ID 各追加一行到初始为空的 inspect.jsonl：
  docker container inspect --format '{"Id":{{json .Id}},"Image":{{json .Image}}}' "$id" >> inspect.jsonl

所有命令成功且清单稳定时，在采集端记录三个文件的行数 I C P（含重复标签行）。
  python3 scripts/ops/release_disk_inventory.py images.jsonl containers.jsonl inspect.jsonl --expected-rows I C P
采集失败或无法确认完整时省略 --expected-rows。缺失或不一致时退出码 1，保留已知引用并隐藏候选。
行数不能验证来源、时效或采集期间的并发变化。候选仍须核对发布、回滚、归档和其他用途。
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re


IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
CONTAINER = re.compile(r"[0-9a-f]{64}")


def unique_keys(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError
    return row


def rows(path, source, expected, blockers):
    count = 0
    try:
        with path.open("rb") as stream:
            while line := stream.readline(65537):
                count += 1
                if len(line) > 65536:
                    blockers.add(source + "_invalid")
                    break
                try:
                    row = json.loads(line.decode("utf-8"), object_pairs_hook=unique_keys)
                    if not isinstance(row, dict):
                        raise ValueError
                except (ValueError, RecursionError):
                    blockers.add(source + "_invalid")
                    continue
                yield row
    except OSError:
        blockers.add(source + "_unreadable")
    if expected is not None and count != expected:
        blockers.add(source + "_count_mismatch")


def valid(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value)


def inventory(images, containers, inspections, expected_rows=None):
    blockers = set()
    if expected_rows is None:
        blockers.add("collection_unconfirmed")
        expected_rows = (None, None, None)
    image_count, container_count, inspect_count = expected_rows
    tags = {}
    owners = {}
    for row in rows(images, "images", image_count, blockers):
        image = row.get("ID")
        repo, tag, digest = row.get("Repository"), row.get("Tag"), row.get("Digest")
        if (not valid(IMAGE, image) or not isinstance(repo, str) or not repo.strip()
                or not isinstance(tag, str) or not tag.strip()
                or (digest != "<none>" and not valid(IMAGE, digest))):
            blockers.add("images_invalid")
            continue
        tags.setdefault(image, set())
        if tag != "<none>":
            key = (repo, tag)
            if repo == "<none>" or owners.setdefault(key, image) != image:
                blockers.add("tag_conflict")
            tags[image].add(key)

    listed = set()
    for row in rows(containers, "containers", container_count, blockers):
        cid = row.get("ID")
        if not valid(CONTAINER, cid):
            blockers.add("containers_invalid")
            continue
        if cid in listed:
            blockers.add("containers_duplicate")
        listed.add(cid)

    inspected = set()
    refs = defaultdict(set)
    for row in rows(inspections, "inspect", inspect_count, blockers):
        cid, image = row.get("Id"), row.get("Image")
        if set(row) != {"Id", "Image"} or not valid(CONTAINER, cid) or not valid(IMAGE, image):
            blockers.add("inspect_invalid")
            continue
        if cid in inspected:
            blockers.add("inspect_duplicate")
        inspected.add(cid)
        refs[image].add(cid)

    if inspected != listed:
        blockers.add("container_set_mismatch")
    if refs.keys() - tags.keys():
        blockers.add("referenced_image_missing")

    return {
        "blockers": sorted(blockers),
        "retain": [{"image_id": image, "container_ids": sorted(refs[image])}
                   for image in sorted(refs)],
        "no_container_reference_candidates": [] if blockers else [
            {"image_id": image, "tag_count": len(tags[image])}
            for image in sorted(tags.keys() - refs.keys())
        ],
        "notice": "仅反映所供快照的容器引用。未判定删除许可或可回收空间。",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("images", type=Path)
    parser.add_argument("containers", type=Path)
    parser.add_argument("inspections", type=Path)
    parser.add_argument("--expected-rows", nargs=3, type=int, metavar=("I", "C", "P"))
    report = inventory(**vars(parser.parse_args()))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(bool(report["blockers"]))


if __name__ == "__main__":
    raise SystemExit(main())
