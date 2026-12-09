"""
工具函数
提供重试、日志、环境变量解析、字典嵌套值读取等通用功能
"""
import asyncio
import functools
import os
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Optional

import structlog


logger = structlog.get_logger()


def to_decimal(value: Any, default: str = "0") -> Decimal:
    """
    将交易所返回的数量/价格字段安全转换为 Decimal

    交易所响应（executedQty / origQty / avgPrice / positionAmt 等）可能为空字符串、
    None 或非法字符串；若直接 Decimal(str(value)) 会抛 InvalidOperation 中断交易流程。
    本函数统一做容错转换，供订单终态解析与持仓对账复用，避免各模块重复实现。

    Args:
        value: 待转换的值（str / int / float / Decimal / None）
        default: 无法转换时返回的兜底值（字符串形式的 Decimal）

    Returns:
        转换后的 Decimal；value 为 None/空串/非法值时返回 Decimal(default)
    """
    if value is None or value == "":
        return Decimal(default)
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def retry_on_failure(
    max_retries: int = 3,
    delay: float = 1.0,
    backoff: float = 2.0,
    exceptions: tuple = (Exception,),
    non_retryable_codes: set = None,
):
    """
    重试装饰器
    
    Args:
        max_retries: 最大重试次数
        delay: 初始延迟（秒）
        backoff: 退避系数
        exceptions: 要捕获的异常类型
        non_retryable_codes: 不重试的BinanceAPIError错误码集合（如保证金不足、订单不存在等）
    
    Raises:
        ValueError: 参数验证失败
    """
    # 参数验证
    if not isinstance(max_retries, int):
        raise ValueError(f"最大重试次数必须是整数，实际为 {type(max_retries).__name__}")
    
    if max_retries < 0:
        raise ValueError(f"最大重试次数不能为负数: {max_retries}")
    
    if not isinstance(delay, (int, float)):
        raise ValueError(f"延迟时间必须是数字，实际为 {type(delay).__name__}")
    
    if delay < 0:
        raise ValueError(f"延迟时间不能为负数: {delay}")
    
    if not isinstance(backoff, (int, float)):
        raise ValueError(f"退避系数必须是数字，实际为 {type(backoff).__name__}")
    
    if backoff < 1:
        raise ValueError(f"退避系数必须大于等于1: {backoff}")
    
    if not isinstance(exceptions, tuple):
        raise ValueError(f"异常类型必须是元组，实际为 {type(exceptions).__name__}")
    
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args, **kwargs) -> Any:
            current_delay = delay
            
            for attempt in range(max_retries + 1):
                try:
                    return await func(*args, **kwargs)
                except exceptions as e:
                    # 本地主动让路（如 AI 请求预算等待超时），异常自带 retryable=False 标记
                    # 保持 info 级别便于观察数据缺口但不算告警，立即抛出不重试
                    if getattr(e, 'retryable', True) is False:
                        logger.info(
                            "本地主动放弃，不重试直接抛出",
                            function=func.__name__,
                            error=str(e) or f"{type(e).__name__}()",
                            error_type=type(e).__name__
                        )
                        raise

                    # 不可重试的 Binance 错误码，立即抛出不重试
                    if non_retryable_codes and hasattr(e, 'code') and getattr(e, 'code') in non_retryable_codes:
                        code = getattr(e, 'code')
                        # -9999 是废弃API端点（已知预期行为），-2011/-2013 是订单已成交/已取消（正常竞态），
                        # -4108 是交割/结算/预上市中的币种（正常预期行为）
                        # 以上均为已知预期行为，降级为 debug 避免监控噪音
                        log_func = logger.debug if code in (-9999, -2011, -2013, -4108) else logger.warning
                        log_func(
                            "遇到不可重试的错误，立即抛出",
                            function=func.__name__,
                            error_code=code,
                            error=str(e) or f"{type(e).__name__}()",
                            error_type=type(e).__name__
                        )
                        raise

                    # 不可重试的 HTTP 4xx 状态码（客户端错误，重试不改变请求语义）
                    status = getattr(e, 'status_code', None)
                    if status is not None and 400 <= int(status) < 500:
                        logger.info(
                            "遇到 HTTP 4xx 客户端错误，不重试直接抛出",
                            function=func.__name__,
                            status_code=status,
                            error=str(e) or f"{type(e).__name__}()",
                            error_type=type(e).__name__,
                        )
                        raise
                    
                    if attempt == max_retries:
                        logger.error(
                            "重试次数已达上限",
                            function=func.__name__,
                            attempts=attempt,
                            error=str(e) or f"{type(e).__name__}()",
                            error_type=type(e).__name__
                        )
                        raise
                    
                    logger.warning(
                        "操作失败，准备重试",
                        function=func.__name__,
                        attempt=attempt + 1,
                        max_retries=max_retries,
                        delay=current_delay,
                        error=str(e) or f"{type(e).__name__}()",
                        error_type=type(e).__name__
                    )
                    
                    await asyncio.sleep(current_delay)
                    current_delay *= backoff
        
        return wrapper
    
    return decorator


def setup_logging(level: str = "INFO", format: str = "json"):
    """
    配置日志
    
    Args:
        level: 日志级别
        format: 日志格式 (json, text)
    
    Raises:
        ValueError: 参数验证失败
    """
    # 参数验证
    if not isinstance(level, str):
        raise ValueError(f"日志级别必须是字符串，实际为 {type(level).__name__}")
    
    valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    level_upper = level.upper()
    if level_upper not in valid_levels:
        raise ValueError(f"无效的日志级别: {level}, 有效级别: {', '.join(valid_levels)}")
    
    if not isinstance(format, str):
        raise ValueError(f"日志格式必须是字符串，实际为 {type(format).__name__}")
    
    valid_formats = ["json", "text"]
    if format not in valid_formats:
        raise ValueError(f"无效的日志格式: {format}, 有效格式: {', '.join(valid_formats)}")
    
    import logging
    import sys
    
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.UnicodeDecoder(),
            structlog.processors.JSONRenderer() if format == "json" else structlog.dev.ConsoleRenderer()
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=getattr(logging, level_upper)
    )


def resolve_env_var(value: str) -> Optional[str]:
    """
    解析字符串中的 ${VAR_NAME} 或 ${VAR_NAME:default} 占位符

    Args:
        value: 可能包含环境变量占位符的字符串

    Returns:
        解析后的字符串，如果字符串中不含占位符返回原值
    """
    pattern = r'\$\{([^}]+)\}'
    match = re.search(pattern, value)
    if not match:
        return value

    def replace_env(match):
        var_expr = match.group(1)
        if ":" in var_expr:
            var_name, default = var_expr.split(":", 1)
            return os.getenv(var_name, default)
        return os.getenv(var_expr, "")

    return re.sub(pattern, replace_env, value)


def get_nested_value(config: Dict[str, Any], key_path: str) -> Any:
    """
    按点分隔路径读取嵌套字典值

    Args:
        config: 配置字典
        key_path: 点分隔的键路径，如 "scoring.min_score"

    Returns:
        配置值，如果路径不存在返回 None
    """
    keys = key_path.split(".")
    current = config
    for key in keys:
        if isinstance(current, dict) and key in current:
            current = current[key]
        else:
            return None
    return current


def to_aware_utc(value: Any, default: Optional[datetime] = None) -> Optional[datetime]:
    """
    将各种形式的入参统一规范化为 timezone-aware 的 UTC datetime

    用于消除不同数据结构对时间字段的类型约定差异：例如本地持仓记录 self.positions
    以 ISO 字符串保存 entry_time（需持久化到数据库），而持仓跟踪表 position_tracking
    以 aware datetime 保存。若两者混用后直接参与 datetime 相减，会抛出
    `unsupported operand type(s) for -: 'datetime.datetime' and 'str'`，
    导致止损等资金保护逻辑失效。所有时间规范化逻辑统一在此实现，禁止各模块重复编写。

    Args:
        value: 待规范化的时间值，支持以下类型：
            - ISO 格式字符串（如 "2026-09-19T17:03:32.231255+00:00"）
            - naive datetime（无时区，按 UTC 补全）
            - aware datetime（含时区，统一转换到 UTC）
            - None 或其他非法值
        default: 无法解析时返回的兜底值，默认 None

    Returns:
        timezone-aware 的 UTC datetime；当 value 为 None 或解析失败时返回 default
    """
    if value is None:
        return default

    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except (ValueError, TypeError):
            # 非法 ISO 字符串，返回兜底值
            return default
        # 解析结果若为 naive，按 UTC 补全时区；否则统一转换到 UTC
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    # 其他非预期类型（数字、列表等）无法规范化
    return default
