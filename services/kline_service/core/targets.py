"""采集目标单一来源：固定业务标的与动态注册标的分离，按当前有效注册动态计算。

- 固定业务标的来自 settings.FIXED_SYMBOLS × settings.COLLECT_INTERVALS，独立于注册表；
- 动态注册标的仅取 registry.get_active_symbols()（status=active 且未过期），
  到期/取消/下架后自动退出 WS 订阅与缺口对账清单，历史表保留不删除。
"""

from typing import Iterable, List, Optional, Set, Tuple

from shared.utils.logger import get_logger

logger = get_logger(__name__)


class RegistryReadError(RuntimeError):
    """读取标的注册表失败：调用方必须保留最近可信目标并标记证据不足，不得静默按零注册处理。"""


def fixed_symbols(settings) -> List[str]:
    return [str(s).strip().upper() for s in (settings.fixed_symbols_list or []) if str(s).strip()]


def fixed_intervals(settings) -> List[str]:
    return [str(i).strip() for i in (settings.intervals_list or []) if str(i).strip()]


def fixed_pairs(settings) -> Set[Tuple[str, str]]:
    return {(symbol, interval) for symbol in fixed_symbols(settings)
            for interval in fixed_intervals(settings)}


def active_registry_configs(registry) -> list:
    """读取当前有效注册配置；读取失败抛出 RegistryReadError（不得静默当空集）。"""
    if registry is None:
        return []
    try:
        return list(registry.get_active_symbols() or [])
    except Exception as exc:  # noqa: BLE001 - 统一封装为可识别的读取失败
        raise RegistryReadError(f"{type(exc).__name__}: {exc}") from exc


def pairs_from_configs(configs) -> Set[Tuple[str, str]]:
    pairs: Set[Tuple[str, str]] = set()
    for config in configs:
        symbol = str(getattr(config, "symbol", "")).strip().upper()
        intervals = [str(i).strip() for i in (getattr(config, "intervals", None) or [])
                     if str(i).strip()]
        if symbol:
            pairs.update((symbol, interval) for interval in intervals)
    return pairs


def dynamic_pairs(registry) -> Set[Tuple[str, str]]:
    return pairs_from_configs(active_registry_configs(registry))


def reconcile_pairs(settings, registry) -> List[Tuple[str, str]]:
    """固定业务标的 + 当前有效注册标的的精确 (symbol, interval) 清单。"""
    return sorted(fixed_pairs(settings) | dynamic_pairs(registry))


def stream_subscription(settings, registry) -> Tuple[List[str], List[str]]:
    """兼容辅助：从精确 pair 集合派生标的/周期列表（仅供展示，不应用于订阅）。"""
    pairs = reconcile_pairs(settings, registry)
    symbols = list(dict.fromkeys(symbol for symbol, _ in pairs))
    intervals = list(dict.fromkeys(interval for _, interval in pairs))
    return symbols, intervals


class TargetResolver:
    """有状态的目标解析器：区分真实零注册与注册表读取失败。

    - 读取成功：更新最近可信动态目标集合，返回 fixed ∪ dynamic，healthy=True；
    - 读取失败：沿用最近可信动态目标集合（无缓存时仅固定业务标的），返回 healthy=False，
      并保留 last_error 供本轮对账/巡检标记证据不足与告警，避免静默停采。
    """

    def __init__(self, settings):
        self.settings = settings
        self._last_good_dynamic: Optional[Set[Tuple[str, str]]] = None
        self.degraded = False
        self.last_error: Optional[str] = None
        self.last_source = "uninitialized"

    @property
    def has_last_good(self) -> bool:
        return self._last_good_dynamic is not None

    def resolve(self, registry) -> Tuple[List[Tuple[str, str]], bool]:
        try:
            configs = active_registry_configs(registry)
        except RegistryReadError as exc:
            self.degraded = True
            self.last_error = str(exc)
            cached = set(self._last_good_dynamic or set())
            if self._last_good_dynamic is not None:
                self.last_source = "cached_last_good"
                logger.warning(
                    "读取标的注册表失败：%s；沿用最近可信动态目标 %d 组并标记本轮证据不足",
                    self.last_error, len(cached),
                )
            else:
                self.last_source = "fixed_only_degraded"
                logger.warning(
                    "读取标的注册表失败：%s；无可信缓存，本轮仅使用固定业务标的并标记证据不足",
                    self.last_error,
                )
            return sorted(fixed_pairs(self.settings) | cached), False
        dynamic = pairs_from_configs(configs)
        # refresh_active 失败时，读缓存仍可能成功。保留有效缓存，但不能签发完整证明。
        if getattr(registry, "refresh_failed", False) is True:
            self.degraded = True
            self.last_error = "registry_refresh_failed"
            self.last_source = "registry_cache_degraded"
            return sorted(fixed_pairs(self.settings) | dynamic), False
        self._last_good_dynamic = dynamic
        self.degraded = False
        self.last_error = None
        self.last_source = "registry_active"
        return sorted(fixed_pairs(self.settings) | dynamic), True


def is_fixed(symbol: str, settings) -> bool:
    upper = str(symbol or "").strip().upper()
    return upper in set(fixed_symbols(settings))


def classify_pairs(pairs: Iterable[Tuple[str, str]], settings) -> Tuple[list, list]:
    """按固定业务标的/动态注册标的拆分对账清单。"""
    fixed_set = set(fixed_symbols(settings))
    core, dynamic = [], []
    for symbol, interval in pairs:
        (core if str(symbol).upper() in fixed_set else dynamic).append((symbol, interval))
    return core, dynamic
