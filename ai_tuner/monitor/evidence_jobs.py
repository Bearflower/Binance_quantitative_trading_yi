"""AI Tuner evidence collection and shadow review; never activates allocations."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from ai_tuner.allocation.activity_evidence import (
    collect_entry_activity, collect_flat_anchors,
)
from ai_tuner.monitor.job_runtime import HistoryGate
from ai_tuner.monitor import sampler
from shared.accounting.risk_memory import ReplayPressure
import logging
from ai_tuner.monitor import history_process
from ai_tuner.monitor.trial_risk_evidence import account_initial_margin
from ai_tuner.allocation.shadow_allocation import preview_monthly_allocation
from ai_tuner.monitor.account_risk import classic_budget_block, collect_account_risk, observe_classic_equity
from ai_tuner.monitor.classic_account_risk import collect_classic_risk, READY, risk_allows_allocation
from shared import egress_budget
from shared.accounting.history_tolerance import read_history_acceptance
from ai_tuner.monitor.reduced_trial import BEIJING, NotificationState
from ai_tuner.monitor.risk_incidents import advance, delivered as incident_delivered, HEALTHY, notification_signature
from shared.accounting.pm_equity_bridge import observe_pm_equity
from shared.accounting.account_cutover import account_cutover_ms
from shared.new_coin_recovery_evidence import owned_recovery_reduction_algos, verify_tp1_tail
from shared.condition_orders import classic_owned_algos
from shared.trade_logger import TradeLogger
from shared.binance_api import BinanceAPIError


def _sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_report(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('unsafe evidence report path')
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    try:
        with temporary.open('w', encoding='utf-8') as handle:
            json.dump(value, handle, sort_keys=True, ensure_ascii=False, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


# Bound the whole classic observation, not each individual HTTP request.
# Leave time before the next minute tick; cancellation rolls back DB contexts.
CLASSIC_SAMPLE_TIMEOUT_SECONDS = 45.0
# Include admission, database replay and cleanup in the attribution budget.
# Keep the original outer 45 s guard and never overlap a cancelled writer.
CLASSIC_ATTRIBUTION_READ_SECONDS = 36.0
CLASSIC_ANCHOR_READ_SECONDS = 50.0
# 本地预算让路时在 remaining read_deadline 内退避重试（不延长 36s 期限）。
_ATTRIBUTION_BUDGET_RETRY_BASE_SECONDS = 1.0
_ATTRIBUTION_BUDGET_RETRY_MAX_SECONDS = 4.0
_ATTRIBUTION_BUDGET_RETRY_MIN_REMAINING_SECONDS = 2.0


def _budget_notice(context):
    code = context.get('collection_error_code')
    if code == -1003 and context.get('local_budget_yield') is True:
        return '本轮因本地请求预算或冷却保护暂停采集（内部代码 -1003）。\n'
    if context.get('attribution_budget_yield') is True and code is None:
        return '收入归因因请求预算或冷却保护暂停，仍需重新核验。\n'
    if code == -1003:
        return '采集错误码 -1003，需核对请求预算及交易所限流记录。\n'
    return f"API 错误码: {code}\n" if code is not None else ''


class EvidenceJobs:
    def __init__(self, db, pm, wallet, messenger, config, state_dir: Path):
        self.db, self.pm, self.wallet, self.messenger = db, pm, wallet, messenger
        self.classic = getattr(pm, 'use_unified_account', True) is False
        self.history_gate = HistoryGate()
        self.config = config
        self.state_dir = Path(state_dir) / 'classic' if self.classic else Path(state_dir)
        self.budget = dict(config['account_risk']['budget'])
        self._classic_policy = None
        self._last_committed_ms = 0
        self._native_priority = None
        if self.budget.get('account_id') != 'default':
            raise ValueError('reviewed budget covers only default PM')

    def _record_sample(self, result):
        # Called after the native transaction returns. Never seed from report files.
        stamp = result.get('as_of_ms')
        if (result.get('financial_evidence_verified') is True and type(stamp) is int
                and 0 < stamp <= int(time.time()*1000)):
            self._last_committed_ms = max(self._last_committed_ms, stamp)

    def sampling_health(self):
        if not self.classic:
            return 'not_applicable'
        if not self._last_committed_ms:
            return 'missing'
        age = int(time.time()*1000) - self._last_committed_ms
        limit = self.budget.get('max_snapshot_age_ms', 120000)
        if type(limit) is not int or not 0 <= age <= limit:
            return 'stale'
        return 'fresh'

    def latest_risk(self):
        risk = {}
        try:
            risk = json.loads((self.state_dir / 'account-risk-latest.json').read_text())
            # A cold start may lack policy but must retain an account-matching
            # safety latch. Never restore readiness without the active approval.
            if self.classic and self._classic_policy is None:
                raise ValueError('classic acceptance unavailable')
            if (not isinstance(risk, dict) or risk.get('account_id') != self.budget['account_id']
                    or risk.get('budget_id') != (f"{self.budget['account_id']}-classic-{self._classic_policy.revision}" if self.classic else self.budget['budget_id'])):
                raise ValueError('risk identity mismatch')
            age = int(time.time()*1000) - risk['as_of_ms']
            if age < 0 or age > self.budget.get('max_snapshot_age_ms', 120000):
                raise ValueError('risk snapshot stale')
            if self.classic and (risk.get('acceptance_sha256') != self._classic_policy.receipt_sha256):
                raise ValueError('classic acceptance changed')
            return risk
        except (OSError, ValueError, KeyError, TypeError):
            latched = (isinstance(risk, dict) and risk.get('account_id') == self.budget['account_id']
                       and (self.classic or risk.get('budget_id') == self.budget['budget_id'])
                       and (risk.get('known_breach') or risk.get('status') == 'SAFETY_REVIEW'))
            if self.classic and self._classic_policy is None and not latched:
                return classic_budget_block(self.budget['account_id'])
            return {'status': 'SAFETY_REVIEW' if latched else 'BLOCKED_DATA',
                    'known_breach': risk.get('known_breach') if latched else None, 'account_id': self.budget['account_id'],
                    'budget_id': self.budget['budget_id'], 'limit_ratio': '0.05',
                    'max_drawdown_ratio': (risk.get('max_drawdown_ratio')
                        if self.classic and latched and risk.get('known_breach') else None),
                    'current_drawdown_ratio': None,
                    'reasons': ['account_risk_latest_unverified']}

    async def risk_for_consumer(self):
        return await sampler.committed(self)

    async def sample_risk(self):
        if sampler.external() and not getattr(self,'_isolated_writer',False):
            raise RuntimeError('only independent sampler can collect')
        pin_path = self.state_dir / 'account-risk-baseline-pin.json'
        budget = dict(self.budget)
        try:
            pin = None if self.classic else json.loads(pin_path.read_text())
        except FileNotFoundError:
            pin = None
        if pin is not None:
            if (not isinstance(pin, dict) or pin.get('account_id') != budget['account_id']
                    or pin.get('account_identity') != budget['account_identity']):
                raise ValueError('persisted risk baseline account mismatch')
            budget['expected_baseline_time_ms'] = pin['exchange_time_ms']
        if self.classic:
            previous = self.latest_risk()
            sample_started = time.monotonic()
            # Owned by this invocation, including the child cancelled by wait_for.
            stages = []
            try:
                result = await asyncio.wait_for(self._capture_classic_risk(budget, stages=stages),
                                                timeout=CLASSIC_SAMPLE_TIMEOUT_SECONDS)
                self._record_sample(result)
            except Exception as exc:
                from ai_tuner.engine.request_budget import BudgetYieldError
                result = classic_budget_block(budget['account_id'])
                finished = time.monotonic()
                result['collection_elapsed_ms'] = round((finished-sample_started)*1000)
                if stages and isinstance(exc, (asyncio.TimeoutError, TimeoutError, BudgetYieldError, egress_budget.Deferred)):
                    result['collection_stage'] = stages[-1][0]
                    timing = {}
                    for (stage, start), (_, end) in zip(stages, stages[1:]+[(None, finished)]):
                        timing[stage] = timing.get(stage, 0.0) + end-start
                    result['sample_timing_ms'] = {k: round(v*1000) for k, v in timing.items()}
                if (stages and stages[-1][0] == 'native'
                        and isinstance(exc, (BudgetYieldError, egress_budget.Deferred))):
                    result['collection_stage'] = 'native_request_budget'
                family = ('BinanceAPIError' if isinstance(exc, BinanceAPIError)
                          else type(exc).__name__)
                result.update(status='SAFETY_REVIEW' if previous.get('known_breach') else 'BLOCKED_DATA',
                    account_id=budget['account_id'], account_mode='classic', as_of_ms=None,
                    known_breach=previous.get('known_breach'), limit_ratio='0.05',
                    max_drawdown_ratio=previous.get('max_drawdown_ratio'),
                    reasons=['classic_risk_collection_failed:' + family])
                # Preserve a safe classifier, never signed URLs or raw messages.
                if type(getattr(exc, 'code', None)) is int:
                    result['collection_error_code'] = exc.code
                    if isinstance(exc, BudgetYieldError) and exc.code == -1003:
                        result['local_budget_yield'] = True
            if previous.get('known_breach') and not result.get('known_breach'):
                result.update(status='SAFETY_REVIEW', known_breach=previous['known_breach'],
                              limit_ratio='0.05',
                              max_drawdown_ratio=previous.get('max_drawdown_ratio'))
                result['reasons'] = [*result.get('reasons', []), 'previously_verified_account_drawdown_breach']
        else:
            with egress_budget.native_sampling():
                result = await collect_account_risk(self.db, self.pm, self.wallet, budget)
        if not self.classic and pin is None and result.get('baseline'):
            self.state_dir.mkdir(parents=True, exist_ok=True)
            # Create once; daily jobs, failures and budget renewals never replace it.
            with pin_path.open('x', encoding='utf-8') as handle:
                json.dump(result['baseline'], handle, sort_keys=True, default=str)
                handle.flush()
                os.fsync(handle.fileno())
        # Immutable detailed facts live in PostgreSQL; this pointer is a report cache.
        summary = {key: value for key, value in result.items() if key != 'evidence'}
        if not self.classic:
            summary['exchange_account_initial_margin_usd'] = account_initial_margin(
                result.get('evidence'), result.get('as_of_ms'))
        # Patch C：采样耗时留痕。把每次采样的 sample_timing_ms / collection_stage /
        # collection_elapsed_ms 追加写到 state_dir/sample-timing.jsonl，用于修复后生产
        # 验收度量。仅诊断文件，不写不可变风险点、不改 payload schema；写失败不得影响
        # 采样主流程（吞掉异常，仅警告日志）。
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            timing_record = {
                'account_id': budget.get('account_id'),
                'as_of_ms': summary.get('as_of_ms'),
                'collection_elapsed_ms': summary.get('collection_elapsed_ms'),
                'collection_stage': summary.get('collection_stage'),
                'sample_timing_ms': summary.get('sample_timing_ms'),
                'status': summary.get('status'),
                'logged_ms': time.time_ns() // 1000000,
            }
            with (self.state_dir / 'sample-timing.jsonl').open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(timing_record, sort_keys=True, default=str) + '\n')
        except Exception as exc:
            logging.getLogger(__name__).warning('sample-timing log unavailable: %s', type(exc).__name__)
        hook=getattr(self,'_commit_hook',None)
        if hook:
            await hook(summary)
            try:
                await asyncio.wait_for(self._notify_risk(summary), 10)
            except Exception as exc:
                logging.getLogger(__name__).warning('risk notification unavailable: %s',type(exc).__name__)
        else:
            atomic_report(self.state_dir / 'account-risk-latest.json', summary)
            await self._notify_risk(summary)
        return summary

    async def _capture_classic_risk(self, budget, *, stages=None):
        from ai_tuner.monitor.classic_account_risk import ClassicPolicyChanged
        from shared.accounting.classic_attribution import (
            AttributionReadTimeout, ClassicAttributionBlocked, reconcile_classic_attribution,
        )
        from ai_tuner.engine.request_budget import (
            request_priority, NATIVE_PRIORITY, attribution_priority, BudgetYieldError,
            global_cooldown_remaining, queue_timeout)

        stages = [] if stages is None else stages
        started = time.monotonic()
        read_deadline = started + CLASSIC_ATTRIBUTION_READ_SECONDS
        # Consume once before awaiting. Never restore this hint from a report.
        priority, self._native_priority = self._native_priority, None
        for attempt in range(2):
            try:
                stages.append(('policy', time.monotonic()))
                self._classic_policy = await read_history_acceptance(self.db, budget['account_id'])
                attribution = None
                receipt = getattr(self._classic_policy, 'receipt_sha256', None)
                identity = (budget['account_id'], receipt)
                defer = (not attempt and receipt and priority is not None
                         and priority[0] == identity and time.monotonic() < priority[1])
                if defer:
                    reason = 'classic_attribution_deferred_for_native'
                    attribution = dict(ready=False, status='BLOCKED_DATA', reason=reason,
                        pending=[reason], account_id=budget['account_id'],
                        receipt_sha256=receipt, stage='native_priority')
                elif self._classic_policy is not None:
                    try:
                        stages.append(('attribution', time.monotonic()))
                        # 轻量阶段诊断容器：随本轮 reconcile 调用创建，超时或异常时
                        # 保留最近正在进行的阶段（不进 financial payload）。
                        phases = {}
                        budget_retry = 0
                        while True:
                            # 临时身份探针使用共享出口时钟。后台归因不占用正式预留。
                            remaining = global_cooldown_remaining()
                            if remaining > 0 and time.monotonic() + remaining + 1 >= read_deadline:
                                raise BudgetYieldError(-1003, 'process cooldown exceeds attribution deadline')
                            left = read_deadline - time.monotonic()
                            if left <= 0:
                                raise AttributionReadTimeout('whole_attribution')
                            scope = queue_timeout(left)
                            try:
                                async with scope:
                                    with attribution_priority(budget['account_id'], deadline=read_deadline):
                                        await egress_budget.check_attribution_start(read_deadline)
                                        attribution = await reconcile_classic_attribution(
                                            self.db, self.pm, acceptance=self._classic_policy,
                                            read_deadline=read_deadline, phases=phases)
                            except AttributionReadTimeout:
                                # AttributionReadTimeout 是 TimeoutError 子类，必须先于外层
                                # 超时捕获；否则真实 stage（uid/window_budget/positions/
                                # links/before_replay）会被误判为 scope 整体超时并覆盖成
                                # whole_attribution。直接 re-raise 保留真实阶段。
                                raise
                            except (BudgetYieldError, egress_budget.Deferred) as exc:
                                # 本地预算短暂让路（02:06 类 134ms 早退）在剩余期限内容忍
                                # 等待预算窗口滑动后重试；真实交易所冷却不重试。
                                budget_retry += 1
                                left = read_deadline - time.monotonic()
                                if (left <= _ATTRIBUTION_BUDGET_RETRY_MIN_REMAINING_SECONDS
                                        or global_cooldown_remaining() > 0):
                                    raise
                                delay = min(_ATTRIBUTION_BUDGET_RETRY_MAX_SECONDS,
                                            _ATTRIBUTION_BUDGET_RETRY_BASE_SECONDS
                                            * (2 ** (budget_retry - 1)), left / 2)
                                logging.getLogger(__name__).warning(
                                    'classic attribution budget retry: attempt=%d delay=%.2f stage=%s phases=%s error=%s',
                                    budget_retry, delay, phases.get('phase'), phases, exc)
                                await asyncio.sleep(delay)
                                continue
                            except (asyncio.TimeoutError, TimeoutError) as exc:
                                expired = scope.expired
                                if not (expired() if callable(expired) else expired):
                                    raise
                                raise AttributionReadTimeout('whole_attribution') from exc
                            expired = scope.expired
                            if (expired() if callable(expired) else expired) or time.monotonic() >= read_deadline:
                                raise AttributionReadTimeout('whole_attribution')
                            break
                    except ReplayPressure:
                        reason='classic_attribution_memory_pressure'
                        attribution=dict(ready=False,status='BLOCKED_DATA',reason=reason,
                            pending=[reason],account_id=budget['account_id'],receipt_sha256=receipt)
                    except (AttributionReadTimeout, BudgetYieldError, egress_budget.Deferred) as exc:
                        # No prior ownership receipt is reusable. Native collection
                        # rechecks UID and policy, then applies the normal gate.
                        reason = 'classic_attribution_read_timeout'
                        # 轻量阶段诊断：仅记 warning 日志，含 reason 与 phases（阶段名+
                        # 耗时）；不放进 financial payload、不打印签名/账户等敏感信息。
                        logging.getLogger(__name__).warning(
                            'classic attribution yield: reason=%s stage=%s phases=%s',
                            reason,
                            exc.args[0] if isinstance(exc, AttributionReadTimeout) else 'request_budget',
                            phases)
                        attribution = dict(ready=False, status='BLOCKED_DATA', reason=reason,
                            pending=[reason], account_id=budget['account_id'],
                            receipt_sha256=self._classic_policy.receipt_sha256,
                            stage=exc.args[0] if isinstance(exc, AttributionReadTimeout) else 'request_budget')
                capture_started = time.monotonic()
                stages.append(('native', capture_started))
                # A 61s IP cooldown cannot fit in this sample. Let admission
                # reject it before waiting on the native account transaction.
                try:
                    with egress_budget.native_sampling(), request_priority(NATIVE_PRIORITY, deadline=started + CLASSIC_SAMPLE_TIMEOUT_SECONDS):
                        result = await collect_classic_risk(
                            self.db, self.pm, budget['account_id'], attribution=attribution,
                            expected_receipt_sha256=receipt,
                            verified_uid_sha256=(attribution or {}).get('uid_sha256')
                            if isinstance(attribution, dict) else None)
                except (BudgetYieldError, egress_budget.Deferred):
                    # A second rejection must not starve attribution indefinitely.
                    if receipt and not defer:
                        self._native_priority = (identity, time.monotonic() + 90)
                    raise
                # Diagnostics belong to the report cache, outside the immutable financial record.
                return dict(result, sample_timing_ms={
                    'policy_and_attribution': round((capture_started - started) * 1000),
                    'native': round((time.monotonic() - capture_started) * 1000),
                })
            except ClassicAttributionBlocked as exc:
                # Only this exact internal code is a policy race; ownership or
                # integrity failures must never be retried as revision changes.
                if exc.args != ('classic_acceptance_changed',):
                    raise
                if attempt:
                    raise ClassicPolicyChanged('classic_policy_revision_changed') from exc
            except ClassicPolicyChanged:
                if attempt:
                    raise

    async def _notify_risk(self, summary):
        # Shadow rollout keeps current production notices until structured
        # attribution conflict identities and v2 migration pass review.
        if self.config.get('account_risk', {}).get('event_notifications_v2') is True:
            return await self._notify_risk_v2(summary)
        return await self._notify_risk_v1(summary)

    def _notice_authority(self):
        account = self.budget['account_id']
        if not self.classic:
            return dict(account_id=account, budget_id=self.budget.get('budget_id'))
        policy = self._classic_policy
        if getattr(policy, 'account_id', None) != account:
            return {}
        return dict(account_id=account, policy_revision=getattr(policy, 'revision', None),
                    acceptance_sha256=getattr(policy, 'receipt_sha256', None))

    def _notice_still_current(self, binding, stamp):
        from ai_tuner.monitor.risk_incidents import RECOVERY_MAX_GAP_MS
        return (binding == self._notice_authority() and type(stamp) is int
                and 0 <= int(time.time()*1000) - stamp <= RECOVERY_MAX_GAP_MS)

    async def _notify_risk_v1(self, summary):
        """Financial gates consume the immediate snapshot, not this notice state."""
        attribution = summary.get('income_attribution') or {}
        from ai_tuner.monitor.risk_incidents import notice_context
        context = notice_context(summary)
        details, symbols = context['attribution_reasons'], context['symbols']
        signature = notification_signature(summary, details=details, symbols=symbols)
        state = NotificationState(self.state_dir / 'account-risk-notified.json')
        checkpoint_path = self.state_dir / 'account-risk-incident.json'
        if checkpoint_path.is_symlink() or checkpoint_path.parent.is_symlink():
            raise ValueError('unsafe risk incident state path')
        now_ms = int(time.time()*1000)
        try:
            checkpoint = json.loads(checkpoint_path.read_text())
            if not isinstance(checkpoint, dict) or checkpoint.get('version') != 1:
                raise ValueError('invalid risk incident state')
        except FileNotFoundError:
            checkpoint = {}
            previous = state._read()
            if previous.get('signature'):
                old_signature = previous['signature']
                old_status = json.loads(old_signature)[0]
                if old_status not in HEALTHY:
                    checkpoint = dict(active_alert=True, alert_signature=old_signature,
                        # A delivered-only legacy record cannot prove that its
                        # episode was stable. Preserve delivery, apply the full
                        # recovery hold without reclassifying any safety fault.
                        transient_episode_open=True, alert_account=self.budget['account_id'],
                        last_data_alert_ms=int(datetime.fromisoformat(previous['delivered_at']).timestamp()*1000))
                    checkpoint['last_delivered_ms'] = checkpoint['last_data_alert_ms']
        from ai_tuner.monitor.risk_incidents import stage_legacy_faults, acknowledge_legacy_fault
        checkpoint, event = advance(checkpoint, summary, signature, now_ms, authority=self._notice_authority())
        attempts = stage_legacy_faults(checkpoint, summary, signature, now_ms, event)
        if attempts:
            event = 'fault'
        elif event == 'fault':
            # Already acknowledged earlier in this episode. No delivery was attempted.
            event = None
        atomic_report(checkpoint_path, checkpoint)
        sent = False
        if attempts:
            confirmed = 0
            first_error = None
            for notice in attempts:
                try:
                    delivered = await self._send_legacy_fault(notice)
                except Exception as exc:
                    first_error = first_error or exc
                    continue
                if delivered is True:
                    acknowledge_legacy_fault(checkpoint, notice, int(time.time()*1000))
                    atomic_report(checkpoint_path, checkpoint)
                    state.mark_delivered(checkpoint['alert_signature'], datetime.fromtimestamp(now_ms/1000, BEIJING))
                    confirmed += 1
            sent = confirmed == len(attempts)
            if first_error:
                raise first_error
        elif event == 'recovery' and self._notice_still_current(
                checkpoint['recovery_binding'], summary.get('as_of_ms')):
            sent = await self.messenger.send_alert(
                '【AI Tuner 主账户回撤预算恢复】',
                f"结论: {summary['status']}；证据已持续满足恢复条件，此前阻断已解除\n"
                f"最大采样回撤: {summary.get('max_drawdown_ratio')}；预算: {summary.get('limit_ratio')}\n"
                '只读考核；不改变自动分配审批或其他门禁。', level='info')
            if sent is True:
                checkpoint = incident_delivered(checkpoint, event, signature, now_ms)
                atomic_report(checkpoint_path, checkpoint)
                state.mark_delivered(signature, datetime.fromtimestamp(now_ms/1000, BEIJING))
        if summary['status'] not in HEALTHY or event:
            end = attribution.get('coverage_end_ms')
            health = dict(observed_ms=now_ms, financial_as_of_ms=summary.get('as_of_ms'),
                status=summary['status'], reasons=summary.get('reasons', []),
                sample_timing_ms=summary.get('sample_timing_ms'),
                collection_elapsed_ms=summary.get('collection_elapsed_ms'),
                collection_stage=summary.get('collection_stage'),
                attribution_reasons=details, symbols=symbols,
                local_budget_yield=context.get('local_budget_yield') is True,
                attribution_budget_yield=context.get('attribution_budget_yield') is True,
                collection_error_code=summary.get('collection_error_code'),
                coverage_end_ms=end,
                watermark_age_ms=now_ms-end if type(end) is int else None,
                notice_event=event, notice_delivered=sent is True)
            digest = hashlib.sha256(json.dumps(health, sort_keys=True).encode()).hexdigest()[:12]
            day = datetime.fromtimestamp(now_ms/1000, BEIJING).date().isoformat()
            atomic_report(self.state_dir / 'risk-health' / day / f'{now_ms}-{digest}.json', health)

    async def _send_legacy_fault(self, notice):
        context = notice['context']
        details, symbols = context['attribution_reasons'], context['symbols']
        detail_text = (f"归因明细: {', '.join(details)}；交易对: {', '.join(symbols) or '未指定'}\n"
                       if details else '')
        followup = ('截止水位后出现新成交，证据待追平；下次采样自动重验，持续阻断需复审。'
                    if details == ['post_cutoff_fill'] else '告警时证据未就绪，持续阻断需复审。')
        if context.get('attribution_rejected'):
            detail_text += '收入归属核验已拒绝，需复查。\n'
        api_detail = _budget_notice(context)
        when = datetime.fromtimestamp(notice['observed_ms']/1000, BEIJING).isoformat()
        label = '历史补发' if notice['attempts'] > 1 else '首次告警'
        return await self.messenger.send_alert(
            '【AI Tuner 主账户回撤预算】',
            f"账户模式 {'经典合约' if self.classic else 'PM'}，网格另评\n结论: {context['status']}\n"
            f"{label}: {when}  编号: {notice['id']}\n"
            f"最大采样回撤: {context['max_drawdown_ratio']}；预算: {context['limit_ratio']}\n"
            f"证据问题: {', '.join(notice['reasons'])}\n"
            f'{detail_text}{api_detail}{followup}\n'
            '只读考核；本次通知不改变自动分配审批或其他门禁。',
            level='warning' if notice['transient'] else 'error')

    async def _notify_risk_v2(self, summary):
        """Queue before electing a sender. Never hold a database transaction over I/O."""
        import fcntl
        from ai_tuner.monitor.risk_incidents import observation_queue, prepare_observation

        checkpoint_path = self.state_dir / 'account-risk-incident.json'
        lock_path = self.state_dir / 'account-risk-incident.lock'
        if checkpoint_path.is_symlink() or checkpoint_path.parent.is_symlink() or lock_path.is_symlink():
            raise ValueError('unsafe risk incident state path')
        self.state_dir.mkdir(parents=True, exist_ok=True)
        observation = prepare_observation(summary, int(time.time()*1000), self._notice_authority())
        with observation_queue(self.state_dir) as queue:
            queue.append(observation)
            first_error = None
            descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                while queue.pending():
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        break  # 已经持久化，由持锁者或重启后消费。
                    try:
                        while (item := queue.first()) is not None:
                            error = await self._consume_risk_notice(checkpoint_path, queue, *item)
                            first_error = first_error or error
                    finally:
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                    # 解锁后再查一次，覆盖空队列检查和解锁之间入队的观察。
            finally:
                os.close(descriptor)
            if first_error is not None:
                raise first_error

    async def _consume_risk_notice(self, checkpoint_path, queue, token, summary):
        from ai_tuner.monitor.risk_incidents import (
            consume_observation, event_id, record_delivery,
        )

        now_ms = summary['observed_ms']
        observed = summary['context']
        try:
            checkpoint = json.loads(checkpoint_path.read_text())
            if not isinstance(checkpoint, dict) or checkpoint.get('version') not in (1, 2):
                raise ValueError('invalid risk incident state')
        except FileNotFoundError:
            checkpoint = {}
            previous = NotificationState(self.state_dir / 'account-risk-notified.json')._read()
            if previous.get('signature'):
                old_signature = previous['signature']
                if json.loads(old_signature)[0] not in HEALTHY:
                    stamp = int(datetime.fromisoformat(previous['delivered_at']).timestamp()*1000)
                    checkpoint = dict(version=1, active_alert=True, alert_signature=old_signature,
                                      transient_episode_open=True, alert_account=self.budget['account_id'],
                                      last_delivered_ms=stamp, last_data_alert_ms=stamp)
        if checkpoint.get('observation_token') == token:
            # 上次可能已完成替换但尚未同步目录。再次核实目录持久化后才能出队。
            _sync_directory(checkpoint_path.parent)
            queue.remove(token)
            return
        checkpoint, events = consume_observation(checkpoint, summary, self._notice_authority())
        checkpoint['observation_token'] = token
        atomic_report(checkpoint_path, checkpoint)
        queue.remove(token)
        outcomes = {}
        first_error = None

        async def send(batch, title, body, level):
            nonlocal checkpoint, first_error
            ids = [event_id(event) for event in batch]
            # 网络调用前先记未知。进程中断或回执写盘失败时，不能推断未送达。
            attempt = record_delivery(checkpoint, batch, 'unknown', now_ms)
            atomic_report(checkpoint_path, attempt)
            # A competing process can enqueue while the checkpoint is being flushed.
            if batch[0]['kind'] == 'recovery' and (
                    not self._notice_still_current(summary['binding'], summary['as_of_ms']) or queue.pending()):
                atomic_report(checkpoint_path, checkpoint)
                return
            checkpoint = attempt
            outcomes.update(dict.fromkeys(ids, 'unknown'))
            try:
                result = await self.messenger.send_alert(title, body, level=level)
            except Exception as exc:
                # 单条发送异常不阻止同轮其他故障投递。取消和持久化异常立即向外传递。
                if first_error is None:
                    first_error = exc
                return
            if result is not True and result is not False:
                return
            status = 'delivered' if result else 'failed'
            checkpoint = record_delivery(checkpoint, batch, status, int(time.time()*1000))
            atomic_report(checkpoint_path, checkpoint)
            outcomes.update(dict.fromkeys(ids, status))

        try:
            for event in (e for e in events if e['kind'] == 'fault'):
                context = event['context']
                details, symbols = context['attribution_reasons'], context['symbols']
                first = datetime.fromtimestamp(event['first_seen_ms']/1000, BEIJING).isoformat()
                last = datetime.fromtimestamp(event['last_seen_ms']/1000, BEIJING).isoformat()
                duration = max(0, event['last_seen_ms']-event['first_seen_ms']) // 1000
                detail_text = (f"归因明细: {', '.join(details)}；交易对: {', '.join(symbols) or '未指定'}\n"
                               if details else '')
                if event['issue_type'] == 'legacy_retry':
                    followup = '旧版历史补发，原始故障分类 ' + ', '.join(event['legacy_reasons'])
                elif event['issue_type'] == 'classic_sampling_gap':
                    followup = ('历史采样缺口需要证据补齐或按审批流程复审；新采样正常不能补回历史缺口。'
                                f"缺口范围: {json.dumps(event.get('detail'), ensure_ascii=False)}")
                elif event.get('transient'):
                    followup = ('截止水位后出现新成交，证据待追平；下次采样自动重验，持续阻断需复审。'
                                if details == ['post_cutoff_fill'] else '自动重试采集与归因；持续阻断需复审。')
                else:
                    followup = '完整性或风险问题需复审；持续采样不代表问题已解除。'
                api_detail = _budget_notice(context)
                await send(
                    [event], '【AI Tuner 主账户回撤预算】',
                    f"账户模式 {'经典合约' if self.classic else 'PM'}，网格另评\n告警时结论: {context['status']}\n"
                    f"最大采样回撤: {context['max_drawdown_ratio']}；预算: {context['limit_ratio']}\n"
                    f"证据问题: {event['issue_type']}\n事件编号: {event_id(event)}\n"
                    f"首次发现: {first}；最近观测: {last}；观测时长: {duration} 秒\n"
                    f'{detail_text}{api_detail}{followup}\n'
                    '只读考核；本次通知不改变自动分配审批或其他门禁。',
                    'warning' if event.get('transient') else 'error')
            recoveries = [event for event in events if event['kind'] == 'recovery']
            if recoveries and not queue.pending():
                context = recoveries[0]['context']
                ids = [event_id(event) for event in recoveries]
                await send(
                    recoveries, '【AI Tuner 主账户回撤预算恢复】',
                    f"结论: {context['status']}；证据已持续满足恢复条件，此前阻断已解除\n"
                    f"事件编号: {', '.join(ids)}\n"
                    f"最大采样回撤: {context['max_drawdown_ratio']}；预算: {context['limit_ratio']}\n"
                    '只读考核；不改变自动分配审批或其他门禁。', 'info')
            return first_error
        finally:
            if observed['status'] not in HEALTHY or events:
                end = summary.get('coverage_end_ms')
                kinds = sorted({event['kind'] for event in events})
                sent_ids = [key for key, outcome in outcomes.items() if outcome == 'delivered']
                health = dict(observed_ms=now_ms, financial_as_of_ms=summary.get('as_of_ms'),
                    status=observed['status'], reasons=summary.get('reasons', []),
                    sample_timing_ms=summary.get('sample_timing_ms'),
                    collection_elapsed_ms=summary.get('collection_elapsed_ms'),
                    collection_stage=summary.get('collection_stage'),
                    attribution_reasons=observed['attribution_reasons'], symbols=observed['symbols'],
                    local_budget_yield=observed.get('local_budget_yield') is True,
                    attribution_budget_yield=observed.get('attribution_budget_yield') is True,
                    collection_error_code=observed['collection_error_code'], coverage_end_ms=end,
                    watermark_age_ms=now_ms-end if type(end) is int else None,
                    notice_event=kinds[0] if len(kinds) == 1 else (kinds or None),
                    notice_delivered=bool(events) and len(sent_ids) == len(events),
                    notice_event_ids=[event_id(e) for e in events],
                    notice_delivered_ids=sent_ids,
                    notice_failed_ids=[key for key, outcome in outcomes.items() if outcome == 'failed'],
                    notice_unknown_ids=[key for key, outcome in outcomes.items() if outcome == 'unknown'])
                digest = hashlib.sha256(json.dumps(health, sort_keys=True).encode()).hexdigest()[:12]
                day = datetime.fromtimestamp(now_ms/1000, BEIJING).date().isoformat()
                atomic_report(self.state_dir / 'risk-health' / day / f'{now_ms}-{digest}.json', health)

    async def sample_classic_observation(self):
        """Shadow raw facts continue independently of attribution/risk timeouts."""
        from ai_tuner.monitor.classic_observation import capture_classic_observation
        from uuid import uuid4
        started = int(time.time()*1000)
        account = self.budget['account_id']
        try:
            binding = getattr(self, '_classic_observation_uid', None)
            if binding is None:
                policy = await asyncio.wait_for(
                    read_history_acceptance(self.db, account), timeout=2)
                if policy is None:
                    raise ValueError('classic_history_acceptance_missing')
                # Activation preserves the account UID across revisions. Cache only
                # that immutable identity, never financial approval/readiness, so
                # DB pool/lock failures cannot suppress subsequent raw facts.
                binding = (account, policy.exchange_uid_sha256)
                self._classic_observation_uid = binding
            if binding[0] != account:
                raise ValueError('classic_observation_account_binding_changed')
            from ai_tuner.engine.request_budget import request_priority, OBSERVATION_PRIORITY
            with request_priority(OBSERVATION_PRIORITY, deadline=time.monotonic() + 40):
                return await asyncio.wait_for(capture_classic_observation(
                    self.pm, self.state_dir, account_id=self.budget['account_id'],
                    expected_uid_sha256=binding[1]), timeout=40)
        except Exception as exc:
            finished = int(time.time()*1000)
            report = dict(status='BLOCKED_DATA', account_id=account,
                          request_started_at_ms=started, observed_at_ms=finished,
                          observed_ms=finished,
                          reasons=['classic_observation_failed:' + type(exc).__name__])
            day = datetime.fromtimestamp(finished/1000, BEIJING).date().isoformat()
            atomic_report(self.state_dir / 'classic-observation-health' / day /
                          f'{finished}-{uuid4().hex}.json', report)
            atomic_report(self.state_dir / 'classic-observation-health.json', report)
            return report

    async def sample_equity_valuation(self):
        from shared.live_portfolio import four_live
        from ai_tuner.engine.request_budget import request_priority, OBSERVATION_PRIORITY
        sampled_at = datetime.now(BEIJING)
        try:
            observation = (observe_classic_equity(self.pm) if self.classic else
                           observe_pm_equity(self.pm, self.wallet))
            with (request_priority(OBSERVATION_PRIORITY) if self.classic and four_live() else nullcontext()):
                result = await asyncio.wait_for(observation, timeout=5)
        except Exception as exc:
            result = {'status': 'BLOCKED_DATA',
                      'reasons': ['valuation_request_failed:' + type(exc).__name__]}
        method = 'classic-usdt-margin-balance-v1' if self.classic else 'pm-usdt-equity-bridge-v1'
        sample = dict(result, method=method, sampled_at=sampled_at.isoformat(),
                      account_scope=self.budget['account_id'],
                      account_identity=(None if self.classic else self.budget['account_identity']),
                      account_mode=('classic' if self.classic else 'pm'))
        body = json.dumps(sample, sort_keys=True).encode()
        directory = self.state_dir / ('classic-equity' if self.classic else 'pm-equity') / sampled_at.date().isoformat()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = directory / f'{sampled_at:%H%M%S%f}-{hashlib.sha256(body).hexdigest()[:16]}.json'
        # Readers see only complete records. A new observation never replaces a prior one.
        with tempfile.NamedTemporaryFile(dir=directory) as temporary:
            temporary.write(body)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.link(temporary.name, target)
        return sample

    async def sample_new_coin_recovery(self):
        observation = {'account_id': self.budget['account_id'],
                       'as_of': datetime.now(BEIJING).isoformat(), 'positions': []}
        try:
            rows = await self.db.fetch_all(
                """SELECT p.symbol, p.position_id, p.quantity, p.entry_price, p.opened_at,
                          p.metadata->>'entry_order_id' AS entry_order_id,
                          p.metadata->>'tp1_algo_id' AS tp1_algo_id,
                          state_data::jsonb->'positions'->p.symbol->>'recovery_position_id'
                            AS recovered_position_id,
                          state_data::jsonb->'positions'->p.symbol->>'recovery_tp1_evidence'
                            AS recovery_tp1_evidence
                   FROM new_coin.short_positions p
                   LEFT JOIN public.strategy_states s ON s.strategy_name='new_coin' AND s.state_key='main'
                   WHERE p.status='open' ORDER BY p.symbol,p.position_id""")
        except Exception as exc:
            observation.update(status='BLOCKED_DATA', reason='position_query:' + type(exc).__name__)
        else:
            for row in rows:
                detail = dict(symbol=row['symbol'], position_id=row['position_id'],
                              tp1_algo_id=row['tp1_algo_id'], status='BLOCKED_DATA')
                try:
                    detail.update(await asyncio.wait_for(self._inspect_new_coin_tp1(row), timeout=18))
                except Exception as exc:
                    detail['reason'] = 'tp1_evidence:' + type(exc).__name__
                observation['positions'].append(detail)
            observation['status'] = 'OBSERVED' if rows else 'WAIT_OPEN_POSITION'

        # Keep the first observation of each evidence state across process restarts.
        material = {k: v for k, v in observation.items() if k != 'as_of'}
        digest = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
        archive = self.state_dir / 'new-coin-recovery' / (digest + '.json')
        if not archive.exists():
            atomic_report(archive, observation)
        atomic_report(self.state_dir / 'new-coin-recovery-latest.json', observation)
        return observation

    async def _inspect_new_coin_tp1(self, row):
        symbol, entry, tp1 = (row[k] for k in ('symbol', 'entry_order_id', 'tp1_algo_id'))
        if (not entry or not tp1 or not entry.isascii() or not tp1.isascii()
                or not entry.isdecimal() or not tp1.isdecimal()
                or int(entry) <= 0 or int(tp1) <= 0 or row['position_id'] != f'{symbol}_{entry}'):
            return {'status': 'BLOCKED_DATA', 'reason': 'position_identity_unverified'}
        algo = await self.pm.get_algo_order(int(tp1))
        account = self.budget['account_id']
        owner = None
        if self.classic:
            owner = TradeLogger(self.db, 'new_coin', account_id=account)
            opened = row['opened_at']
            cutoff = account_cutover_ms(account)
            if not isinstance(opened, datetime) or cutoff is None:
                return {'status': 'BLOCKED_DATA', 'reason': 'opening_epoch_unverified'}
            opened = opened if opened.tzinfo else opened.replace(tzinfo=timezone.utc)
            binding = await classic_owned_algos(self.pm, symbol=symbol, orders=[algo], owner=owner)
            if (opened.timestamp() * 1000 < cutoff or len(binding) != 1
                    or binding[0]['tp_level'] != 1 or binding[0]['order_type'] != 'TAKE_PROFIT'):
                return {'status': 'BLOCKED_DATA', 'reason': 'tp1_strategy_binding_unverified'}
        if (str(algo.get('algoId')) != tp1 or algo.get('symbol') != symbol
                or algo.get('orderType') != 'TAKE_PROFIT' or algo.get('side') != 'BUY'
                or algo.get('positionSide') != 'BOTH' or algo.get('reduceOnly') is not True):
            return {'status': 'BLOCKED_DATA', 'reason': 'algo_identity_unverified'}
        state, actual = algo.get('algoStatus'), str(algo.get('actualOrderId', ''))
        if state == 'NEW' and actual in ('', '0'):
            return {'status': 'WAIT_TP1'}
        if (state != 'FINISHED' or not actual.isascii() or not actual.isdecimal()
                or int(actual) <= 0 or actual == entry):
            return {'status': 'BLOCKED_DATA', 'reason': 'algo_not_confirmed_filled', 'algo_state': state}
        order = await self.pm.get_order(symbol, int(actual))
        executed = Decimal(str(order.get('executedQty')))
        if (str(order.get('orderId')) != actual or order.get('symbol') != symbol
                or order.get('side') != 'BUY' or order.get('positionSide') != 'BOTH'
                or order.get('reduceOnly') is not True or order.get('status') != 'FILLED'
                or not executed.is_finite() or executed <= 0
                or executed != Decimal(str(algo.get('quantity')))):
            return {'status': 'BLOCKED_DATA', 'reason': 'tp1_order_unverified'}
        recovered = (row['recovered_position_id'] == row['position_id']
                     and row['recovery_tp1_evidence'] == 'verified_tail')
        detail = {'tp1_order_id': actual}
        opened = row['opened_at']
        if not isinstance(opened, datetime):
            return dict(detail, status='BLOCKED_DATA', reason='opening_time_unverified')
        opened = opened if opened.tzinfo else opened.replace(tzinfo=timezone.utc)
        live, account_positions = await asyncio.gather(
            self.pm.get_position(symbol), self.pm.get_um_account_positions())
        amounts = [[Decimal(str(p['positionAmt'])) for p in view if p['symbol']==symbol
                    and Decimal(str(p['positionAmt'])) != 0 and p.get('positionSide')=='BOTH']
                   for view in (live,account_positions)]
        if len(amounts[0]) != 1 or amounts[0] != amounts[1] or amounts[0][0] >= 0:
            return dict(detail, status='BLOCKED_DATA', reason='tail_inventory_unverified')
        remaining = -amounts[0][0]
        extra = await owned_recovery_reduction_algos(self.db, account, symbol, int(tp1), opened, classic=self.classic)
        owned_stops = None
        if self.classic:
            owned_stops = {r['algo_id'] for r in await classic_owned_algos(self.pm, symbol=symbol, owner=owner)
                           if r['orderType'] in ('STOP', 'STOP_MARKET')}
        verified = await verify_tp1_tail(
            self.pm, symbol=symbol, entry_order_id=int(entry), tp1_algo_id=int(tp1),
            opened_at=opened, anchor=row['quantity'], entry_price=row['entry_price'], remaining=remaining,
            now=datetime.now(timezone.utc), additional_tp_algo_ids=extra, owned_stop_ids=owned_stops)
        if not verified:
            return dict(detail, status='BLOCKED_DATA', reason='signed_tail_or_protection_unverified')
        return dict(detail, status='RECOVERY_TAIL_VERIFIED' if recovered else 'WAIT_RECOVERY',
                    tail_signed_verified=True, remaining_quantity=str(remaining),
                    additional_tp_algo_ids=list(extra))

    async def check_entry_expiry(self):
        from ai_tuner.monitor.entry_expiry import check_expiry, notify_expiry
        findings = await check_expiry(self)
        now = datetime.now(BEIJING)
        atomic_report(self.state_dir / 'entry-expiry-latest.json',
                      dict(as_of=now.isoformat(), findings=findings))
        await notify_expiry(self, findings, now)
        return findings

    async def sample_activity(self):
        from ai_tuner.engine.request_budget import request_priority
        anchor_deadline = time.monotonic() + CLASSIC_ANCHOR_READ_SECONDS
        result = await collect_entry_activity(self.db, self.pm, self.budget['account_id'],
                                              max_requests=20)
        try:
            # Limit optional anchor reads only, after the order batch is durable.
            # Order lookup outcomes and oldest-first retry order remain unchanged.
            with (request_priority(deadline=anchor_deadline) if self.classic else nullcontext()):
                result['flat_anchors_observed'] = await collect_flat_anchors(
                    self.db, self.pm, self.budget['account_id'])
        except Exception as exc:
            result['flat_anchors_observed'] = None
            result['flat_anchor_error'] = type(exc).__name__
        atomic_report(self.state_dir / 'entry-activity-latest.json', result)
        return result

    async def run_allocation_shadow(self, *, now=None):
        now = now or datetime.now(BEIJING)
        local = now.astimezone(BEIJING)
        right = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        left = (right - timedelta(days=1)).replace(day=1)
        start, end = int(left.timestamp()*1000), int(right.timestamp()*1000)
        account = self.budget['account_id']
        cfg = self.config['capital_allocation']
        strategies = tuple(cfg['participating_strategies'])
        from shared.live_portfolio import four_live, frozen_summary
        if four_live():
            # No four-way ranking or all-history allocation worker in retirement.
            # Keep the last signed ledger intact even if the observation fails.
            result = dict(status='BLOCKED_DATA', mode='shadow_only', allocation=None,
                          account_id=account, as_of=now.isoformat(), live_activation_eligible=False,
                          activation_blocks=['independent_risk_check_required','publication_disabled'])
            from ai_tuner.allocation.three_strategy_plan import approved_rule
            result['approved_rule'] = approved_rule()
            try:
                if local.year >= 2027 and os.getenv("THREE_STRATEGY_PUBLICATION")=="three_strategy_v1":
                    from shared.accounting.allocation_provenance import validate_allocation_chain, entries_list
                    from shared.live_portfolio import MAIN
                    active = await asyncio.wait_for(self.db.fetch_all(
                        "SELECT id,entries FROM public.capital_allocation WHERE status='active' "
                        "AND left(month::text,7)=$1 LIMIT 2", right.strftime('%Y-%m')), timeout=4)
                    if active:
                        if len(active)!=1 or account!='default':
                            raise ValueError('ambiguous_month')
                        items = entries_list(active[0]['entries'])
                        if set(e['strategy_id'] for e in items)!=set(MAIN) or not all(
                                e.get('allocation_constraint')=='three_strategy_v1' for e in items):
                            raise ValueError('invalid_scope')
                        await asyncio.wait_for(validate_allocation_chain(self.db,active[0]),timeout=4)
                        result.update(status='PUBLISHED', ledger_id=active[0]['id'],activation_blocks=[],
                                      ledger=dict(main_allocations={e['strategy_id']:e['allocated_amount'] for e in items},
                                                  frozen_hrs_usdt='0',grid_account='separate'))
                        atomic_report(self.state_dir / 'allocation-shadow-latest.json', result)
                        return result
                transition = (local.year, local.month) == (2027, 1) and local.day <= 3
                month = (left if transition else right).strftime('%Y-%m')
                # Active production uses varchar, some restore fixtures use date.
                query = ("SELECT id,entries FROM public.capital_allocation "
                         "WHERE status='active' AND left(month::text,7)=$1 ")
                if transition:
                    query += ("AND NOT EXISTS (SELECT 1 FROM public.capital_allocation "
                              "WHERE left(month::text,7)='2027-01') ")
                rows = await asyncio.wait_for(self.db.fetch_all(query + 'LIMIT 2', month), timeout=4)
                if len(rows) != 1:
                    raise ValueError('active allocation missing or duplicate')
                result.update(ledger=frozen_summary(rows[0]['entries']), ledger_id=rows[0]['id'])
                if transition:
                    from shared.live_portfolio import january_preview
                    if account != 'default':
                        raise ValueError('wrong account')
                    preview = january_preview(month, rows[0]['entries'])
                    result['january_preview'] = {k:preview[k] for k in
                        ('active','source_month','target_month','grid_account','included_hrs_usdt','total_usdt')}
            except Exception:
                result['activation_blocks'].append('ledger_unverified')
            atomic_report(self.state_dir / 'allocation-shadow-latest.json', result)
            return result
        worker = cfg.get('history_worker')
        failure = None
        try:
            window = dict(account_id=account, start_ms=start, end_ms=end, strategies=list(strategies))
            report, capital, activity = await history_process.monthly_inputs(self.db, window, worker)
        except history_process.WorkerFailed as exc:
            failure = 'history_worker:' + str(exc)
        except Exception as exc:
            failure = 'allocation_evidence_unavailable:' + type(exc).__name__

        # 历史读取可能跨过多次分钟采样。以结束时的授权和风险重新核验。
        if self.classic:
            # Reporting must observe revocation just like the live publisher.
            try:
                self._classic_policy = await read_history_acceptance(self.db, account)
            except Exception:
                self._classic_policy = None
        risk = await self.risk_for_consumer() if sampler.external() else self.latest_risk()
        live = None
        if self.classic:
            policy = self._classic_policy
            live = dict(approved=bool(policy and policy.automatic_allocation is True),
                        risk_ready=False, approval_revision=policy.revision if policy else None)
            try:
                live['risk_ready'] = risk_allows_allocation(risk, policy, int(time.time()*1000))
            except (ValueError, TypeError, KeyError):
                pass
        if failure is None:
            try:
                pool = risk.get('current_equity_usd')
                result = preview_monthly_allocation(
                    report=report, capital=capital, activity=activity, account_id=account,
                    start_ms=start, end_ms=end, strategy_ids=strategies,
                    total_capital=pool, reserve_ratio=cfg['reserve_ratio'],
                    rank_ratios=cfg['rank_ratios'], effective_month=right.strftime('%Y-%m'))
            except Exception as exc:
                failure = 'allocation_evidence_unavailable:' + type(exc).__name__
        if failure is not None:
            result = {'status': 'BLOCKED_DATA', 'allocation': None, 'mode': 'shadow_only',
                      'reasons': [failure]}
        result.update(account_id=account, start_ms=start, end_ms=end, risk=risk,
                      as_of=now.isoformat(), live_activation_eligible=False,
                      activation_blocks=['operator_shadow_approval_required',
                                         'two_holdout_months_unverified',
                                         'profitability_thresholds_unfrozen'])
        if risk['status'] != 'VERIFIED':
            result['activation_blocks'].append('account_risk_unverified_or_budget_breached')
        if live is not None:
            result['classic_live_allocation'] = live
        live_note = '仅生成影子结果，实盘分配保持冻结。'
        if live and live['approved']:
            live_note = ('经典账户自动分配已获审批；' +
                         ('当前风险校验就绪，按月度调度及发布校验执行。' if live['risk_ready']
                          else '当前风险校验未就绪，本轮实盘发布仍受阻。'))
        atomic_report(self.state_dir / 'allocation-shadow-latest.json', result)
        digest = hashlib.sha256(json.dumps(result, sort_keys=True, default=str).encode()).hexdigest()
        atomic_report(self.state_dir / 'reports' / (digest + '.json'), result)
        state = NotificationState(self.state_dir / 'allocation-shadow-notified.json')
        signature = json.dumps([result['status'], result.get('report_id'),
                                result.get('reasons'), result['activation_blocks'], live], sort_keys=True)
        if state.changed(signature):
            delivered = await self.messenger.send_alert(
                '【AI Tuner 自动分配影子核验】',
                f"范围: 主账户 {'经典合约' if self.classic else 'PM'}；窗口: {left.isoformat()} 至 {right.isoformat()}\n"
                f"核验: {result['status']}；主账户风险: {risk['status']}\n"
                f"数据问题: {', '.join(result.get('reasons', [])) or '无'}\n"
                f"研究晋级待办: {', '.join(result['activation_blocks'])}\n"
                + live_note, level='warning')
            if delivered:
                state.mark_delivered(signature, now)
        return result


def register_evidence_jobs(scheduler, jobs):
    from shared.live_portfolio import four_live
    # Offset only auxiliary classic reads. Keep the primary and recovery jobs
    # immediate, with identical intervals and normal exchange throttling.
    base = datetime.now(BEIJING)
    stagger = jobs.classic and four_live()
    if stagger:
        scheduler.add_job(jobs.check_entry_expiry, 'interval', minutes=30, id='entry_expiry',
                          max_instances=1, replace_existing=True, coalesce=True,
                          misfire_grace_time=300, next_run_time=base + timedelta(seconds=30))
    def auxiliary(name,fn):
        if not sampler.external():return fn
        async def queued():
            if name in ('observation','valuation'):
                from shared.work_priority import waiting
                from shared.accounting.risk_memory import pressure
                if (pressure() or waiting('grid') or waiting('notice')
                        or (name=='valuation' and waiting('evidence'))):
                    logging.getLogger(__name__).info('optional observation deferred %s',name)
                    return
            return await fn()
        return jobs.history_gate.scheduled(name,queued)
    if jobs.classic:
        scheduler.add_job(auxiliary('observation',jobs.sample_classic_observation), 'interval', minutes=1,
                          id='classic_observation_shadow', max_instances=1,
                          replace_existing=True, coalesce=True, misfire_grace_time=15,
                          next_run_time=base + timedelta(seconds=15 if stagger else 0))
    for name, callback in (('account_risk', jobs.sample_risk),
                           ('entry_activity', jobs.history_gate.scheduled('entry_activity', jobs.sample_activity))):
        if sampler.external() and name=='account_risk':
            continue
        scheduler.add_job(callback, 'interval', minutes=1, id=name, max_instances=1,
                          replace_existing=True, coalesce=True, misfire_grace_time=30,
                          next_run_time=base+timedelta(seconds=10 if sampler.external() else 0))
    scheduler.add_job(auxiliary("valuation",jobs.sample_equity_valuation), 'interval', minutes=5,
                      id=('classic_equity_valuation' if jobs.classic else 'pm_equity_valuation'), max_instances=1, replace_existing=True,
                      coalesce=True, misfire_grace_time=60, next_run_time=base + timedelta(seconds=50 if stagger else 0))
    scheduler.add_job(auxiliary("recovery",jobs.sample_new_coin_recovery), 'interval', minutes=5,
                      id='new_coin_recovery', max_instances=1, replace_existing=True,
                      coalesce=True, misfire_grace_time=60, next_run_time=base+timedelta(seconds=35 if sampler.external() else 0))
    scheduler.add_job(jobs.history_gate.scheduled('allocation_shadow', jobs.run_allocation_shadow),
                      'cron', hour=10, minute=5,
                      timezone='Asia/Shanghai', id='allocation_shadow', max_instances=1,
                      replace_existing=True, coalesce=True, misfire_grace_time=3600)
