"""本地回放 Classic 影子候选。输入须独立审定，摘要只用于核对内容。"""
import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ai_tuner.monitor.classic_income_windows import (
    _binding, _canonical, _digest, _sync_directory, read_contiguous_income,
)
from ai_tuner.monitor.classic_observation_evaluator import evaluate_classic_observation
from scripts.risk_evidence_observation_report import _valid as valid_observation

MAX_ANCHOR_BYTES = 64 * 1024
MAX_BUNDLE_BYTES = 8 * 1024 * 1024
MAX_STEPS = 64
MAX_WINDOWS = 32
MAX_ROWS = 5_000


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _unique(pairs):
    parsed = dict(pairs)
    _require(len(parsed) == len(pairs), 'duplicate_json_key')
    return parsed


def _read(path, limit):
    _require(path.is_file(), 'file_required')
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    _require(len(data) <= limit, 'input_too_large')
    # 后续规范编码同时拒绝 NaN、Infinity 和溢出的浮点数。
    return json.loads(data.decode('utf-8'), object_pairs_hook=_unique)


def _check_prior(prior, policy):
    """每次连接均核对外部固定政策，禁止用缺省值重置已知历史。"""
    _require(isinstance(prior, dict) and isinstance(policy, dict)
             and {'known_breach', 'unresolved_sampling_gaps', 'policy_revision',
                  'policy_receipt_sha256', 'evaluation_id'} <= prior.keys()
             and prior['financial_evidence_verified'] is True
             and prior['evaluation_id'] == _digest({k: v for k, v in prior.items() if k != 'evaluation_id'}),
             'prior_invalid')
    _require(type(prior['policy_revision']) is int and type(policy['revision']) is int
             and prior['policy_revision'] == policy['revision']
             and prior['policy_receipt_sha256'] == policy['receipt_sha256']
             and prior['account_id'] == policy['account_id']
             and prior['uid_sha256'] == policy['uid_sha256']
             and type(prior['baseline_time_ms']) is int
             and prior['baseline_time_ms'] == policy['baseline_time_ms']
             and Decimal(str(prior['baseline_equity_usdt'])) == Decimal(str(policy['baseline_equity_usdt']))
             and type(prior['processed_through_ms']) is int, 'prior_binding_invalid')


def _stage(root, policy, windows, now_ms):
    """只把这批原始回执放进临时私有目录，避免扫描或改动实际采集目录。"""
    binding = _binding(policy['account_id'], policy['uid_sha256'])
    directory = root / 'classic-income-windows' / _digest(binding)
    directory.mkdir(parents=True)
    count = 0
    for record in windows:
        rows = record['raw_rows']
        _require(isinstance(rows, list), 'income_rows_invalid')
        count += len(rows)
        _require(count <= MAX_ROWS and type(record['observed_at_ms']) is int
                 and record['observed_at_ms'] <= now_ms, 'income_batch_invalid')
        # 路径只使用重算的摘要。原 window_id 及原绑定由窗口读取器逐项核对。
        key = _digest({k: v for k, v in record.items() if k != 'window_id'})
        with (directory / (key + '.json')).open('xb') as stream:
            stream.write(_canonical(record))


def _income(root, prior, latest):
    previous = prior['processed_through_ms']
    # 原读取器两端均闭，评估器左开右闭。前序终点的事件不能再计。
    proof = read_contiguous_income(root, account_id=prior['account_id'], uid_sha256=prior['uid_sha256'],
                                   start_ms=previous + 1, end_ms=latest)
    evidence = dict(account_id=prior['account_id'], uid_sha256=prior['uid_sha256'],
                    source=proof['binding']['source'], complete=proof['native_coverage_complete'],
                    filtered=False, start_exclusive_ms=previous, end_inclusive_ms=latest,
                    window_ids=proof['window_ids'], events=proof['raw_rows'])
    evidence['evidence_sha256'] = _digest(evidence)
    return evidence


def _failure(reason, now_ms):
    return dict(status='PENDING_VERIFICATION', candidate_only=True, state=None,
                current_eligible=False, observation_fresh=False, evaluated_at_ms=now_ms,
                reasons=[reason])


def _step(root, item, prior, policy, now_ms, seen):
    raw, attribution = item['raw'], item.get('attribution')
    step = dict(sample_id=raw.get('sample_id'), predecessor_id=prior['evaluation_id'],
                attribution_sha256=_digest(attribution), income_window=None)
    # 复用采样报告的全量校验，包括复算 v2 双时钟区间，禁止补造旧观测时钟。
    if raw.get('schema_version') != 2 or not valid_observation(raw) or raw['observed_at_ms'] > now_ms:
        step['result'] = _failure('observation_invalid_or_future', now_ms)
        return step
    latest = raw['observed_at_ms'] + raw['clock_bounds']['offset_upper_ms']
    if latest <= prior['processed_through_ms']:
        step['result'] = _failure('observation_out_of_order', now_ms)
        return step
    try:
        income = _income(root, prior, latest)
    except ValueError as exc:
        step['result'] = _failure(str(exc), now_ms)
        return step
    step['income_window'] = income
    # 单次读取只检查相交窗口，故还要跨整个输入序列去重。零金额也占用交易标识。
    for row in income['events']:
        key = row['incomeType'], str(row['tranId'])
        if key in seen:
            step['result'] = _failure('cross_window_income_duplicate', now_ms)
            return step
        seen.add(key)
    # 缺字段不是零待处理。财务有后继时继续，保留本条归因缺失原因。
    # 旧归因回执没有独立生成时刻，至少检查水位；若提供生成时刻则不得早于水位。
    if (not isinstance(attribution, dict) or attribution.get('pending') != []
            or attribution.get('rejected') != [] or type(attribution.get('coverage_end_ms')) is not int
            or type(attribution.get('observed_at_ms', now_ms)) is not int
            or not attribution['coverage_end_ms'] <= attribution.get('observed_at_ms', now_ms) <= now_ms):
        attribution = None
    step['result'] = evaluate_classic_observation(raw, income, prior, policy, now_ms=now_ms,
                                                   attribution=attribution)
    return step


def replay(anchor, bundle, *, now_ms):
    """按输入顺序回放，不排序、不跳过失败样本、不从最新状态续跑。"""
    _require(type(now_ms) is int and now_ms > 0, 'evaluation_time_invalid')
    for data, fields, limit in (
        (anchor, {'schema_version', 'policy', 'prior'}, MAX_ANCHOR_BYTES),
        (bundle, {'schema_version', 'observations', 'income_windows'}, MAX_BUNDLE_BYTES),
    ):
        _require(isinstance(data, dict) and set(data) == fields
                 and type(data['schema_version']) is int and data['schema_version'] == 1
                 and len(_canonical(data)) <= limit, 'input_invalid')
    policy, prior = anchor['policy'], anchor['prior']
    observations, windows = bundle['observations'], bundle['income_windows']
    _require(isinstance(observations, list) and 1 <= len(observations) <= MAX_STEPS
             and isinstance(windows, list) and len(windows) <= MAX_WINDOWS, 'batch_invalid')
    _check_prior(prior, policy)
    steps, seen = [], set()
    with tempfile.TemporaryDirectory(prefix='classic-replay-') as tmp:
        root = Path(tmp)
        _stage(root, policy, windows, now_ms)
        for item in observations:
            _require(isinstance(item, dict) and {'raw'} <= item.keys() <= {'raw', 'attribution'}
                     and isinstance(item['raw'], dict), 'observation_input_invalid')
            step = _step(root, item, prior, policy, now_ms, seen)
            steps.append(step)
            successor = step['result']['state']
            if successor is None:
                break
            _check_prior(successor, policy)
            _require(successor['predecessor_id'] == prior['evaluation_id'], 'chain_link_invalid')
            prior = successor
    report = dict(schema_version=1, candidate_only=True, shadow_only=True, production_verified=False,
                  now_ms=now_ms, anchor_sha256=_digest(anchor), bundle_sha256=_digest(bundle),
                  initial_evaluation_id=anchor['prior']['evaluation_id'],
                  policy_revision=policy['revision'], policy_receipt_sha256=policy['receipt_sha256'],
                  input_count=len(observations), steps=steps,
                  chain_complete=steps[-1]['result']['state'] is not None)
    report['replay_id'] = _digest(report)
    return report


def _publish(output, report):
    """仅发布隔离的整份候选报告。同名内容冲突须人工检查，不覆盖。"""
    directory = output / 'classic-candidate-replays'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _require(not directory.is_symlink(), 'output_is_symlink')
    target = directory / (report['replay_id'] + '.json')
    encoded = _canonical(report)
    with tempfile.NamedTemporaryFile(dir=directory, prefix='.pending-') as pending:
        pending.write(encoded)
        pending.flush()
        os.fsync(pending.fileno())
        try:
            os.link(pending.name, target)
        except FileExistsError:
            _require(not target.is_symlink() and target.is_file(), 'output_conflict')
            with target.open('rb') as current:
                _require(current.read(len(encoded) + 1) == encoded, 'output_conflict')
        _sync_directory(directory)
        _sync_directory(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--anchor', type=Path, required=True, help='外部审定的政策和财务起点')
    parser.add_argument('--bundle', type=Path, required=True, help='有序观察、归因和全类型收益窗口')
    parser.add_argument('--now-ms', type=int, required=True, help='固定的评估时间，Unix 毫秒')
    parser.add_argument('--output-dir', type=Path, required=True, help='隔离的本地输出目录')
    args = parser.parse_args(argv)
    try:
        report = replay(_read(args.anchor, MAX_ANCHOR_BYTES), _read(args.bundle, MAX_BUNDLE_BYTES),
                        now_ms=args.now_ms)
        _publish(args.output_dir, report)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError, RecursionError):
        print('本地候选回放失败，请核对输入、起点及输出冲突。', file=sys.stderr)
        return 2
    status = '已走完整条财务链' if report['chain_complete'] else '无后继，回放已停止'
    print(f"仅供离线核对，{status}，已处理 {len(report['steps'])}/{report['input_count']} 条，"
          f"报告编号 {report['replay_id']}")
    return 0 if report['chain_complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
