"""User Data Stream 常驻服务：单实例文件锁 + listenKey 生命周期 + WS 收流落库。"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import time
from typing import Any, Callable, Dict, Optional

import aiohttp

from . import store
from .client import UserDataRestClient, build_ws_url
from .config import UserDataConfig
from .events import parse_event

logger = logging.getLogger(__name__)


class _StreamStopped(Exception):
    pass


class _ConnectionLost(RuntimeError):
    pass


def now_ms() -> int:
    return int(time.time() * 1000)


def listen_key_fingerprint(listen_key: str) -> str:
    return hashlib.sha256(listen_key.encode("utf-8")).hexdigest()


def acquire_instance_lock(db_path) -> int:
    """单实例文件锁：同一证据库只允许一个采集器进程连接。"""
    lock_path = db_path.parent / (db_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise RuntimeError("user data stream collector 已在运行，拒绝重复实例") from exc
    return fd


async def default_ws_factory(url: str, heartbeat: float):
    session = aiohttp.ClientSession()
    try:
        ws = await session.ws_connect(url, heartbeat=heartbeat)
    except Exception:
        await session.close()
        raise
    return session, ws


async def _close_transport(ws, session) -> None:
    for closer in (ws, session):
        if closer is None:
            continue
        try:
            close = getattr(closer, "close", None)
            if close is not None:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
        except Exception as exc:
            logger.debug("关闭 WS 传输失败: %s: %s", type(exc).__name__, exc)


def _decode_text(raw_text: Any) -> Optional[Dict[str, Any]]:
    try:
        payload = json.loads(raw_text)
    except (TypeError, ValueError):
        logger.warning("丢弃无法解码的 user data stream 文本帧")
        return None
    return payload if isinstance(payload, dict) else None


async def _capture_snapshot(client: UserDataRestClient, conn, cfg: UserDataConfig,
                            kind: str) -> None:
    """启动/重连后抓取一次账户与持仓快照（失败不阻断收流，只记录错误）。"""
    try:
        payload = await client.fetch_account_snapshot()
    except Exception as exc:
        logger.warning("账户快照失败 kind=%s reason=%s", kind, type(exc).__name__)
        store.update_stream_state(
            conn, cfg.account_id, now_ms(),
            last_snapshot_error=f"{kind}:{type(exc).__name__}")
        return
    store.insert_snapshot(conn, cfg.account_id, kind, now_ms(), payload)
    store.update_stream_state(
        conn, cfg.account_id, now_ms(), last_snapshot_error=None)
    logger.info("账户快照已落库 kind=%s", kind)


async def _run_connection(client: UserDataRestClient, conn, cfg: UserDataConfig,
                          *, ws_factory, should_stop, clock,
                          first_connect: bool,
                          outcome: Dict[str, bool]) -> None:
    listen_key: Optional[str] = None
    created_ms: Optional[int] = None
    renewed_ms: Optional[int] = None
    connection_id: Optional[int] = None
    events_received = 0
    last_event_time: Optional[int] = None
    session = None
    ws = None
    snapshot_task = None
    try:
        listen_key = await client.create_listen_key()
        created_ms = now_ms()
        store.update_stream_state(
            conn, cfg.account_id, created_ms, ws_connected=False,
            last_listen_key_created_at_ms=created_ms, consecutive_failures=0)
        url = build_ws_url(cfg, listen_key)
        factory = ws_factory or default_ws_factory
        session, ws = await factory(url, cfg.ws_heartbeat_seconds)
        connected_ms = now_ms()
        outcome["connected"] = True
        connection_id = store.record_connection_start(
            conn, cfg.account_id, listen_key_fingerprint(listen_key), connected_ms)
        store.update_stream_state(
            conn, cfg.account_id, connected_ms, ws_connected=True,
            last_connected_at_ms=connected_ms)
        store.update_heartbeat(
            conn, cfg.account_id, connected_ms, True,
            listen_key_created_at_ms=created_ms,
            last_event_time_ms=last_event_time,
            connection_id=connection_id, detail="connected")
        logger.info("user data stream 已连接 mode=%s prefix=%s",
                    cfg.account_mode, cfg.ws_path_prefix)
        if cfg.snapshot_enabled:
            snapshot_task = asyncio.create_task(_capture_snapshot(
                client, conn, cfg, "startup" if first_connect else "reconnect"))
        connected_at = clock()
        lease_confirmed = connected_at
        lease_deadline = lease_confirmed + cfg.lease_seconds
        keepalive_at = lease_confirmed + cfg.keepalive_interval_seconds
        keepalive_retry_at: Optional[float] = None
        last_heartbeat = clock()
        while should_stop is None or not should_stop():
            current_mono = clock()
            if current_mono >= lease_deadline:
                raise _ConnectionLost("listenKey 续期截止时间已到")
            if keepalive_retry_at is None and current_mono >= keepalive_at:
                keepalive_retry_at = current_mono
            if keepalive_retry_at is not None and current_mono >= keepalive_retry_at:
                try:
                    await client.keepalive_listen_key(listen_key)
                except Exception as exc:
                    logger.warning("listenKey 续期失败，稍后重试: %s", type(exc).__name__)
                    keepalive_retry_at = current_mono + cfg.keepalive_retry_seconds
                else:
                    renewed_ms = now_ms()
                    lease_confirmed = current_mono
                    lease_deadline = lease_confirmed + cfg.lease_seconds
                    keepalive_at = lease_confirmed + cfg.keepalive_interval_seconds
                    keepalive_retry_at = None
                    store.update_stream_state(
                        conn, cfg.account_id, renewed_ms,
                        last_listen_key_renewed_at_ms=renewed_ms)
                    logger.info("listenKey 续期成功")
            if current_mono - connected_at >= cfg.connection_max_age_seconds:
                raise _ConnectionLost("连接达到最大存活时长，主动轮换")
            try:
                message = await asyncio.wait_for(
                    ws.receive(), timeout=cfg.receive_timeout_seconds)
            except asyncio.TimeoutError:
                message = None
            if message is not None:
                mtype = getattr(message, "type", None)
                if mtype == aiohttp.WSMsgType.TEXT:
                    raw = _decode_text(message.data)
                    if raw is not None:
                        parsed = parse_event(raw, cfg.account_id, now_ms())
                        if parsed is not None:
                            if store.insert_stream_event(conn, parsed):
                                events_received += 1
                                last_event_time = parsed["event_time_ms"]
                            if raw.get("e") == "listenKeyExpired":
                                raise _ConnectionLost("listenKeyExpired")
                elif mtype in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE,
                               aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    raise _ConnectionLost(f"websocket_{mtype.name.lower()}")
            current_mono = clock()
            if current_mono - last_heartbeat >= cfg.heartbeat_interval_seconds:
                current_ms = now_ms()
                store.update_heartbeat(
                    conn, cfg.account_id, current_ms, True,
                    listen_key_created_at_ms=created_ms,
                    listen_key_renewed_at_ms=renewed_ms,
                    last_event_time_ms=last_event_time,
                    connection_id=connection_id, detail="streaming")
                if connection_id is not None:
                    store.update_connection_events(
                        conn, connection_id, events_received, current_ms)
                last_heartbeat = current_mono
        raise _StreamStopped("stop requested")
    except _StreamStopped:
        shutdown_ms = now_ms()
        if connection_id is not None:
            store.record_connection_end(
                conn, connection_id, shutdown_ms, "shutdown", events_received)
            connection_id = None
        store.update_stream_state(
            conn, cfg.account_id, shutdown_ms, ws_connected=False,
            last_disconnected_at_ms=shutdown_ms)
        store.update_heartbeat(
            conn, cfg.account_id, shutdown_ms, False,
            listen_key_created_at_ms=created_ms,
            listen_key_renewed_at_ms=renewed_ms,
            last_event_time_ms=last_event_time,
            connection_id=None, detail="shutdown")
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        current_ms = now_ms()
        logger.warning("user data stream 中断 reason=%s detail=%s",
                       type(exc).__name__, str(exc)[:200])
        if connection_id is not None:
            store.record_connection_end(
                conn, connection_id, current_ms, type(exc).__name__, events_received)
            connection_id = None
        store.increment_failures(conn, cfg.account_id, current_ms)
        store.update_stream_state(
            conn, cfg.account_id, current_ms, ws_connected=False,
            last_disconnected_at_ms=current_ms)
        store.update_heartbeat(
            conn, cfg.account_id, current_ms, False,
            listen_key_created_at_ms=created_ms,
            listen_key_renewed_at_ms=renewed_ms,
            last_event_time_ms=last_event_time,
            connection_id=None, detail=type(exc).__name__)
        raise
    finally:
        if snapshot_task is not None:
            snapshot_task.cancel()
            with contextlib.suppress(BaseException):
                await snapshot_task
        await _close_transport(ws, session)
        if connection_id is not None:
            with contextlib.suppress(Exception):
                store.record_connection_end(
                    conn, connection_id, now_ms(), "cancelled", events_received)


async def run_daemon(cfg: UserDataConfig, *, ws_factory=None,
                     sleep: Callable[[float], Any] = asyncio.sleep,
                     should_stop: Optional[Callable[[], bool]] = None,
                     clock: Callable[[], float] = time.monotonic) -> None:
    """常驻循环：listenKey -> WS -> 事件落库 -> 断线退避重连。"""
    lock_fd = acquire_instance_lock(cfg.db_path)
    conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
    client = UserDataRestClient(cfg)
    try:
        await client.__aenter__()
        recovered = store.recover_open_connections(conn, cfg.account_id, now_ms())
        if recovered:
            logger.warning("发现上次未关闭连接 %s 条，已标记需缺口核对", recovered)
        store.update_stream_state(conn, cfg.account_id, now_ms(), ws_connected=False)
        delay = cfg.reconnect_initial_seconds
        first_connect = True
        last_cleanup = now_ms()
        while should_stop is None or not should_stop():
            if now_ms() - last_cleanup >= 3600 * 1000:
                deleted = store.cleanup_old_events(
                    conn, cfg.account_id, cfg.retention_hours, now_ms())
                if deleted:
                    logger.info("过期流事件清理完成: %s 条", deleted)
                last_cleanup = now_ms()
            outcome = {"connected": False}
            try:
                await _run_connection(
                    client, conn, cfg, ws_factory=ws_factory,
                    should_stop=should_stop, clock=clock,
                    first_connect=first_connect, outcome=outcome)
            except _StreamStopped:
                break
            except asyncio.CancelledError:
                raise
            except Exception:
                # _run_connection 已记录状态与心跳；外层负责退避重连
                pass
            finally:
                if outcome["connected"]:
                    first_connect = False
            if should_stop is not None and should_stop():
                break
            if outcome["connected"]:
                delay = cfg.reconnect_initial_seconds
            await sleep(delay)
            if not outcome["connected"]:
                delay = min(delay * 2, cfg.reconnect_max_seconds)
    finally:
        await client.__aexit__(None, None, None)
        try:
            conn.close()
        finally:
            os.close(lock_fd)
