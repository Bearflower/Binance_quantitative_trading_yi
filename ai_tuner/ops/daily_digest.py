"""每日巡检汇总器：07:35 读取各段 outbox，合并为一条飞书消息发送。"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sys
import time
import urllib.request
from pathlib import Path

try:
    from ai_tuner.ops import digest_outbox, hrs_observation, mtpcs_observation
except ImportError:  # 以脚本方式直接运行时，当前目录即 ai_tuner/ops
    import digest_outbox
    import hrs_observation
    import mtpcs_observation

TZ = digest_outbox.TZ
MAX_PAYLOAD_BYTES = 24000
DEFAULT_DIRS = (
    "/var/lib/trading-digest/outbox",
    "/root/trading_system/logs/ai_tuner/digest/outbox",
)


def missing_text(label: str, slot: str) -> str:
    """生成缺失段落正文。"""
    return f"【{label}】本次未生成（{slot} 任务未产出），请检查对应服务。"


def overview(entries: dict) -> str:
    """按段落状态生成首部「异常概览」。"""
    parts = []
    healthy = 0
    for key, label, slot, short in digest_outbox.active_sections():
        entry = entries.get(key)
        if entry is None:
            parts.append(f"{short} 未生成")
            continue
        if entry["status"] == "skip":
            parts.append(f"{short} 跳过")
        elif entry["status"] in ("warn", "error"):
            parts.append(f"{short} {(entry['summary'] or '异常')[:180]}")
        else:
            healthy += 1
    if not parts:
        return "全部正常"
    if healthy:
        parts.append("其余正常")
    if not entries.get("xau") and not entries.get("profit"):
        parts.append("两段均依赖 AI Tuner，请核查重启及任务执行记录")
    return "｜".join(parts)


def render(entries: dict, now: dt.datetime, *, evidence=None) -> str:
    """把各段合并成完整消息。"""
    if digest_outbox.four_profile():
        try:
            from ai_tuner.ops import morning_split
        except ImportError:
            import morning_split
        return morning_split.trading(entries, now, evidence or {})
    head = [
        f"【交易系统每日巡检汇总】{now:%Y-%m-%d %H:%M}（北京时间）",
        "本次共 {} 项：{}".format(
            len(digest_outbox.active_sections()),
            "｜".join(short for _, _, _, short in digest_outbox.active_sections()),
        ),
        f"异常概览：{overview(entries)}",
    ]
    blocks = []
    total = len(digest_outbox.active_sections())
    for index, (key, label, slot, _) in enumerate(digest_outbox.active_sections(), start=1):
        entry = entries.get(key)
        body = entry["text"] if entry else missing_text(label, slot)
        blocks.append(f"━━━━━━━━━━ {index}/{total} {label}（{slot}）━━━━━━━━━━\n{body}")
    return "\n".join(head) + "\n\n" + "\n\n".join(blocks)


def payload_bytes(message: str) -> int:
    """计算飞书文本消息 JSON 的字节数。"""
    payload = json.dumps({"msg_type": "text", "content": {"text": message}}, ensure_ascii=False)
    return len(payload.encode("utf-8"))


def build_messages(entries: dict, now: dt.datetime, *, evidence=None) -> list[str]:
    """按实际 JSON 字节数分段，过长的单段也必须可以完整发送。"""
    message = render(entries, now, evidence=evidence)
    if payload_bytes(message) <= MAX_PAYLOAD_BYTES:
        return [message]

    # 先按整段分配，遇到放不进单条消息的段落才按字符拆分。
    continuation = f"【交易系统每日巡检汇总】{now:%Y-%m-%d}（续 {{}}/{{}}）\n"
    room = MAX_PAYLOAD_BYTES - payload_bytes(continuation.format(999999, 999999))
    if room < 6:
        raise ValueError("单条消息容量不足")
    parts = []
    current = ""
    for i, block in enumerate(message.split("\n\n━━━━━━━━━━ ")):
        block = ("\n\n━━━━━━━━━━ " if i else "") + block
        if current and payload_bytes(current + block) - payload_bytes("") > room:
            parts.append(current)
            current = ""
        while len(block) > room or payload_bytes(block) - payload_bytes("") > room:
            low, high = 1, min(len(block), room)
            while low < high:
                mid = (low + high + 1)//2
                if payload_bytes(block[:mid]) - payload_bytes("") <= room:
                    low = mid
                else:
                    high = mid - 1
            parts.append(block[:low])
            block = block[low:]
        current += block
    if current:
        parts.append(current)
    messages = [part if i == 1 else continuation.format(i,len(parts)) + part
                for i,part in enumerate(parts,1)]
    if any(payload_bytes(m)>MAX_PAYLOAD_BYTES for m in messages):
        raise ValueError("分段后的消息仍然超限")
    return messages


def prepare_missing(dirs, now, *, dry_run):
    """有独立定时器的段落优先使用当日结果，避免重跑归档和大查询。"""
    existing, _ = collect(dirs, now.date())
    previews = {}
    for key, module in (("hrs_observation", hrs_observation), ("mtpcs", mtpcs_observation)):
        if key in existing or key not in {row[0] for row in digest_outbox.active_sections()}:
            continue
        try:
            entry = module.prepare_digest(dry_run=dry_run)
        except Exception as exc:
            # The missing section remains visible in the final report.
            print(f"日报段落生成失败 {key} {type(exc).__name__}", file=sys.stderr)
            continue
        if dry_run and entry is not None:
            previews[key] = entry
    return previews


def collect(dirs, day: dt.date) -> tuple[dict, list[str]]:
    """读取 outbox；返回段落与告警。"""
    entries, warnings = digest_outbox.read_all(dirs, day)
    for key in entries.keys() - {row[0] for row in digest_outbox.active_sections()}:
        warnings.append(f"退役任务仍有当日输出，保留原文件并核查调度 {key}")
        del entries[key]
    return entries, warnings


def wait_for_sections(dirs, day: dt.date, deadline_seconds: int, poll_seconds: int = 5) -> tuple[dict, list[str]]:
    """在截止时间内轮询，等待全部段落就位。"""
    deadline = time.monotonic() + max(0, deadline_seconds)
    while True:
        entries, warnings = collect(dirs, day)
        # 四策略模式下网格实盘报告已停用，改由 morning_split 的留守联检证据覆盖，
        # 等待段只保留仍由 AI Tuner 产出的 mtpcs / profit。
        required = (('mtpcs','profit') if digest_outbox.four_profile()
                    else tuple(row[0] for row in digest_outbox.active_sections()))
        if all(key in entries for key in required) or time.monotonic() >= deadline:
            return entries, warnings
        time.sleep(min(poll_seconds, max(0.0, deadline - time.monotonic())))


def send(webhook_file: Path, message: str) -> None:
    """通过飞书自定义机器人发送一条文本消息。"""
    webhook = webhook_file.read_text(encoding="utf-8").strip()
    if not webhook.startswith("https://open.feishu.cn/open-apis/bot/v2/hook/"):
        raise ValueError("invalid Feishu webhook URL")
    payload = json.dumps({"msg_type": "text", "content": {"text": message}}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as response:
        result = json.loads(response.read())
    codes = [result[k] for k in ("code", "StatusCode") if k in result] if isinstance(result, dict) else []
    if not codes or any(type(code) is not int for code in codes):
        raise RuntimeError("Feishu webhook returned no numeric status code")
    for code in codes:
        if code != 0:
            raise RuntimeError(f"Feishu webhook rejected the digest (code={code})")


def archive(entries: dict, now: dt.datetime) -> None:
    """把已发送的段落移动到同目录 archive/YYYY-MM-DD/。"""
    for entry in entries.values():
        source = Path(entry["path"])
        target_dir = source.parent / "archive" / f"{now:%Y-%m-%d}"
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target_dir / source.name))


def main() -> int:
    parser = argparse.ArgumentParser(description="交易系统每日巡检汇总")
    parser.add_argument("--outbox-dir", action="append", default=None,
                        help="outbox 目录，可重复；默认读取宿主机与容器两处")
    parser.add_argument("--webhook-file", type=Path,
                        default=Path("/root/trading_system/.secrets/daily_digest_webhook"))
    parser.add_argument("--wait-seconds", type=int, default=240)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-archive", action="store_true")
    args = parser.parse_args()

    dirs = tuple(args.outbox_dir) if args.outbox_dir else DEFAULT_DIRS
    now = dt.datetime.now(TZ)
    previews = (prepare_missing(dirs, now, dry_run=args.dry_run)
                if args.outbox_dir is None else {})
    if args.dry_run:
        entries, warnings = collect(dirs, now.date())
        entries.update(previews)
    else:
        entries, warnings = wait_for_sections(dirs, now.date(), args.wait_seconds)
    for warning in warnings:
        print(f"outbox 告警: {warning}", file=sys.stderr)

    evidence = None
    if digest_outbox.four_profile():
        try:
            from ai_tuner.ops import morning_split
        except ImportError:
            import morning_split
        evidence = morning_split.collect()
    now = dt.datetime.now(TZ)
    for message in build_messages(entries, now, evidence=evidence):
        print(message)
        if args.dry_run:
            continue
        send(args.webhook_file, message)

    if args.dry_run:
        return 0
    if entries and not args.no_archive:
        archive(entries, now)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"daily digest failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
