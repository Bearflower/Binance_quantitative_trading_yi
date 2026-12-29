"""本地调度事件记录。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import threading
import time
import uuid
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from apscheduler import events

class AlreadyWaiting(RuntimeError):
    """同名历史任务已在排队。"""


class QueueTimeout(RuntimeError):
    """历史任务等锁超时。"""


_ANALYSIS = frozenset(('signal', 'no_signal', 'symbol_error', 'downstream_error',
                       'data_gap', 'no_symbols', 'run_error'))
_STATUS = {
    events.EVENT_JOB_SUBMITTED: 'submitted',
    events.EVENT_JOB_EXECUTED: 'completed',  # 仅表示函数返回，业务结论见原报告
    events.EVENT_JOB_ERROR: 'error',
    events.EVENT_JOB_MISSED: 'missed',
    events.EVENT_JOB_MAX_INSTANCES: 'max_instances',
}
_GENERATION = uuid.uuid4().hex


def _rss_bytes():
    try:
        pages = Path('/proc/self/statm').read_text().split()[1]
        return int(pages) * os.sysconf('SC_PAGE_SIZE')
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def _pressure_sample(group):
    # This runs on the writer thread, independently of the asyncio event loop.
    try:
        limit = int((group/'memory.max').read_text())
        current = int((group/'memory.current').read_text())
        if limit <= 0 or current * 5 < limit * 4:
            return None
        sample = dict(status='memory_pressure', generation=_GENERATION, job_id='process',
                      observed_utc=datetime.now(timezone.utc).isoformat(),
                      cgroup_bytes=current, limit_bytes=limit)
        for name, field in [('memory.swap.current', 'swap_bytes'), ('memory.peak', 'peak_bytes')]:
            try:
                sample[field] = int((group/name).read_text())
            except (OSError, ValueError):
                pass
        return sample
    except (OSError, ValueError):
        return None


class _QuietHandler(RotatingFileHandler):
    def handleError(self, record):
        # 标准处理器会向 stderr 打印异常及上下文。
        pass


class JobJournal:
    """有界尽力记录，磁盘及进程信息读取均在独立线程内。"""
    def __init__(self, path: Path, max_bytes=2 * 1024 * 1024, capacity=512):
        self.path = path
        self.max_bytes = max_bytes
        self._queue = queue.Queue(maxsize=capacity)
        self._stop = threading.Event()
        self._scheduler = None
        self.dropped = 0
        self.pressure_group = None

    def start(self, scheduler):
        try:
            self.thread = threading.Thread(target=self._write_loop, daemon=True,
                                           name='job-journal')
            self.thread.start()
            scheduler.add_listener(self._observe, sum(_STATUS))
            self._scheduler = scheduler
        except Exception:
            self._stop.set()
            raise

    async def close(self):
        self._stop.set()
        try:
            if self._scheduler is not None:
                self._scheduler.remove_listener(self._observe)
                self._scheduler = None
            if getattr(self, 'thread', None) and self.thread.is_alive():
                await asyncio.to_thread(self.thread.join, 1)
        except Exception:
            # 诊断线程不可妨碍共享连接关闭。
            pass

    def _observe(self, event):
        if self._stop.is_set():
            return
        try:
            status = _STATUS[event.code]
            if event.code == events.EVENT_JOB_ERROR:
                if isinstance(event.exception, QueueTimeout):
                    status = 'queue_timeout'
                elif isinstance(event.exception, AlreadyWaiting):
                    status = 'already_waiting'
            slots = (event.scheduled_run_times if event.code in (
                events.EVENT_JOB_SUBMITTED, events.EVENT_JOB_MAX_INSTANCES)
                else (event.scheduled_run_time,))
            observed = datetime.now(timezone.utc).isoformat()
            for slot in slots:
                # 只保留白名单字段，禁止将事件对象带入队列。
                row = dict(
                    job_id=event.job_id[:128], scheduled_utc=slot.astimezone(timezone.utc).isoformat(),
                    observed_utc=observed, generation=_GENERATION, status=status)
                if event.code == events.EVENT_JOB_EXECUTED and event.job_id in (
                        'btc_eth_strategy', 'btc_eth_aggressive_strategy'):
                    value = getattr(event, 'retval', None)
                    if type(value) is str and value in _ANALYSIS:
                        row['analysis'] = value
                self._queue.put_nowait(row)
        except Exception:
            self.dropped += 1

    def _write_loop(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handler = _QuietHandler(self.path, maxBytes=self.max_bytes, backupCount=3,
                                    encoding='utf-8', delay=True)
            try:
                probe_at = time.monotonic() + 5
                while not self._stop.is_set() or not self._queue.empty():
                    row = None
                    if self.pressure_group is not None and time.monotonic() >= probe_at:
                        probe_at = time.monotonic() + 5
                        row = _pressure_sample(self.pressure_group)
                    if row is None:
                        try:
                            row = self._queue.get(timeout=.1)
                        except queue.Empty:
                            continue
                    row['rss_bytes'] = _rss_bytes()
                    handler.emit(logging.LogRecord('jobs', logging.INFO, '', 0,
                                                   json.dumps(row), (), None))
            finally:
                handler.close()
        except Exception:
            self._stop.set()
