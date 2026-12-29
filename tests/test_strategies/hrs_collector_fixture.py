"""Replay simulated exchange responses through the real independent fact writer."""
from scripts.collect_execution_facts import (
    CollectorExporter, CoveragePreservingSink, collect_window, collector_writer_lock,
)
from shared.accounting.account_cutover import account_cutover_ms, collection_window
from shared.execution_facts_sink import PostgresExecutionFactsSink


async def collect_through_observation(service):
    """Populate cursors using the active account mode, never beyond the test clock."""
    cutover = account_cutover_ms(service.account)
    assert cutover is not None
    assert service.api.use_unified_account is False
    end = int(service.clock().timestamp() * 1000)
    assert collection_window(cutover, end, False, cutover) == (cutover, end)
    exporter = CollectorExporter(
        account_id=service.account, api_client=service.api,
        sink=CoveragePreservingSink(PostgresExecutionFactsSink(service.db)),
        refresh_completed=True,
    )
    async with collector_writer_lock(service.db, service.account):
        report = await collect_window(exporter, service.db, cutover, end, pause_seconds=0)
    assert report['complete'] and not report['gaps'], report
