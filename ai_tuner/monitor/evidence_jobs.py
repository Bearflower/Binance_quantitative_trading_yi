"""AI Tuner evidence collection and shadow review; never activates allocations."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from ai_tuner.allocation.activity_evidence import (
    collect_entry_activity, collect_flat_anchors, read_activity_evidence,
)
from ai_tuner.monitor.trial_risk_evidence import account_initial_margin
from ai_tuner.allocation.capital_evidence import read_capital_evidence
from ai_tuner.allocation.shadow_allocation import preview_monthly_allocation
from ai_tuner.monitor.account_risk import classic_budget_block, collect_account_risk, observe_classic_equity
from ai_tuner.monitor.classic_account_risk import collect_classic_risk, READY, risk_allows_allocation
from shared.accounting.history_tolerance import read_history_acceptance
from ai_tuner.monitor.reduced_trial import BEIJING, NotificationState
from ai_tuner.monitor.risk_incidents import advance, delivered as incident_delivered, HEALTHY
from shared.accounting.pm_equity_bridge import observe_pm_equity
from shared.accounting.account_cutover import account_cutover_ms
from shared.accounting.published_report import read_published_report
from shared.new_coin_recovery_evidence import owned_recovery_reduction_algos, verify_tp1_tail
from shared.condition_orders import classic_owned_algos
from shared.trade_logger import TradeLogger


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
    finally:
        temporary.unlink(missing_ok=True)


# Bound the whole classic observation, not each individual HTTP request.
# Leave time before the next minute tick; cancellation rolls back DB contexts.
CLASSIC_SAMPLE_TIMEOUT_SECONDS = 45.0

class EvidenceJobs:
    def __init__(self, db, pm, wallet, messenger, config, state_dir: Path):
        self.db, self.pm, self.wallet, self.messenger = db, pm, wallet, messenger
        self.classic = getattr(pm, 'use_unified_account', True) is False
        self.config = config
        self.state_dir = Path(state_dir) / 'classic' if self.classic else Path(state_dir)
        self.budget = dict(config['account_risk']['budget'])
        self._classic_policy = None
        if self.budget.get('account_id') != 'default':
            raise ValueError('reviewed budget covers only default PM')

    def latest_risk(self):
        if self.classic and self._classic_policy is None:
            return classic_budget_block(self.budget['account_id'])
        risk = {}
        try:
            risk = json.loads((self.state_dir / 'account-risk-latest.json').read_text())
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
            return {'status': 'SAFETY_REVIEW' if latched else 'BLOCKED_DATA',
                    'known_breach': risk.get('known_breach') if latched else None, 'account_id': self.budget['account_id'],
                    'budget_id': self.budget['budget_id'], 'limit_ratio': '0.05',
                    'max_drawdown_ratio': None, 'current_drawdown_ratio': None,
                    'reasons': ['account_risk_latest_unverified']}

    async def sample_risk(self):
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
            try:
                result = await asyncio.wait_for(self._capture_classic_risk(budget),
                                                timeout=CLASSIC_SAMPLE_TIMEOUT_SECONDS)
            except Exception as exc:
                result = classic_budget_block(budget['account_id'])
                result.update(status='SAFETY_REVIEW' if previous.get('known_breach') else 'BLOCKED_DATA',
                    account_id=budget['account_id'], account_mode='classic', as_of_ms=None,
                    known_breach=previous.get('known_breach'), limit_ratio='0.05',
                    max_drawdown_ratio=previous.get('max_drawdown_ratio'),
                    reasons=['classic_risk_collection_failed:'+type(exc).__name__])
                # Preserve a safe classifier, never signed URLs or raw messages.
                if type(getattr(exc, 'code', None)) is int:
                    result['collection_error_code'] = exc.code
        else:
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
        atomic_report(self.state_dir / 'account-risk-latest.json', summary)
        await self._notify_risk(summary)
        return summary

    async def _capture_classic_risk(self, budget):
        self._classic_policy = await read_history_acceptance(self.db, budget['account_id'])
        attribution = None
        if self._classic_policy is not None:
            from shared.accounting.classic_attribution import reconcile_classic_attribution
            attribution = await reconcile_classic_attribution(self.db, self.pm, acceptance=self._classic_policy)
        return await collect_classic_risk(self.db, self.pm, budget['account_id'], attribution=attribution)

    async def _notify_risk(self, summary):
        """Financial gates consume the immediate snapshot, not this notice state."""
        attribution = summary.get('income_attribution') or {}
        details = sorted({str(r).split(':')[0] for r in attribution.get('pending', [])
                          if isinstance(r, str)})
        rejected = [r for r in attribution.get('pending', []) if isinstance(r, dict)]
        details = sorted(set(details) | {str(r['reason']) for r in rejected if r.get('reason')})
        symbols = sorted({str(r['symbol']) for r in rejected if r.get('symbol')}
                         | ({str(attribution['symbol'])} if attribution.get('symbol') else set()))
        if attribution.get('reason'):
            details = sorted(set(details) | {str(attribution['reason'])})
        signature_parts = [summary['status'], sorted({str(r) if str(r).startswith('classic_risk_collection_failed:') else str(r).split(':')[0]
                           for r in summary.get('reasons', [])})]
        # Keep volatile timestamps/proofs out of the durable delivery identity.
        if details:
            signature_parts.append([details, symbols])
        if type(summary.get('collection_error_code')) is int:
            signature_parts.append(summary['collection_error_code'])
        signature = json.dumps(signature_parts, sort_keys=True)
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
                        last_data_alert_ms=int(datetime.fromisoformat(previous['delivered_at']).timestamp()*1000))
        checkpoint, event = advance(checkpoint, summary, signature, now_ms)
        sent = False
        if event == 'fault':
            detail_text = (f"归因明细: {', '.join(details)}；交易对: {', '.join(symbols) or '未指定'}\n"
                           if details else '')
            followup = ('截止水位后出现新成交，本轮证据待追平；下次采样自动重验，持续阻断需复审。'
                        if details == ['post_cutoff_fill'] else '本轮证据未就绪，持续阻断需复审。')
            api_detail = (f"API 错误码: {summary['collection_error_code']}\n"
                          if 'collection_error_code' in summary else '')
            sent = await self.messenger.send_alert(
                '【AI Tuner 主账户回撤预算】',
                f"账户模式 {'经典合约' if self.classic else 'PM'}，网格另评\n结论: {summary['status']}\n"
                f"最大采样回撤: {summary.get('max_drawdown_ratio')}；预算: {summary.get('limit_ratio')}\n"
                f"证据问题: {', '.join(summary.get('reasons', []))}\n"
                f'{detail_text}{api_detail}{followup}\n'
                '只读考核；本次通知不改变自动分配审批或其他门禁。',
                level='warning' if checkpoint.get('transient') else 'error')
        elif event == 'recovery':
            sent = await self.messenger.send_alert(
                '【AI Tuner 主账户回撤预算恢复】',
                f"结论: {summary['status']}；连续两轮证据正常，此前阻断已解除\n"
                f"最大采样回撤: {summary.get('max_drawdown_ratio')}；预算: {summary.get('limit_ratio')}\n"
                '只读考核；不改变自动分配审批或其他门禁。', level='info')
        if sent:
            checkpoint = incident_delivered(checkpoint, event, signature, now_ms)
            state.mark_delivered(signature, datetime.fromtimestamp(now_ms/1000, BEIJING))
        atomic_report(checkpoint_path, checkpoint)
        if summary['status'] not in HEALTHY or event:
            end = attribution.get('coverage_end_ms')
            health = dict(observed_ms=now_ms, financial_as_of_ms=summary.get('as_of_ms'),
                status=summary['status'], reasons=summary.get('reasons', []),
                attribution_reasons=details, symbols=symbols,
                collection_error_code=summary.get('collection_error_code'),
                coverage_end_ms=end,
                watermark_age_ms=now_ms-end if type(end) is int else None,
                notice_event=event, notice_delivered=bool(sent))
            digest = hashlib.sha256(json.dumps(health, sort_keys=True).encode()).hexdigest()[:12]
            day = datetime.fromtimestamp(now_ms/1000, BEIJING).date().isoformat()
            atomic_report(self.state_dir / 'risk-health' / day / f'{now_ms}-{digest}.json', health)

    async def sample_equity_valuation(self):
        sampled_at = datetime.now(BEIJING)
        try:
            observation = (observe_classic_equity(self.pm) if self.classic else
                           observe_pm_equity(self.pm, self.wallet))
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

    async def sample_activity(self):
        result = await collect_entry_activity(self.db, self.pm, self.budget['account_id'],
                                              max_requests=20)
        try:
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
        if self.classic:
            # Reporting must observe revocation just like the live publisher.
            try:
                self._classic_policy = await read_history_acceptance(self.db, account)
            except Exception:
                self._classic_policy = None
        risk = self.latest_risk()
        live = None
        if self.classic:
            policy = self._classic_policy
            live = dict(approved=bool(policy and policy.automatic_allocation is True),
                        risk_ready=False, approval_revision=policy.revision if policy else None)
            try:
                live['risk_ready'] = risk_allows_allocation(risk, policy, int(time.time()*1000))
            except (ValueError, TypeError, KeyError):
                pass
        try:
            report = await read_published_report(self.db, account, start, end,
                                                 f'monthly:{start}', current=False, include_derived_attribution=True)
            capital = await read_capital_evidence(self.db, account, start, end, strategies)
            activity = await read_activity_evidence(self.db, account, start, end, strategies)
            # Actual signed PM economic equity, never the stale configured 1000 USDT.
            pool = risk.get('current_equity_usd')
            result = preview_monthly_allocation(
                report=report, capital=capital, activity=activity, account_id=account,
                start_ms=start, end_ms=end, strategy_ids=strategies,
                total_capital=pool, reserve_ratio=cfg['reserve_ratio'],
                rank_ratios=cfg['rank_ratios'], effective_month=right.strftime('%Y-%m'))
        except Exception as exc:
            result = {'status': 'BLOCKED_DATA', 'allocation': None, 'mode': 'shadow_only',
                      'reasons': ['allocation_evidence_unavailable:' + type(exc).__name__]}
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
    for name, callback in (('account_risk', jobs.sample_risk),
                           ('entry_activity', jobs.sample_activity)):
        scheduler.add_job(callback, 'interval', minutes=1, id=name, max_instances=1,
                          replace_existing=True, coalesce=True, misfire_grace_time=30,
                          next_run_time=datetime.now(BEIJING))
    scheduler.add_job(jobs.sample_equity_valuation, 'interval', minutes=5,
                      id=('classic_equity_valuation' if jobs.classic else 'pm_equity_valuation'), max_instances=1, replace_existing=True,
                      coalesce=True, misfire_grace_time=60, next_run_time=datetime.now(BEIJING))
    scheduler.add_job(jobs.sample_new_coin_recovery, 'interval', minutes=5,
                      id='new_coin_recovery', max_instances=1, replace_existing=True,
                      coalesce=True, misfire_grace_time=60, next_run_time=datetime.now(BEIJING))
    scheduler.add_job(jobs.run_allocation_shadow, 'cron', hour=10, minute=5,
                      timezone='Asia/Shanghai', id='allocation_shadow', max_instances=1,
                      replace_existing=True, coalesce=True, misfire_grace_time=3600)
