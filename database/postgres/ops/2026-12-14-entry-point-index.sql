-- Optional maintenance step outside transactions. Keep newest-point reads
-- bounded across approval revisions, including blocked or revoked history.
CREATE INDEX CONCURRENTLY IF NOT EXISTS classic_risk_account_latest_idx
    ON trading.classic_account_risk_point (account_id, sample_time_ms DESC);
