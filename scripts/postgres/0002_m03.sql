-- PickPilot PostgreSQL 增量升级，来源为 migrations/versions/0002_m03.py。
-- 仅供仍处于 0001_m02 的库手动执行。已通过 Alembic 升级的库请勿重复运行。
-- 本机实际通过 Alembic 执行，以下核对版本的语句用于手工执行前保护已有数据。
BEGIN;

DO $check$
BEGIN
    IF (SELECT count(*) FROM alembic_version) <> 1
       OR NOT EXISTS (SELECT 1 FROM alembic_version WHERE version_num = '0001_m02') THEN
        RAISE EXCEPTION 'PickPilot 迁移版本应为 0001_m02，已停止执行';
    END IF;
END;
$check$;

-- Running upgrade 0001_m02 -> 0002_m03

CREATE TABLE call_receipts (
    id UUID NOT NULL,
    run_id UUID NOT NULL,
    kind VARCHAR(12) NOT NULL,
    state VARCHAR(16) NOT NULL,
    request_hash VARCHAR(64) NOT NULL,
    provider_hash VARCHAR(64) NOT NULL,
    provider_request_hash VARCHAR(64),
    pricing_version_hash VARCHAR(64),
    currency VARCHAR(3) NOT NULL,
    estimate NUMERIC NOT NULL,
    amount NUMERIC,
    input_tokens BIGINT,
    output_tokens BIGINT,
    result_ref UUID,
    duplicate_of UUID,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    confirmed_at TIMESTAMP WITH TIME ZONE,
    CONSTRAINT pk_call_receipts PRIMARY KEY (id),
    CONSTRAINT ck_call_receipts_receipt_lifecycle CHECK ((state = 'pending') = (confirmed_at IS NULL) AND (state = 'duplicate') = (duplicate_of IS NOT NULL) AND (state IN ('confirmed','cached')) = (amount IS NOT NULL) AND (duplicate_of IS NULL OR duplicate_of <> id)),
    CONSTRAINT ck_call_receipts_kind CHECK (kind IN ('model', 'tool')),
    CONSTRAINT ck_call_receipts_state CHECK (state IN ('pending','confirmed','cached','duplicate')),
    CONSTRAINT ck_call_receipts_valid_tokens CHECK ((input_tokens IS NULL OR input_tokens >= 0) AND (output_tokens IS NULL OR output_tokens >= 0)),
    CONSTRAINT ck_call_receipts_valid_amounts CHECK (CAST(estimate AS NUMERIC) >= 0 AND (amount IS NULL OR CAST(amount AS NUMERIC) >= 0)),
    CONSTRAINT fk_call_receipts_run_id_duplicate_of_call_receipts FOREIGN KEY(run_id, duplicate_of) REFERENCES call_receipts (run_id, id),
    CONSTRAINT fk_call_receipts_run_id_research_runs FOREIGN KEY(run_id) REFERENCES research_runs (id),
    CONSTRAINT uq_call_receipts_run_id_id UNIQUE (run_id, id),
    CONSTRAINT uq_call_receipts_run_id_request_hash UNIQUE (run_id, request_hash)
);

CREATE INDEX ix_call_receipts_by_state ON call_receipts (run_id, state);

CREATE UNIQUE INDEX uq_call_receipts_confirmed_provider ON call_receipts (run_id, provider_hash, provider_request_hash) WHERE state = 'confirmed';

CREATE TABLE run_streams (
    run_id UUID NOT NULL,
    last_seq INTEGER NOT NULL,
    diagnostic_start INTEGER,
    diagnostic_scope VARCHAR(8),
    diagnostic_until TIMESTAMP WITH TIME ZONE,
    CONSTRAINT pk_run_streams PRIMARY KEY (run_id),
    CONSTRAINT fk_run_streams_run_id_research_runs FOREIGN KEY(run_id) REFERENCES research_runs (id)
);

CREATE TABLE run_events (
    id UUID NOT NULL,
    run_id UUID NOT NULL,
    seq INTEGER NOT NULL,
    kind VARCHAR(64) NOT NULL,
    status VARCHAR(48) NOT NULL,
    task_id UUID,
    attempt_id UUID,
    call_id UUID,
    parent_call_id UUID,
    trace_id VARCHAR(32) NOT NULL,
    span_id VARCHAR(16) NOT NULL,
    parent_span_id VARCHAR(16),
    occurred_at TIMESTAMP WITH TIME ZONE NOT NULL,
    recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
    details JSON NOT NULL,
    detail_bytes INTEGER NOT NULL,
    body JSON,
    body_bytes INTEGER NOT NULL,
    body_state VARCHAR(20) NOT NULL,
    body_expires_at TIMESTAMP WITH TIME ZONE,
    CONSTRAINT pk_run_events PRIMARY KEY (id),
    CONSTRAINT fk_run_events_attempt_id_task_attempts FOREIGN KEY(attempt_id) REFERENCES task_attempts (id),
    CONSTRAINT fk_run_events_run_id_task_id_research_tasks FOREIGN KEY(run_id, task_id) REFERENCES research_tasks (run_id, id),
    CONSTRAINT fk_run_events_run_id_run_streams FOREIGN KEY(run_id) REFERENCES run_streams (run_id),
    CONSTRAINT uq_run_events_run_id_seq UNIQUE (run_id, seq)
);

CREATE INDEX ix_run_events_body_expiry ON run_events (body_expires_at);

CREATE INDEX ix_run_events_call ON run_events (run_id, call_id);

CREATE INDEX ix_run_events_recorded ON run_events (recorded_at);

UPDATE alembic_version SET version_num='0002_m03' WHERE alembic_version.version_num = '0001_m02';

COMMIT;
