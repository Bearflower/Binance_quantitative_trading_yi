"""AI Tuner 单实例历史任务互斥。"""
import asyncio
from functools import partial
from datetime import timedelta

from shared.job_journal import AlreadyWaiting, JobJournal, QueueTimeout

try:
    from asyncio import timeout
except ImportError:  # Python 3.10 使用 aiohttp 已依赖的兼容实现
    from async_timeout import timeout


class HistoryGate:
    def __init__(self, wait_seconds=30):
        self.wait_seconds = wait_seconds
        self._lock = asyncio.Lock()
        self._waiting = set()

    def scheduled(self, name, callback):
        return partial(self.run, name, callback)

    async def run(self, name, callback):
        if name in self._waiting:
            raise AlreadyWaiting(name)
        self._waiting.add(name)
        try:
            async with timeout(self.wait_seconds):
                await self._lock.acquire()
        except asyncio.TimeoutError as exc:
            raise QueueTimeout(name) from exc
        finally:
            self._waiting.remove(name)
        # 排队期限不影响已开始的写入，正常关停仍可取消任务。
        try:
            return await callback()
        finally:
            self._lock.release()


def phase_entry_activity(scheduler, started_at):
    # Re-anchor after catch-up: registering an offset before a slow start can
    # leave both interval triggers overdue at the same instant.
    jobs = {job.id: job for job in scheduler.get_jobs()}
    if 'account_risk' in jobs and 'entry_activity' in jobs:
        jobs['account_risk'].modify(next_run_time=started_at)
        jobs['entry_activity'].modify(next_run_time=started_at + timedelta(seconds=10))
        from shared.live_portfolio import four_live
        if four_live():
            for name, seconds in [('classic_observation_shadow', 15), ('entry_expiry', 30),
                                  ('classic_equity_valuation', 50)]:
                if name in jobs:
                    jobs[name].modify(next_run_time=started_at + timedelta(seconds=seconds))
