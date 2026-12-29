-- 三策略月度结算回执（2027-01 起 HRS 52.36 USDT 纳入重新分配的证据表）。
-- 幂等：生产库在主机月度事实任务中已按需建表，此处保证新环境与重建后结构一致。
BEGIN;

CREATE SCHEMA IF NOT EXISTS trading;

CREATE TABLE IF NOT EXISTS trading.monthly_settlement_receipt (
    account_id text NOT NULL,
    period text NOT NULL,
    allocation_id bigint NOT NULL,
    evidence jsonb NOT NULL,
    fingerprint text NOT NULL,
    CONSTRAINT monthly_settlement_receipt_account_id_check CHECK ((account_id = 'default'::text)),
    CONSTRAINT monthly_settlement_receipt_evidence_check CHECK ((jsonb_typeof(evidence) = 'object'::text)),
    CONSTRAINT monthly_settlement_receipt_fingerprint_check CHECK ((fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT monthly_settlement_receipt_period_check CHECK ((period ~ '^[0-9]{4}-(0[1-9]|1[012])$'::text)),
    CONSTRAINT monthly_settlement_receipt_pkey PRIMARY KEY (account_id, period),
    CONSTRAINT monthly_settlement_receipt_allocation_id_key UNIQUE (allocation_id)
);

COMMIT;
