"""M03 新增运行事件、单轮诊断授权和调用回执。升级保留 M02 全部业务记录。"""

import sqlalchemy as sa
from alembic import op

revision = "0002_m03"
down_revision = "0001_m02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 授权和事件按运行隔离，独立账本允许在清理日志后继续核账。
    op.create_table(
        "call_receipts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("provider_hash", sa.String(length=64), nullable=False),
        sa.Column("provider_request_hash", sa.String(length=64), nullable=True),
        sa.Column("pricing_version_hash", sa.String(length=64), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("estimate", sa.Numeric(), nullable=False),
        sa.Column("amount", sa.Numeric(), nullable=True),
        sa.Column("input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("output_tokens", sa.BigInteger(), nullable=True),
        sa.Column("result_ref", sa.Uuid(), nullable=True),
        sa.Column("duplicate_of", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(state = 'pending') = (confirmed_at IS NULL) AND (state = 'duplicate') = (duplicate_of IS NOT NULL) AND (state IN ('confirmed','cached')) = (amount IS NOT NULL) AND (duplicate_of IS NULL OR duplicate_of <> id)",
            name=op.f("ck_call_receipts_receipt_lifecycle"),
        ),
        sa.CheckConstraint("kind IN ('model', 'tool')", name=op.f("ck_call_receipts_kind")),
        sa.CheckConstraint(
            "state IN ('pending','confirmed','cached','duplicate')",
            name=op.f("ck_call_receipts_state"),
        ),
        sa.CheckConstraint(
            "(input_tokens IS NULL OR input_tokens >= 0) AND (output_tokens IS NULL OR output_tokens >= 0)",
            name=op.f("ck_call_receipts_valid_tokens"),
        ),
        sa.CheckConstraint(
            "CAST(estimate AS NUMERIC) >= 0 AND (amount IS NULL OR CAST(amount AS NUMERIC) >= 0)",
            name=op.f("ck_call_receipts_valid_amounts"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "duplicate_of"],
            ["call_receipts.run_id", "call_receipts.id"],
            name=op.f("fk_call_receipts_run_id_duplicate_of_call_receipts"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["research_runs.id"], name=op.f("fk_call_receipts_run_id_research_runs")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_call_receipts")),
        sa.UniqueConstraint("run_id", "id", name=op.f("uq_call_receipts_run_id_id")),
        sa.UniqueConstraint(
            "run_id", "request_hash", name=op.f("uq_call_receipts_run_id_request_hash")
        ),
    )
    op.create_index("ix_call_receipts_by_state", "call_receipts", ["run_id", "state"], unique=False)
    op.create_index(
        "uq_call_receipts_confirmed_provider",
        "call_receipts",
        ["run_id", "provider_hash", "provider_request_hash"],
        unique=True,
        sqlite_where=sa.text("state = 'confirmed'"),
        postgresql_where=sa.text("state = 'confirmed'"),
    )
    op.create_table(
        "run_streams",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("last_seq", sa.Integer(), nullable=False),
        sa.Column("diagnostic_start", sa.Integer(), nullable=True),
        sa.Column("diagnostic_scope", sa.String(length=8), nullable=True),
        sa.Column("diagnostic_until", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["run_id"], ["research_runs.id"], name=op.f("fk_run_streams_run_id_research_runs")
        ),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_run_streams")),
    )
    op.create_table(
        "run_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=48), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("attempt_id", sa.Uuid(), nullable=True),
        sa.Column("call_id", sa.Uuid(), nullable=True),
        sa.Column("parent_call_id", sa.Uuid(), nullable=True),
        sa.Column("trace_id", sa.String(length=32), nullable=False),
        sa.Column("span_id", sa.String(length=16), nullable=False),
        sa.Column("parent_span_id", sa.String(length=16), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("detail_bytes", sa.Integer(), nullable=False),
        sa.Column("body", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("body_bytes", sa.Integer(), nullable=False),
        sa.Column("body_state", sa.String(length=20), nullable=False),
        sa.Column("body_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["task_attempts.id"],
            name=op.f("fk_run_events_attempt_id_task_attempts"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "task_id"],
            ["research_tasks.run_id", "research_tasks.id"],
            name=op.f("fk_run_events_run_id_task_id_research_tasks"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["run_streams.run_id"], name=op.f("fk_run_events_run_id_run_streams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_run_events")),
        sa.UniqueConstraint("run_id", "seq", name=op.f("uq_run_events_run_id_seq")),
    )
    op.create_index("ix_run_events_body_expiry", "run_events", ["body_expires_at"], unique=False)
    op.create_index("ix_run_events_call", "run_events", ["run_id", "call_id"], unique=False)
    op.create_index("ix_run_events_recorded", "run_events", ["recorded_at"], unique=False)


def downgrade() -> None:
    # 回退会删除 M03 档案和费用凭据，禁止用来清理普通日志。
    op.drop_index("ix_run_events_recorded", table_name="run_events")
    op.drop_index("ix_run_events_call", table_name="run_events")
    op.drop_index("ix_run_events_body_expiry", table_name="run_events")
    op.drop_table("run_events")
    op.drop_table("run_streams")
    op.drop_index(
        "uq_call_receipts_confirmed_provider",
        table_name="call_receipts",
        sqlite_where=sa.text("state = 'confirmed'"),
        postgresql_where=sa.text("state = 'confirmed'"),
    )
    op.drop_index("ix_call_receipts_by_state", table_name="call_receipts")
    op.drop_table("call_receipts")
