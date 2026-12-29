"""任务 C：经典只读采样路径的身份校验放宽。

覆盖 signed_spot_uid_sha256 的 trading / read / 默认三种模式，
以及 verify_trading_mode 的 require_can_trade=True/False 两分支。
外部 HTTP 全部 mock，不触网。
"""
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from shared.accounting.equity_bridge import (
    _classic_permissions_ok,
    signed_spot_uid_sha256,
)
from shared.binance_account_mode import verify_trading_mode


def _make_spot_factory(monkeypatch, *, account_info, api_restrictions, uid=12, probe=True):
    """构造一个模拟的只读现货客户端工厂，按固定顺序返回响应。"""
    factory = MagicMock()
    client = factory.return_value.__aenter__.return_value
    client.base_url = "https://api.binance.com"
    responses = []
    if probe:
        responses.append(dict(serverTime=1700000000000))
    responses.append(dict(uid=uid))
    if account_info is not None:
        responses.append(account_info)
    if api_restrictions is not None:
        responses.append(api_restrictions)
    client._request = AsyncMock(side_effect=responses)
    monkeypatch.setattr("shared.readonly_client.ReadOnlyBinanceClient", factory)
    return factory, client


@pytest.mark.asyncio
async def test_read_mode_accepts_readonly_key_without_futures(monkeypatch):
    """只读模式：enableReading=True 且 enableFutures=False 的只读 Key 应被放行。"""
    _make_spot_factory(
        monkeypatch,
        account_info=dict(isPortfolioMarginRetailEnabled=False),
        api_restrictions=dict(enableReading=True, enableFutures=False),
    )
    parent = SimpleNamespace(_api_key="k", _api_secret="s", testnet=False)
    result = await signed_spot_uid_sha256(parent, require_classic_read=True)
    assert result == hashlib.sha256(b"binance:uid:12").hexdigest()


@pytest.mark.asyncio
async def test_trading_mode_requires_futures_enabled(monkeypatch):
    """交易模式：enableFutures=False 时应拒绝，与放宽前语义一致。"""
    _make_spot_factory(
        monkeypatch,
        account_info=dict(isPortfolioMarginRetailEnabled=False),
        api_restrictions=dict(enableReading=True, enableFutures=False),
    )
    parent = SimpleNamespace(_api_key="k", _api_secret="s", testnet=False)
    with pytest.raises(ValueError, match="经典合约读写权限不符"):
        await signed_spot_uid_sha256(parent, require_classic_trading=True)


@pytest.mark.asyncio
async def test_trading_mode_accepts_full_key(monkeypatch):
    """交易模式：enableFutures=True 且 enableReading=True 的完整 Key 应放行。"""
    _make_spot_factory(
        monkeypatch,
        account_info=dict(isPortfolioMarginRetailEnabled=False),
        api_restrictions=dict(enableReading=True, enableFutures=True),
    )
    parent = SimpleNamespace(_api_key="k", _api_secret="s", testnet=False)
    result = await signed_spot_uid_sha256(parent, require_classic_trading=True)
    assert result == hashlib.sha256(b"binance:uid:12").hexdigest()


@pytest.mark.asyncio
async def test_default_mode_skips_permission_check(monkeypatch):
    """默认模式：不调用 account/info 与 apiRestrictions，只校验 UID。"""
    _, client = _make_spot_factory(
        monkeypatch,
        account_info=None,
        api_restrictions=None,
    )
    parent = SimpleNamespace(_api_key="k", _api_secret="s", testnet=False)
    result = await signed_spot_uid_sha256(parent)
    assert result == hashlib.sha256(b"binance:uid:12").hexdigest()
    paths = [c.args[1] for c in client._request.await_args_list]
    assert "/sapi/v1/account/info" not in paths
    assert "/sapi/v1/account/apiRestrictions" not in paths


@pytest.mark.asyncio
async def test_read_mode_rejects_portfolio_margin_account(monkeypatch):
    """只读模式：组合账户（isPortfolioMarginRetailEnabled 非 False）应拒绝。"""
    _make_spot_factory(
        monkeypatch,
        account_info=dict(isPortfolioMarginRetailEnabled=True),
        api_restrictions=dict(enableReading=True, enableFutures=False),
    )
    parent = SimpleNamespace(_api_key="k", _api_secret="s", testnet=False)
    with pytest.raises(ValueError, match="经典账户只读权限不符"):
        await signed_spot_uid_sha256(parent, require_classic_read=True)


@pytest.mark.asyncio
async def test_read_mode_rejects_reading_disabled(monkeypatch):
    """只读模式：enableReading=False 应拒绝。"""
    _make_spot_factory(
        monkeypatch,
        account_info=dict(isPortfolioMarginRetailEnabled=False),
        api_restrictions=dict(enableReading=False, enableFutures=False),
    )
    parent = SimpleNamespace(_api_key="k", _api_secret="s", testnet=False)
    with pytest.raises(ValueError, match="经典账户只读权限不符"):
        await signed_spot_uid_sha256(parent, require_classic_read=True)


@pytest.mark.asyncio
async def test_mutually_exclusive_modes_raise_value_error(monkeypatch):
    """两个权限校验参数同时为 True 时应抛 ValueError，且不发起任何网络请求。"""
    factory, client = _make_spot_factory(
        monkeypatch,
        account_info=dict(isPortfolioMarginRetailEnabled=False),
        api_restrictions=dict(enableReading=True, enableFutures=True),
    )
    parent = SimpleNamespace(_api_key="k", _api_secret="s", testnet=False)
    with pytest.raises(ValueError, match="互斥"):
        await signed_spot_uid_sha256(parent, require_classic_trading=True, require_classic_read=True)
    client._request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("uid", [None, 0, -5, "12", 12.5])
async def test_invalid_uid_rejected(monkeypatch, uid):
    """UID 缺失或非法（非正整数）时应拒绝。"""
    _make_spot_factory(
        monkeypatch,
        account_info=dict(isPortfolioMarginRetailEnabled=False),
        api_restrictions=dict(enableReading=True, enableFutures=False),
        uid=uid,
    )
    parent = SimpleNamespace(_api_key="k", _api_secret="s", testnet=False)
    with pytest.raises(ValueError, match="缺少有效 Binance UID"):
        await signed_spot_uid_sha256(parent, require_classic_read=True)


def test_classic_permissions_ok_pure_function():
    """_classic_permissions_ok 纯函数：require_futures 控制是否额外要求 enableFutures。"""
    base_account = dict(isPortfolioMarginRetailEnabled=False)
    read_only = dict(enableReading=True, enableFutures=False)
    full = dict(enableReading=True, enableFutures=True)
    assert not _classic_permissions_ok(None, read_only, require_futures=True)
    assert not _classic_permissions_ok(dict(isPortfolioMarginRetailEnabled=True), read_only, require_futures=False)
    assert not _classic_permissions_ok(base_account, None, require_futures=False)
    assert not _classic_permissions_ok(
        base_account, dict(enableReading=False, enableFutures=False), require_futures=False
    )
    assert _classic_permissions_ok(base_account, read_only, require_futures=False)
    assert not _classic_permissions_ok(base_account, read_only, require_futures=True)
    assert _classic_permissions_ok(base_account, full, require_futures=True)


@pytest.mark.asyncio
async def test_verify_trading_mode_skips_can_trade_when_not_required():
    """require_can_trade=False：canTrade=False 时只校验账户级模式，不应拒绝。"""
    api = MagicMock(use_unified_account=False)
    api._request = AsyncMock(return_value=dict(canTrade=False, dualSidePosition=False, multiAssetsMargin=False))
    await verify_trading_mode(api, require_can_trade=False)
    api._request.assert_awaited_once_with("GET", "/fapi/v1/accountConfig", signed=True)


@pytest.mark.asyncio
async def test_verify_trading_mode_requires_can_trade_by_default():
    """默认 require_can_trade=True：canTrade=False 应拒绝（默认行为不变）。"""
    api = MagicMock(use_unified_account=False)
    api._request = AsyncMock(return_value=dict(canTrade=False, dualSidePosition=False, multiAssetsMargin=False))
    with pytest.raises(RuntimeError, match="已启用交易"):
        await verify_trading_mode(api)


@pytest.mark.asyncio
async def test_verify_trading_mode_rejects_hedge_or_multi_assets_unconditionally():
    """账户级校验（单向、单资产）在两种 require_can_trade 取值下都无条件执行。"""
    for require_can_trade in (True, False):
        api = MagicMock(use_unified_account=False)
        api._request = AsyncMock(return_value=dict(canTrade=True, dualSidePosition=True, multiAssetsMargin=False))
        with pytest.raises(RuntimeError, match="单向、单资产"):
            await verify_trading_mode(api, require_can_trade=require_can_trade)
        api = MagicMock(use_unified_account=False)
        api._request = AsyncMock(return_value=dict(canTrade=True, dualSidePosition=False, multiAssetsMargin=True))
        with pytest.raises(RuntimeError, match="单向、单资产"):
            await verify_trading_mode(api, require_can_trade=require_can_trade)


@pytest.mark.asyncio
async def test_verify_trading_mode_rejects_invalid_response():
    """响应非 dict 时应拒绝。"""
    api = MagicMock(use_unified_account=False)
    api._request = AsyncMock(return_value=None)
    with pytest.raises(RuntimeError, match="配置响应无效"):
        await verify_trading_mode(api)


@pytest.mark.asyncio
async def test_verify_trading_mode_skips_pm_account():
    """统一账户（PM）直接跳过，不发请求。"""
    api = MagicMock(use_unified_account=True)
    api._request = AsyncMock()
    await verify_trading_mode(api)
    api._request.assert_not_awaited()
