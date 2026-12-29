"""手动压缩 trading.execution_fact_cursor 的经典有效连续区间（一次性运维）。

背景：continuous collector 每轮为每个滑动窗口插入新行，经典有效行无限累积
（生产已达 ~103 万行 / 17 stream），导致归因与 frontier 折叠每轮全量读行、
execution-facts 周期 23s、归因 36s 超时。本脚本复用
scripts.continuous_execution_facts.compact_classic_cursors 的同一份 SQL，
按 (source,account_id,income_type,symbol) 合并连续区间：1,033,656 行 → 17 行，
覆盖区间语义不变（保留每个真实间隔），非经典 / 无效行原样保留。

默认 dry-run：只统计将要合并的 valid 行数 / 区间数并打印，绝不写库；
--apply 才真正提交。连接参数读环境变量 DB_*（与项目其他运维脚本一致）。

用法（在生产服务器 / 容器内，只读副本连接亦可 dry-run）：
    python -m scripts.ops.compact_execution_fact_cursors                 # dry-run
    python -m scripts.ops.compact_execution_fact_cursors --account default --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

# 允许 `python scripts/ops/compact_execution_fact_cursors.py` 直接运行
# （把仓库根加入 sys.path，与 scripts/ 下其他运维脚本一致）。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from scripts.continuous_execution_facts import compact_classic_cursors
from shared.accounting.account_cutover import account_cutover_ms


def _dsn_from_env():
    """按项目既有运维脚本惯例拼装 asyncpg DSN。

    优先级：DATABASE_URL（完整）> 分项 DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD。
    """
    url = os.environ.get('DATABASE_URL', '').strip()
    if url:
        return url
    host = os.environ.get('DB_HOST', 'trading_system-postgres')
    port = os.environ.get('DB_PORT', '5432')
    database = os.environ.get('DB_NAME', 'trading_platform')
    user = os.environ.get('DB_USER', 'trading_user')
    password = os.environ.get('DB_PASSWORD', 'trading_pass')
    return f'postgresql://{user}:{password}@{host}:{port}/{database}'


def _build_pool(dsn):
    """创建独立 asyncpg pool（本脚本一次性使用，结束即关闭）。"""
    import asyncpg
    return asyncpg.create_pool(dsn, min_size=1, max_size=1)


async def run(account_id, apply):
    cutover = account_cutover_ms(account_id)
    pool = _build_pool(_dsn_from_env())
    try:
        # 包一层轻量 db 对象：compact_classic_cursors 只取 db.pool。
        result = await compact_classic_cursors(
            type('OpsDB', (), {'pool': pool})(), account_id,
            cutover_ms=cutover, apply=apply)
    finally:
        await pool.close()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--account', default=os.environ.get('TRADE_ACCOUNT_ID', 'default'),
                        help='账户标识，默认 default')
    parser.add_argument('--apply', action='store_true',
                        help='真正提交合并（默认 dry-run 只预览统计）')
    args = parser.parse_args()
    result = asyncio.run(run(args.account, args.apply))
    result['mode'] = 'apply' if args.apply else 'dry-run'
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
