"""User Data Stream 采集器命令行入口。"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from typing import List, Optional

from . import store
from .config import load_config
from .service import now_ms, run_daemon


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument("--base-dir", default=None, help="相对路径解析基准目录")
    parser.add_argument("--log-level", default="INFO")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="币安 User Data Stream 单实例采集器")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="常驻采集（单实例）")
    _add_common(serve)
    health = sub.add_parser("health", help="健康检查（心跳新鲜且 WS 已连接）")
    _add_common(health)
    stats = sub.add_parser("stats", help="输出采集统计与状态")
    _add_common(stats)
    init_db = sub.add_parser("init-db", help="仅初始化本地证据库")
    _add_common(init_db)
    return parser


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.base_dir, require_credentials=True)
    _configure_logging(args.log_level)
    try:
        asyncio.run(run_daemon(cfg))
    except KeyboardInterrupt:
        return 0
    return 0


def _cmd_health(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.base_dir, require_credentials=False)
    _configure_logging(args.log_level)
    if not cfg.db_path.exists():
        print(json.dumps({"ok": False, "reason": "db_missing",
                          "db_path": str(cfg.db_path)}, ensure_ascii=False))
        return 1
    conn = store.open_store_readonly(cfg.db_path, cfg.busy_timeout_ms)
    try:
        heartbeat = store.read_health(conn, cfg.account_id)
    finally:
        conn.close()
    current = now_ms()
    if heartbeat is None:
        print(json.dumps({"ok": False, "reason": "heartbeat_missing"},
                         ensure_ascii=False))
        return 1
    age_ms = current - int(heartbeat["updated_at_ms"])
    fresh = age_ms <= int(cfg.health_max_age_seconds * 1000)
    connected = bool(heartbeat["ws_connected"])
    ok = fresh and connected
    reason = "ok" if ok else ("stale" if not fresh else "ws_disconnected")
    print(json.dumps({
        "ok": ok, "reason": reason, "age_ms": age_ms,
        "ws_connected": connected, "detail": heartbeat.get("detail"),
        "last_event_time_ms": heartbeat.get("last_event_time_ms"),
    }, ensure_ascii=False))
    return 0 if ok else 1


def _cmd_stats(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.base_dir, require_credentials=False)
    _configure_logging(args.log_level)
    if not cfg.db_path.exists():
        print(json.dumps({"ok": False, "reason": "db_missing"},
                         ensure_ascii=False))
        return 1
    conn = store.open_store_readonly(cfg.db_path, cfg.busy_timeout_ms)
    try:
        data = store.stats(conn, cfg.account_id)
    finally:
        conn.close()
    print(json.dumps({"ok": True, "account_mode": cfg.account_mode,
                      "account_id": cfg.account_id, **data},
                     ensure_ascii=False, default=str))
    return 0


def _cmd_init_db(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.base_dir, require_credentials=False)
    _configure_logging(args.log_level)
    conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
    conn.close()
    print(json.dumps({"ok": True, "db_path": str(cfg.db_path)},
                     ensure_ascii=False))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "health":
        return _cmd_health(args)
    if args.command == "stats":
        return _cmd_stats(args)
    if args.command == "init-db":
        return _cmd_init_db(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
