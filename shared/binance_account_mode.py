"""币安主账户模式配置与经典合约启动检查。"""
import asyncio
import logging
import os
import random
import time

logger = logging.getLogger(__name__)

# 启动核验遇到本地共享出口预算让路时退避等待，不退出进程。
# 容器退出会触发 Docker 重启，多个策略同时重启会制造新一轮请求风暴。
_EGRESS_RETRY_INITIAL_SECONDS = 1.0
_EGRESS_RETRY_MAX_SECONDS = 15.0
_EGRESS_RETRY_MAX_TOTAL_SECONDS = float(
    os.getenv("STARTUP_EGRESS_MAX_WAIT_SECONDS", "180"))
# 这些错误属于容量/排队/回报落库竞态，窗口滑动后可恢复；
# 配置错误、数据库不可写等永久性错误必须立刻失败，不能无限等待。
_RETRYABLE_DEFERRED_HINTS = ("额度不足", "回报未落库", "边界等待", "排队", "仍在冷却")


def _is_retryable_budget_error(exc):
    from shared import egress_budget

    if isinstance(exc, (egress_budget._Capacity, egress_budget._AdmissionQueueTimeout)):
        return True
    message = str(exc)
    return any(hint in message for hint in _RETRYABLE_DEFERRED_HINTS)


async def _alert_startup_budget_timeout(label, error, elapsed, max_wait):
    message = (
        f"启动核验 {label} 等待共享出口预算超过 {max_wait:.0f}s"
        f"（已等待 {elapsed:.0f}s）：{error}")
    logger.error(message)
    try:
        from shared.notification import NotificationClient

        client = NotificationClient(
            service_url=os.getenv("NOTIFICATION_SERVICE_URL"),
            timeout=int(os.getenv("NOTIFICATION_SERVICE_TIMEOUT", "10")))
        await client.send_alert("策略启动未就绪", message, level="error")
    except Exception as alert_error:
        logger.error("启动预算超时告警发送失败 error=%s", alert_error)


async def retry_on_egress_deferred(operation, *args, max_wait_seconds=None, **kwargs):
    """执行启动/保护读取；仅对可恢复的本地共享出口预算让路退避重试。"""
    from shared.egress_budget import Deferred

    max_wait = (_EGRESS_RETRY_MAX_TOTAL_SECONDS
                if max_wait_seconds is None else float(max_wait_seconds))
    label = getattr(operation, "__name__", str(operation))
    started = time.monotonic()
    delay = random.uniform(_EGRESS_RETRY_INITIAL_SECONDS,
                           _EGRESS_RETRY_INITIAL_SECONDS * 2)
    attempt = 0
    while True:
        try:
            return await operation(*args, **kwargs)
        except Deferred as exc:
            if not _is_retryable_budget_error(exc):
                logger.error("启动核验遇到不可重试的共享预算错误 label=%s error=%s",
                             label, exc)
                raise
            attempt += 1
            elapsed = time.monotonic() - started
            if elapsed + delay > max_wait:
                await _alert_startup_budget_timeout(label, exc, elapsed, max_wait)
                raise TimeoutError(
                    f"启动核验等待共享出口预算超时 label={label} elapsed={elapsed:.1f}s"
                ) from exc
            if attempt == 1 or attempt % 5 == 0:
                logger.warning(
                    "启动核验等待共享出口预算恢复 label=%s attempt=%d "
                    "delay_seconds=%.2f error=%s", label, attempt, delay, exc)
            await asyncio.sleep(delay)
            delay = min(delay * 2 * random.uniform(0.8, 1.2),
                        _EGRESS_RETRY_MAX_SECONDS)


def configured_pm(environ=None):
    env = os.environ if environ is None else environ
    modes = set()
    for key, choices in (
        ("BINANCE_ACCOUNT_MODE", {"pm": True, "classic": False}),
        ("BINANCE_USE_PM", {"true": True, "false": False}),
        ("USE_UNIFIED_ACCOUNT", {"true": True, "false": False}),
    ):
        value = env.get(key, "").strip().lower()
        if value:
            if value not in choices:
                raise ValueError(f"{key} 配置值无效")
            modes.add(choices[value])
    if len(modes) > 1:
        raise ValueError("币安账户模式配置不一致")
    return modes.pop() if modes else True


async def verify_trading_mode(client, *, require_can_trade=True):
    """校验经典合约账户模式；账户级校验（单向、单资产）无条件执行，canTrade 仅在要求时校验。"""
    if client.use_unified_account:
        return
    config = await client._request("GET", "/fapi/v1/accountConfig", signed=True)
    if not isinstance(config, dict):
        raise RuntimeError("经典合约账户配置响应无效")
    if config.get("dualSidePosition") is not False or config.get("multiAssetsMargin") is not False:
        raise RuntimeError("经典合约账户需要单向、单资产模式")
    if require_can_trade and config.get("canTrade") is not True:
        raise RuntimeError("经典合约账户需要已启用交易")


async def verify_cutover_ledger(client, db, *, trading_writer=False):
    """经典实盘启动核验；交易专用清单仅限已经归档的交易写入者。"""
    from shared.accounting.collector_recovery import trading_recovery_configured, verify_trading_recovery
    recovery = trading_writer and trading_recovery_configured()
    if client.use_unified_account or client.testnet:
        if recovery:
            raise RuntimeError("交易恢复凭据仅限经典实盘账户")
        return
    from shared.accounting.account_cutover import classic_cutover_ms
    from shared.accounting.equity_bridge import read_anchors, signed_spot_uid_sha256
    cutover = classic_cutover_ms()
    account = os.environ.get("TRADE_ACCOUNT_ID", "")
    if not account.strip() or cutover is None or db is None:
        raise RuntimeError("经典实盘交易缺少账户身份、切点或数据库")
    pin = None
    if recovery:
        pin = await verify_trading_recovery(client, db.fetch_all, account, cutover)
    else:
        await read_anchors(db, cutover, expected_uid=await signed_spot_uid_sha256(client))
    if trading_writer:
        from shared.accounting.runtime_cutover import require_runtime_marker
        await require_no_pm_claims(db, account, cutover)
        await require_runtime_marker(client, db, recovery_pin=pin)


async def require_no_pm_claims(db, account, cutover):
    await check_pm_claims(db.fetch_one, account, cutover)


async def check_pm_claims(fetch_one, account, cutover):
    pending = await fetch_one("""
        SELECT EXISTS(SELECT 1 FROM trading.entry_risk_reservation
            WHERE account_id=$1 AND state IN ('reserved','submitting')
              AND created_at < to_timestamp($2::double precision / 1000)) AS reservations,
            EXISTS(SELECT 1 FROM trading.position_claims
            WHERE claim_state IN ('PENDING','ACTIVE')
              AND created_at < timezone('UTC', to_timestamp($2::double precision / 1000)))
            AS claims
    """, account, cutover)
    if not pending or pending["reservations"] or pending["claims"]:
        raise RuntimeError("仍有切换前的风险预留或持仓认领需要核对")
