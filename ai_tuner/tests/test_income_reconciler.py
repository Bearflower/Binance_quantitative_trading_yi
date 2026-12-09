"""
统一 PnL 校准器（IncomeReconciler）单元测试

覆盖用例：
- 时区换算正确性：
  * _to_beijing_naive(0) 返回 1970-01-01 08:00:00（北京时间，无时区）
  * _record_utc_ms 与 _to_beijing_naive 往返一致（北京 naive 时间转回 UTC 毫秒 == 原值）
- 收入记录去重（_dedupe_income）：相同 (symbol, time, income) 只保留一条；不同 symbol 保留
- 出口单判定（_is_exit_order）：STOP/STOP_MARKET/TAKE_PROFIT/TAKE_PROFIT_MARKET 为 True，
  LIMIT/MARKET/PNL_SUMMARY 为 False
- 最佳匹配（_find_best_match）：
  * 窗口内选时间差最小者
  * 出口单获得优先级加成（diff 减去 exit_priority_bonus_ms）
  * 超出 match_window_ms 的不匹配
- run_once 主流程（mock db_manager 和 binance_client）：
  * enabled=False 时直接返回不调用 API
  * 有 income 有 pending 时成功回写并更新进度
  * income 为空时仅更新进度不报错
  * Binance API 抛异常时被捕获，任务不崩溃（记录日志）
- _fetch_pending_records 的 SQL 组装：excluded_strategies 为空/非空两种情况下
  调用 db.fetch_all 的参数正确（验证 NOT IN 占位符生成）

说明：所有用例均使用 mock，不连接真实数据库与 Binance API。
"""

import sys
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, ".")

from ai_tuner.reconciler.income_reconciler import IncomeReconciler, _record_utc_ms, _to_beijing_naive


@pytest.fixture
def base_config():
    """基础配置：使用被测代码的默认参数兜底"""
    return {"reconciler": {}}


@pytest.fixture
def mock_db():
    """创建数据库管理器 mock（所有方法均为 AsyncMock）"""
    db = MagicMock()
    db.execute_ddl = AsyncMock()
    db.execute = AsyncMock()
    db.execute_transaction = AsyncMock(return_value=True)
    db.fetch_one = AsyncMock(return_value=None)
    db.fetch_all = AsyncMock(return_value=[])
    return db


@pytest.fixture
def mock_binance():
    """创建 Binance 客户端 mock（get_income_history 为 AsyncMock）"""
    client = MagicMock()
    client.get_income_history = AsyncMock(return_value=[])
    return client


@pytest.fixture
def reconciler(mock_db, mock_binance, base_config):
    """创建被测对象实例"""
    return IncomeReconciler(mock_db, mock_binance, base_config)


# ============================================================
# 测试 1：时区换算正确性
# ============================================================


class TestTimezone:
    """测试时间换算工具函数"""

    def test_to_beijing_naive_epoch(self):
        """_to_beijing_naive(0) 应返回 1970-01-01 08:00:00（北京时间，无时区）"""
        result = _to_beijing_naive(0)
        assert result == datetime(1970, 1, 1, 8, 0, 0)
        # 必须是无时区（naive）时间，与 trade_records.executed_at 一致
        assert result.tzinfo is None

    def test_record_utc_ms_roundtrip(self):
        """北京 naive 时间转回 UTC 毫秒应等于原值（整秒毫秒值精确往返）"""
        for ms in (1609459200000, 1700000000000, 1755000000000):
            bj_naive = _to_beijing_naive(ms)
            assert _record_utc_ms(bj_naive) == ms

    def test_record_utc_ms_non_datetime_returns_zero(self):
        """非 datetime 输入应返回 0"""
        assert _record_utc_ms(None) == 0
        assert _record_utc_ms("2023-11-15") == 0
        assert _record_utc_ms(1700000000000) == 0


# ============================================================
# 测试 2：收入记录去重
# ============================================================


class TestDedupeIncome:
    """测试 _dedupe_income 收入记录去重"""

    def test_same_symbol_time_income_deduped(self, reconciler):
        """相同 (symbol, time, income) 的重复记录只保留第一条"""
        records = [
            {"symbol": "BTCUSDT", "time": 1700000000000, "income": "1.5"},
            {"symbol": "BTCUSDT", "time": 1700000000000, "income": "1.5"},
            {"symbol": "BTCUSDT", "time": 1700000000000, "income": "1.5"},
        ]
        result = reconciler._dedupe_income(records)
        assert len(result) == 1
        assert result[0]["income"] == "1.5"

    def test_different_symbol_kept(self, reconciler):
        """不同 symbol 的记录应全部保留"""
        records = [
            {"symbol": "BTCUSDT", "time": 1700000000000, "income": "1.5"},
            {"symbol": "ETHUSDT", "time": 1700000000000, "income": "1.5"},
        ]
        result = reconciler._dedupe_income(records)
        assert len(result) == 2

    def test_same_symbol_different_time_kept(self, reconciler):
        """相同 symbol 但 time 不同的记录应保留"""
        records = [
            {"symbol": "BTCUSDT", "time": 1700000000000, "income": "1.5"},
            {"symbol": "BTCUSDT", "time": 1700000000001, "income": "1.5"},
        ]
        result = reconciler._dedupe_income(records)
        assert len(result) == 2

    def test_distinct_tran_ids_at_same_time_and_amount_kept(self, reconciler):
        rows = [
            {"tranId": 101, "tradeId": 1, "symbol": "PFEUSDT", "time": 1, "income": "-1"},
            {"tranId": 102, "tradeId": 2, "symbol": "PFEUSDT", "time": 1, "income": "-1"},
        ]
        assert reconciler._dedupe_income(rows) == rows


def exact_fact_rows(sql, *args):
    if "FROM trading.execution_fact_income" in sql:
        trade_id = 58293 if args[1] == 1 else 58294
        return [{"symbol": "PFEUSDT", "account_id": "pm", "trade_id": trade_id,
                 "income": Decimal("-1.53967682" if trade_id == 58293 else "-0.18982317")}]
    if "FROM trading.execution_fact_fill WHERE account_id = $1" in sql and "trade_id = $3" in sql:
        trade_id = args[2]
        return [{"account_id": "pm", "order_id": 678821, "side": "BUY",
                 "realized_pnl": Decimal("-1.53967682" if trade_id == 58293 else "-0.18982317")}]
    if "FROM trading.execution_fact_fill" in sql and "order_id = $3" in sql:
        return [{"realized_pnl": Decimal("-1.53967682")},
                {"realized_pnl": Decimal("-0.18982317")}]
    if "FROM trading.trade_records" in sql and args[1] == "678821":
        return [{"id": 4672, "account_id": "pm", "order_id": "678821",
                 "side": "BUY", "realized_pnl": Decimal("-1.53967682"), "pnl_source": None}]
    return []


# ============================================================
# 测试 3：出口单判定
# ============================================================


class TestIsExitOrder:
    """测试 _is_exit_order 出口单判定"""

    def test_exit_order_types_true(self):
        """STOP/STOP_MARKET/TAKE_PROFIT/TAKE_PROFIT_MARKET 应判定为出口单"""
        for order_type in ("STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET"):
            assert IncomeReconciler._is_exit_order(order_type) is True

    def test_non_exit_order_types_false(self):
        """LIMIT/MARKET/PNL_SUMMARY 不应判定为出口单"""
        for order_type in ("LIMIT", "MARKET", "PNL_SUMMARY"):
            assert IncomeReconciler._is_exit_order(order_type) is False

    def test_case_insensitive_and_empty(self):
        """大小写不敏感；None/空串返回 False"""
        assert IncomeReconciler._is_exit_order("stop") is True
        assert IncomeReconciler._is_exit_order("Take_Profit_Market") is True
        assert IncomeReconciler._is_exit_order(None) is False
        assert IncomeReconciler._is_exit_order("") is False


# ============================================================
# 测试 4：最佳匹配（_find_best_match）
# ============================================================


class TestFindBestMatch:
    """测试 _find_best_match 匹配算法"""

    @pytest.fixture
    def small_window_reconciler(self, mock_db, mock_binance):
        """使用小窗口参数（10 秒窗口、1 秒出口加成），便于构造匹配场景"""
        config = {
            "reconciler": {
                "match_window_ms": 10000,
                "exit_priority_bonus_ms": 1000,
            }
        }
        return IncomeReconciler(mock_db, mock_binance, config)

    def test_picks_smallest_diff(self, small_window_reconciler):
        """窗口内应选择时间差最小者"""
        inc_time = 1700000000000  # 对应北京时间 2023-11-15 06:13:20
        candidates = [
            # 与收入时间完全对齐，diff=0
            {"id": 1, "order_type": "LIMIT", "executed_at": datetime(2023, 11, 15, 6, 13, 20)},
            # 落后 5 秒，diff=5000
            {"id": 2, "order_type": "LIMIT", "executed_at": datetime(2023, 11, 15, 6, 13, 25)},
        ]
        match = small_window_reconciler._find_best_match(candidates, inc_time)
        assert match["id"] == 1

    def test_exit_order_priority_bonus(self, small_window_reconciler):
        """出口单应获得优先级加成（diff 减去 bonus 后反超普通单）"""
        inc_time = 1700000000000
        candidates = [
            # LIMIT 单，diff=2000，无加成
            {"id": 1, "order_type": "LIMIT", "executed_at": datetime(2023, 11, 15, 6, 13, 22)},
            # STOP 单，diff=2500，加成后 2500-1000=1500，应反超 id1
            {"id": 2, "order_type": "STOP", "executed_at": datetime(2023, 11, 15, 6, 13, 22, 500000)},
        ]
        match = small_window_reconciler._find_best_match(candidates, inc_time)
        assert match["id"] == 2

    def test_outside_window_no_match(self, small_window_reconciler):
        """diff 达到 match_window_ms（10 秒）时不应匹配"""
        inc_time = 1700000000000
        candidates = [
            # 恰好落后 10 秒，diff=10000 >= 窗口
            {"id": 1, "order_type": "LIMIT", "executed_at": datetime(2023, 11, 15, 6, 13, 30)},
        ]
        match = small_window_reconciler._find_best_match(candidates, inc_time)
        assert match is None

    def test_within_window_matches(self, small_window_reconciler):
        """diff 小于 match_window_ms 时应匹配"""
        inc_time = 1700000000000
        candidates = [
            # 落后 9.99 秒，diff=9990 < 10000
            {"id": 1, "order_type": "LIMIT", "executed_at": datetime(2023, 11, 15, 6, 13, 29, 990000)},
        ]
        match = small_window_reconciler._find_best_match(candidates, inc_time)
        assert match["id"] == 1


# ============================================================
# 测试 5：run_once 主流程
# ============================================================


class TestRunOnce:
    """测试 run_once 主流程（mock db_manager 与 binance_client）"""

    @pytest.mark.asyncio
    async def test_disabled_skips_api(self, mock_db, mock_binance):
        """enabled=False 时直接返回，不调用 Binance API 与数据库"""
        rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {"enabled": False}})
        await rec.run_once()
        mock_binance.get_income_history.assert_not_awaited()
        mock_db.execute_ddl.assert_not_awaited()
        mock_db.execute.assert_not_awaited()
        mock_db.fetch_one.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_full_flow_writes_back_and_updates_progress(self, mock_db, mock_binance, base_config):
        """两笔成交只归属真实订单，已取消订单不接收收入。"""
        rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {"account_id": "pm"}})
        fixed_now = 1700000000000
        mock_binance.get_income_history.return_value = [
            {"tranId": 1, "tradeId": 58293, "symbol": "PFEUSDT", "time": fixed_now,
             "income": "-1.53967682"},
            {"tranId": 2, "tradeId": 58294, "symbol": "PFEUSDT", "time": fixed_now,
             "income": "-0.18982317"},
        ]
        mock_db.fetch_one.return_value = {"last_reconciled_ts": 0}
        mock_db.fetch_all.side_effect = exact_fact_rows
        with patch.object(rec, "_update_reconciled_ts", new=AsyncMock()) as mock_update:
            with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=fixed_now):
                await rec.run_once()

        # 有盈亏回写时，进度必须同批事务提交，不能在事务后单独更新。
        mock_update.assert_not_awaited()
        queries = mock_db.execute_transaction.await_args.args[0]
        assert len(queries) == 2
        assert "UPDATE trading.trade_records SET realized_pnl" in queries[0][0]
        assert queries[0][1][:4] == (Decimal("-1.72949999"), 4672, "678821", "pm")
        assert queries[0][1][4].lower is None and queries[0][1][4].upper is None
        assert queries[0][1][5] == "PFEUSDT"
        assert "last_reconciled_ts" in queries[1][0]
        assert queries[1][1] == (fixed_now, "pm")

    @pytest.mark.asyncio
    async def test_no_income_updates_progress_only(self, mock_db, mock_binance, base_config):
        """income 为空时仅更新进度，不报错"""
        rec = IncomeReconciler(mock_db, mock_binance, base_config)
        mock_binance.get_income_history.return_value = []  # 无收入记录
        mock_db.fetch_one.return_value = {"last_reconciled_ts": 0}
        with patch.object(rec, "_update_reconciled_ts", new=AsyncMock()) as mock_update:
            with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=1700000000000):
                await rec.run_once()

        # 进度被更新，且不发起待校准查询（fetch_all 未被调用）
        mock_update.assert_awaited_once()
        mock_db.fetch_all.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_pending_updates_progress_only(self, mock_db, mock_binance, base_config):
        """有 income 但无精确订单记录时，不推进游标。"""
        rec = IncomeReconciler(mock_db, mock_binance, base_config)
        mock_binance.get_income_history.return_value = [
            {"symbol": "BTCUSDT", "tradeId": 123, "time": 1700000000000, "income": "1.0"},
        ]
        mock_db.fetch_one.return_value = {"last_reconciled_ts": 0}
        mock_db.fetch_all.return_value = []  # 无待校准记录
        with patch.object(rec, "_update_reconciled_ts", new=AsyncMock()) as mock_update:
            with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=1700000000000):
                await rec.run_once()

        mock_update.assert_not_awaited()
        mock_db.execute_transaction.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_full_income_page_keeps_cursor(self, mock_db, mock_binance):
        rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {"batch_size": 2}})
        mock_db.fetch_one.return_value = {"last_reconciled_ts": 0}
        mock_binance.get_income_history.return_value = [
            {"tranId": 1, "time": 1700000000000},
            {"tranId": 2, "time": 1700000000000},
        ]
        with patch.object(rec, "_update_reconciled_ts", new=AsyncMock()) as update:
            with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=1700000001000):
                await rec.run_once()
        mock_db.execute_transaction.assert_not_awaited()
        update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_full_income_page_splits_window_and_preserves_same_time_events(self, mock_db, mock_binance):
        rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {"batch_size": 2}})
        rows = [
            {"tranId": 11, "symbol": "PFEUSDT", "time": 100, "income": "-1"},
            {"tranId": 12, "symbol": "PFEUSDT", "time": 104, "income": "-1"},
        ]

        async def fetch(*, start_time, end_time, **_):
            return [r for r in rows if start_time <= r["time"] <= end_time]

        mock_binance.get_income_history.side_effect = fetch
        assert await rec._fetch_income_records(99, 106) == rows

    @pytest.mark.asyncio
    async def test_account_mismatch_keeps_cursor(self, mock_db, mock_binance):
        rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {}})
        mock_db.fetch_one.return_value = {"last_reconciled_ts": 0}
        mock_binance.get_income_history.return_value = [
            {"tranId": 1, "tradeId": 58293, "symbol": "PFEUSDT",
             "time": 1700000000000, "income": "-1.53967682"},
        ]

        def wrong_account(sql, *args):
            if "FROM trading.trade_records" in sql:
                return []
            return exact_fact_rows(sql, *args)

        mock_db.fetch_all.side_effect = wrong_account
        with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=1700000001000):
            await rec.run_once()
        mock_db.execute_transaction.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_binance_api_exception_caught(self, mock_db, mock_binance, base_config):
        """Binance API 抛异常时任务记录失败，不能推进校准进度。"""
        rec = IncomeReconciler(mock_db, mock_binance, base_config)
        # get_income_history 抛出运行时异常
        mock_binance.get_income_history = AsyncMock(side_effect=RuntimeError("Binance 接口超时"))
        mock_db.fetch_one.return_value = {"last_reconciled_ts": 0}
        with patch.object(rec, "_update_reconciled_ts", new=AsyncMock()) as mock_update:
            with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=1700000000000):
                with patch("ai_tuner.reconciler.income_reconciler.logger", new=MagicMock()) as mock_logger:
                    await rec.run_once()  # 不应抛异常

        mock_logger.error.assert_called()
        mock_update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resume_from_saved_cursor_after_long_api_outage(self, mock_db, mock_binance, base_config):
        """已有游标时即使超过默认回看天数，也必须从未完成的游标重试。"""
        rec = IncomeReconciler(mock_db, mock_binance, base_config)
        now_ms = 1700000000000
        last_ts = now_ms - 30 * 24 * 3600 * 1000
        mock_db.fetch_one.return_value = {"last_reconciled_ts": last_ts}

        with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=now_ms):
            await rec.run_once()

        assert mock_binance.get_income_history.await_args_list[0].kwargs["start_time"] == last_ts - rec.fact_wait_minutes * 60_000

    @pytest.mark.asyncio
    async def test_writeback_failure_does_not_advance_cursor(self, mock_db, mock_binance, base_config):
        """匹配到收入后，DB 回写失败不能把该窗口标成已校准。"""
        rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {"account_id": "pm"}})
        now_ms = 1700000000000
        mock_db.fetch_one.return_value = {"last_reconciled_ts": 0}
        mock_db.fetch_all.side_effect = exact_fact_rows
        mock_db.execute_transaction.side_effect = RuntimeError("database write failed")
        mock_binance.get_income_history.return_value = [
            {"tranId": 1, "tradeId": 58293, "symbol": "PFEUSDT", "time": now_ms,
             "income": "-1.53967682"},
        ]

        with patch.object(rec, "_ensure_state_table", new=AsyncMock()):
            with patch.object(rec, "_update_reconciled_ts", new=AsyncMock()) as mock_update:
                with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=now_ms):
                    await rec.run_once()

        mock_update.assert_not_awaited()
        mock_db.execute_transaction.assert_awaited()

    @pytest.mark.asyncio
    async def test_two_income_matches_retry_as_one_atomic_batch(self, mock_db, mock_binance, base_config):
        """第二笔更新失败后整批回滚；重试仍以两笔原收入与原成交匹配。"""
        rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {"account_id": "pm"}})
        now_ms = 1700000000000
        mock_db.fetch_one.return_value = {"last_reconciled_ts": 0}
        mock_db.fetch_all.side_effect = exact_fact_rows
        mock_binance.get_income_history.return_value = [
            {"tranId": 1, "tradeId": 58293, "symbol": "PFEUSDT", "time": now_ms,
             "income": "-1.53967682"},
            {"tranId": 2, "tradeId": 58294, "symbol": "PFEUSDT", "time": now_ms,
             "income": "-0.18982317"},
        ]
        mock_db.execute_transaction.side_effect = [RuntimeError("second update failed"), True]

        with patch.object(rec, "_ensure_state_table", new=AsyncMock()):
            with patch.object(rec, "_update_reconciled_ts", new=AsyncMock()) as mock_update:
                with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=now_ms + 1000):
                    await rec.run_once()
                    mock_update.assert_not_awaited()
                    await rec.run_once()

        mock_update.assert_not_awaited()
        assert mock_db.execute_transaction.await_count == 2
        first = mock_db.execute_transaction.await_args_list[0].args[0]
        second = mock_db.execute_transaction.await_args_list[1].args[0]
        assert first == second
        assert [item[1][1] for item in second[:-1]] == [4672]
        assert "last_reconciled_ts" in second[-1][0]

    @pytest.mark.asyncio
    async def test_top_level_exception_caught(self, mock_db, mock_binance, base_config):
        """内部方法抛出异常时被 run_once 顶层 except 捕获，任务不崩溃（记录错误日志）"""
        rec = IncomeReconciler(mock_db, mock_binance, base_config)
        # 建表阶段抛异常，触发顶层 except
        mock_db.execute_ddl = AsyncMock(side_effect=RuntimeError("建表失败"))
        with patch("ai_tuner.reconciler.income_reconciler.logger", new=MagicMock()) as mock_logger:
            await rec.run_once()  # 不应抛异常

        mock_logger.error.assert_called()


# ============================================================
# 测试 6：_fetch_pending_records SQL 组装
# ============================================================


class TestFetchPendingRecords:
    """测试 _fetch_pending_records 的 SQL 组装与查询参数"""

    @pytest.mark.asyncio
    async def test_sql_without_excluded_strategies(self, mock_db, mock_binance):
        """excluded_strategies 为空时不生成 NOT IN 子句，仅 2 个查询参数"""
        config = {"reconciler": {"match_window_ms": 60000}}
        rec = IncomeReconciler(mock_db, mock_binance, config)
        start_ms, end_ms = 1700000000000, 1700000060000
        await rec._fetch_pending_records(start_ms, end_ms)

        call = mock_db.fetch_all.await_args
        sql, bj_start, bj_end = call.args
        # 不包含 NOT IN 子句，且查询条件完整
        assert "NOT IN" not in sql
        assert "order_id IS NOT NULL" in sql
        # 北京时间窗口换算正确（start 前移 / end 后移各一个 match_window_ms）
        assert bj_start == _to_beijing_naive(start_ms - 60000)
        assert bj_end == _to_beijing_naive(end_ms + 60000)

    @pytest.mark.asyncio
    async def test_sql_with_excluded_strategies(self, mock_db, mock_binance):
        """excluded_strategies 非空时生成 NOT IN 占位符并追加策略参数"""
        config = {
            "reconciler": {
                "match_window_ms": 60000,
                "excluded_strategies": ["网格交易策略", "高频策略"],
            }
        }
        rec = IncomeReconciler(mock_db, mock_binance, config)
        start_ms, end_ms = 1700000000000, 1700000060000
        await rec._fetch_pending_records(start_ms, end_ms)

        call = mock_db.fetch_all.await_args
        sql = call.args[0]
        # 占位符从 $3 开始（前两个参数是时间窗口），数量与策略数一致
        assert "AND strategy NOT IN ($3, $4)" in sql
        # 参数顺序：bj_start, bj_end, 各策略名
        assert call.args[1] == _to_beijing_naive(start_ms - 60000)
        assert call.args[2] == _to_beijing_naive(end_ms + 60000)
        assert call.args[3] == "网格交易策略"
        assert call.args[4] == "高频策略"


@pytest.mark.asyncio
async def test_unowned_income_does_not_discard_verified_updates(mock_db, mock_binance):
    rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {"account_id": "pm"}})
    def rows(sql, *args):
        if "trade_records" in sql and args[0] == "OTHER":
            return []
        result = exact_fact_rows(sql, *args)
        if "execution_fact_income" in sql and args[1] == 3:
            result[0].update(symbol="OTHER", trade_id=58293, income=Decimal("-1.53967682"))
        return result
    mock_db.fetch_all.side_effect = rows
    inc = dict(tranId=1, tradeId=58293, symbol="PFEUSDT", time=1000, income="-1.53967682")
    with pytest.raises(ValueError, match="保留游标"):
        await rec._match_and_update([dict(inc, symbol="OTHER", tranId=3), inc], completed_through=2000)
    updates = mock_db.execute_transaction.await_args.args[0]
    assert len(updates) == 1 and "UPDATE trading.trade_records" in updates[0][0]
    assert any("_gaps" in call.args[0] and "INSERT" in call.args[0] for call in mock_db.execute.await_args_list)


@pytest.mark.asyncio
async def test_resolved_gap_is_removed_in_same_transaction_as_update(mock_db, mock_binance):
    rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {"account_id": "pm"}})
    def rows(sql, *args):
        result = exact_fact_rows(sql, *args)
        if "FROM trading.trade_records" in sql:
            result[0]["had_gap"] = True
        return result
    mock_db.fetch_all.side_effect = rows
    inc = dict(tranId=1, tradeId=58293, symbol="PFEUSDT", time=1000, income="-1.53967682")
    await rec._match_and_update([inc], completed_through=2000)
    update, clear, progress = mock_db.execute_transaction.await_args.args[0]
    assert "UPDATE trading.trade_records" in update[0]
    assert "DELETE FROM" in clear[0] and clear[1] == ("pm", "PFEUSDT", 58293)
    assert progress[1] == (2000, "pm")
    mock_db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_later_fill_holds_order_total_until_replay(mock_db, mock_binance):
    from ai_tuner.reconciler.income_reconciler import ExecutionFactsPending

    rec = IncomeReconciler(mock_db, mock_binance, {"reconciler": {"account_id": "pm"}})
    second_fill_arrived = False

    def rows(sql, *args):
        result = exact_fact_rows(sql, *args)
        if "execution_fact_fill" in sql and not second_fill_arrived:
            if "trade_id = $3" in sql and args[2] == 58294:
                return []
            if "order_id = $3" in sql:
                return result[:1]
        return result

    mock_db.fetch_all.side_effect = rows
    first = dict(tranId=1, tradeId=58293, symbol="PFEUSDT", time=1000, income="-1.53967682")
    second = dict(first, tranId=2, tradeId=58294, income="-0.18982317")
    with patch("ai_tuner.reconciler.income_reconciler._utc_now_ms", return_value=2000):
        with pytest.raises(ExecutionFactsPending):
            await rec._match_and_update([first, second], completed_through=2000)
        mock_db.execute_transaction.assert_not_awaited()
        second_fill_arrived = True
        assert await rec._match_and_update([first, second], completed_through=2000) == (
            1, Decimal("-1.72949999"),
        )
    update, progress = mock_db.execute_transaction.await_args.args[0]
    assert update[1][0] == Decimal("-1.72949999")
    assert progress[1] == (2000, "pm")


# ============================================================
# no_owner_grace_minutes 校验与默认值
# ============================================================


class TestNoOwnerGraceMinutesValidation:
    """验证 no_owner_grace_minutes 的正数校验与默认值兜底。"""

    def test_zero_raises_valueerror_with_keyword(self, mock_db, mock_binance):
        """no_owner_grace_minutes=0 → ValueError，message 含 "no_owner_grace_minutes"。"""
        with pytest.raises(ValueError, match="no_owner_grace_minutes"):
            IncomeReconciler(
                mock_db, mock_binance,
                {"reconciler": {"no_owner_grace_minutes": 0}},
            )

    def test_negative_raises_valueerror_with_keyword(self, mock_db, mock_binance):
        """no_owner_grace_minutes=-5 → ValueError，message 含 "no_owner_grace_minutes"。"""
        with pytest.raises(ValueError, match="no_owner_grace_minutes"):
            IncomeReconciler(
                mock_db, mock_binance,
                {"reconciler": {"no_owner_grace_minutes": -5}},
            )

    def test_omitted_defaults_to_1440(self, mock_db, mock_binance, base_config):
        """不传 no_owner_grace_minutes → 默认 1440（24 小时宽限期）。"""
        rec = IncomeReconciler(mock_db, mock_binance, base_config)
        assert rec.no_owner_grace_minutes == 1440

    def test_positive_value_accepted(self, mock_db, mock_binance):
        """合法正值 60 分钟被正常接受。"""
        rec = IncomeReconciler(
            mock_db, mock_binance,
            {"reconciler": {"no_owner_grace_minutes": 60}},
        )
        assert rec.no_owner_grace_minutes == 60
