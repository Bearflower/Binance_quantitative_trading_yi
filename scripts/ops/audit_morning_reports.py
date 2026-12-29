"""离线核对脱敏巡检与已发归档，仅读取文件和重排正文，不调用发送器。

输入一为 server_check 连续日志，以最后一个完整区块对应 --end。
输入二为 JSONL。archive 行依次为标记、日期、键、状态、正文、摘要、生成时间、原文件 SHA256。
journal 行依次为单元、北京时间、保留字段、来源、正文。输出不含消息正文和账户标识。
"""
import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import re

from ai_tuner.ops import daily_digest as digest, digest_outbox as outbox

# 这批历史报告来自宿主预计算任务。仓内单独运行时仍跟随各自 timer。
HOST_SLOTS = dict(hrs="07:05", grid="07:12", btc_xau="07:18", logs="07:22",
                  hrs_observation="07:26", mtpcs="07:28", xau="07:33", profit="07:34")


def metric(body, pattern):
    match = re.search(pattern, body)
    if not match:
        raise ValueError(f"缺少可识别的指标 {pattern}")
    return float(match[1])


def audit_day(day, block, rows):
    body, marker, _ = block.partition("巡检完成！")
    if not marker:
        raise ValueError("巡检区块不完整")
    response = json.loads(next(line.split("飞书消息响应：", 1)[1]
                               for line in body.splitlines() if "飞书消息响应：" in line))
    sent = ("✅ 飞书消息发送成功" in body
            and all(type(response.get(k)) is int and response[k] == 0 for k in ("code", "StatusCode")))
    journal = [r for r in rows if r[0] == "trading-daily-digest"]
    log = "\n".join(r[4] for r in journal)
    sections = {}
    sources = {}
    for row in rows:
        if row[0] != "archive":
            continue
        _, _, key, status, text, summary, stamp, sha = row
        generated = dt.datetime.fromisoformat(stamp)
        if (key not in HOST_SLOTS or key in sources or not re.fullmatch(r"[0-9a-f]{64}", sha)
                or generated.tzinfo is None or generated.astimezone(outbox.TZ).date() != day
                or status not in outbox.STATUSES or not text.strip()):
            raise ValueError(f"{day} 归档异常 {key}")
        if journal and any(line.strip() not in log for line in text.splitlines() if line.strip()):
            raise ValueError(f"{day} 日志缺少归档正文 {key}")
        sections[key] = dict(text=text, status=status, summary=summary)
        sources[key] = dict(status=status, generated_at=stamp, original_sha256=sha)
    if "logs" not in sections:
        raise ValueError(f"{day} 缺少日志巡检段落")
    now = dt.datetime.combine(day, dt.time(7, 35), tzinfo=outbox.TZ)
    parts = digest.build_messages(sections, now)
    sizes = [digest.payload_bytes(part) for part in parts]
    reconstructed = parts[0] + "".join(part.split("\n", 1)[1] for part in parts[1:])
    if max(sizes) > digest.MAX_PAYLOAD_BYTES or reconstructed != digest.render(sections, now):
        raise ValueError("重新分段丢失正文或超过上限")
    logs = sections["logs"]
    return dict(day=day.isoformat(), inspection_block_sha256=hashlib.sha256(body.encode()).hexdigest(),
                inspection_systemd_rows=sum(r[0] == "trading-server-inspection" for r in rows),
                webhook_ok=sent, red_lines=body.count("❌"), warnings=body.count("⚠"),
                cpu_pct=metric(body, r"CPU 使用率[^：\n]*：([\d.]+)%"),
                memory_pct=metric(body, r"内存使用率[^：\n]*：([\d.]+)%"),
                disk_pct=metric(body, r"磁盘使用率[^：\n]*：([\d.]+)%"),
                free_gb=metric(logs["text"], r"根分区剩余: ([\d.]+) GB"),
                log_flags=logs["summary"], digest_journal_lines=len(journal),
                digest_journal_end=journal[-1][1] if journal else None,
                matched_sections=len(sources) if journal else None,
                missing=sorted(HOST_SLOTS.keys()-sections.keys()), archive=sources,
                simulated_payload_bytes=sizes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inspection", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--end", type=dt.date.fromisoformat, required=True)
    args = parser.parse_args()
    blocks = args.inspection.read_text().split("开始服务器巡检...")[1:][-7:]
    if len(blocks) != 7:
        parser.error("需要连续七个巡检区块")
    rows = [json.loads(line) for line in args.archive.read_text().splitlines()]
    outbox.SECTIONS = [(k, label, HOST_SLOTS[k], short) for k, label, _, short in outbox.SECTIONS]
    result = []
    for i, block in enumerate(blocks):
        day = args.end - dt.timedelta(days=6-i)
        result.append(audit_day(day, block, [r for r in rows if r[1][:10] == day.isoformat()]))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
