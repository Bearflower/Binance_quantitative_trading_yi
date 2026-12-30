#!/usr/bin/env python3
"""发送飞书巡检报告：正文来自 stdin，Webhook 从受保护配置文件读取并严格解析回执。"""
import json
import os
import re
import sys
import urllib.request


def read_webhook(config_path):
    """优先读取环境变量，其次从受保护配置文件解析 FEISHU_WEBHOOK。"""
    value = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if value:
        return value
    if not config_path:
        return ""
    pattern = re.compile(r"^\s*(?:export\s+)?FEISHU_WEBHOOK\s*=\s*(.*?)\s*$")
    with open(config_path, "r", encoding="utf-8") as stream:
        for line in stream:
            match = pattern.match(line)
            if not match:
                continue
            raw = match.group(1)
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
                raw = raw[1:-1]
            return raw.strip()
    return ""


def receipt_ok(body):
    """严格解析飞书回执：任一状态字段失败或类型异常都判失败。"""
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    checked = 0
    for key in ("code", "StatusCode"):
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, int) or value != 0:
            return False
        checked += 1
    return checked > 0


def send(report, webhook, timeout=10):
    payload = {"msg_type": "text", "content": {"text": report}}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        webhook, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode()
    print(f"飞书消息响应：{body}")
    return receipt_ok(body)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    report = sys.stdin.read()
    config_path = args[0] if args else ""
    webhook = read_webhook(config_path)
    if not webhook:
        print("❌ 飞书 Webhook 未配置")
        return 1
    try:
        ok = send(report, webhook)
    except Exception as exc:
        print(f"❌ 飞书消息发送失败：{exc}")
        return 1
    if ok:
        print("✅ 飞书消息发送成功")
        return 0
    print("❌ 飞书消息发送失败：回执状态非成功")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
