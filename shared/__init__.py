"""
共享核心模块
提供统一的API封装、数据服务、通知服务、配置加载等
"""

__version__ = "1.0.0"
__author__ = "Trading System Team"

from importlib import import_module

# Lightweight workers should not initialize indicator or trading dependencies.
_EXPORTS = {
    "BinanceClient": "binance_api",
    "KLineService": "kline_service",
    "NotificationClient": "notification",
    "DatabaseManager": "database",
    "TechnicalIndicators": "indicators",
    "TradeLogger": "trade_logger",
    "TradeRecord": "trade_logger",
    "load_strategy_config": "config_loader",
    "deep_merge": "config_loader",
}
__all__ = list(_EXPORTS)


def __getattr__(name):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
