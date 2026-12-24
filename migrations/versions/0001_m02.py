"""M02 首版结构，包含选购历史、任务队列、文件、缓存和证据。

本文件固定创建首版表结构。后续增删字段请新增迁移，保留旧版可重建的能力。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_m02"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 按外键依赖顺序建表。复合外键把引用限制在同一选购或同一轮调研内。
    op.create_table(
        "shopping_cases",
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_shopping_cases")),
    )
    op.create_table(
        "research_runs",
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("parent_run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "inputs",
            sa.JSON(none_as_null=True).with_variant(
                postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), "postgresql"
            ),
            nullable=False,
        ),
        sa.Column("config_version", sa.Integer(), nullable=False),
        sa.Column(
            "config_snapshot",
            sa.JSON(none_as_null=True).with_variant(
                postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), "postgresql"
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "running",
                "paused",
                "partial",
                "completed",
                "stopped",
                "failed",
                name="run_status",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "checkpoint",
            sa.JSON(none_as_null=True).with_variant(
                postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), "postgresql"
            ),
            nullable=True,
        ),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "result",
            sa.JSON(none_as_null=True).with_variant(
                postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), "postgresql"
            ),
            nullable=True,
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "config_version > 0", name=op.f("ck_research_runs_config_version_positive")
        ),
        sa.CheckConstraint("parent_run_id <> id", name=op.f("ck_research_runs_not_own_parent")),
        sa.CheckConstraint("revision > 0", name=op.f("ck_research_runs_revision_positive")),
        sa.ForeignKeyConstraint(
            ["case_id", "parent_run_id"],
            ["research_runs.case_id", "research_runs.id"],
            name=op.f("fk_research_runs_case_id_parent_run_id_research_runs"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["shopping_cases.id"], name=op.f("fk_research_runs_case_id_shopping_cases")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_research_runs")),
        sa.UniqueConstraint("case_id", "id", name=op.f("uq_research_runs_case_id_id")),
        sa.UniqueConstraint("case_id", "revision", name=op.f("uq_research_runs_case_id_revision")),
    )
    op.create_table(
        "products",
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("source_product_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "details",
            sa.JSON(none_as_null=True).with_variant(
                postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), "postgresql"
            ),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("source_product_id <> id", name=op.f("ck_products_not_own_source")),
        sa.ForeignKeyConstraint(
            ["case_id", "run_id"],
            ["research_runs.case_id", "research_runs.id"],
            name=op.f("fk_products_case_id_run_id_research_runs"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id", "source_product_id"],
            ["products.case_id", "products.id"],
            name=op.f("fk_products_case_id_source_product_id_products"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_products")),
        sa.UniqueConstraint("case_id", "id", name=op.f("uq_products_case_id_id")),
        sa.UniqueConstraint("case_id", "run_id", "id", name=op.f("uq_products_case_id_run_id_id")),
    )
    op.create_table(
        "research_tasks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("parent_task_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("media", sa.Boolean(), nullable=False),
        sa.Column("paid", sa.Boolean(), nullable=False),
        sa.Column("retry_safe", sa.Boolean(), nullable=False),
        sa.Column("input_ref", sa.String(), nullable=True),
        sa.Column("result_ref", sa.String(), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "queued",
                "running",
                "retry_wait",
                "succeeded",
                "failed",
                "stopped",
                "pending_reconciliation",
                name="task_status",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("stopped_by_run", sa.Boolean(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(status = 'running') = (lease_until IS NOT NULL)",
            name=op.f("ck_research_tasks_lease_only_running"),
        ),
        sa.CheckConstraint(
            "attempt_count >= 0 AND retry_count >= 0 AND retry_count <= attempt_count",
            name=op.f("ck_research_tasks_valid_counts"),
        ),
        sa.CheckConstraint("id <> parent_task_id", name=op.f("ck_research_tasks_distinct_parent")),
        sa.ForeignKeyConstraint(
            ["run_id", "parent_task_id"],
            ["research_tasks.run_id", "research_tasks.id"],
            name=op.f("fk_research_tasks_run_id_parent_task_id_research_tasks"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["research_runs.id"], name=op.f("fk_research_tasks_run_id_research_runs")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_research_tasks")),
        sa.UniqueConstraint("run_id", "id", name=op.f("uq_research_tasks_run_id_id")),
        sa.UniqueConstraint(
            "run_id", "idempotency_key", name=op.f("uq_research_tasks_run_id_idempotency_key")
        ),
    )
    op.create_index(
        "ix_tasks_available", "research_tasks", ["status", "media", "available_at"], unique=False
    )
    op.create_index("ix_tasks_expiry", "research_tasks", ["status", "lease_until"], unique=False)
    op.create_table(
        "file_records",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("scope_hash", sa.String(length=64), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("byte_length", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("byte_length > 0", name=op.f("ck_file_records_positive_size")),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_file_records_valid_expiry")),
        sa.CheckConstraint(
            "task_id IS NULL OR run_id IS NOT NULL", name=op.f("ck_file_records_task_needs_run")
        ),
        sa.ForeignKeyConstraint(
            ["case_id", "run_id"],
            ["research_runs.case_id", "research_runs.id"],
            name=op.f("fk_file_records_case_id_run_id_research_runs"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["shopping_cases.id"], name=op.f("fk_file_records_case_id_shopping_cases")
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "task_id"],
            ["research_tasks.run_id", "research_tasks.id"],
            name=op.f("fk_file_records_run_id_task_id_research_tasks"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_file_records")),
        sa.UniqueConstraint("case_id", "id", name=op.f("uq_file_records_case_id_id")),
    )
    op.create_index("ix_files_cleanup", "file_records", ["deleted_at", "expires_at"], unique=False)
    op.create_index(
        "ix_files_scope_content",
        "file_records",
        ["case_id", "scope_hash", "content_hash"],
        unique=False,
    )
    op.create_table(
        "price_snapshots",
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("amount", sa.Numeric(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "conditions",
            sa.JSON(none_as_null=True).with_variant(
                postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), "postgresql"
            ),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount >= 0", name=op.f("ck_price_snapshots_amount_nonnegative")),
        sa.ForeignKeyConstraint(
            ["case_id", "run_id", "product_id"],
            ["products.case_id", "products.run_id", "products.id"],
            name=op.f("fk_price_snapshots_case_id_run_id_product_id_products"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_price_snapshots")),
        sa.UniqueConstraint(
            "case_id",
            "run_id",
            "product_id",
            "id",
            name=op.f("uq_price_snapshots_case_id_run_id_product_id_id"),
        ),
    )
    op.create_index(
        "ix_price_snapshots_history",
        "price_snapshots",
        ["case_id", "run_id", "checked_at"],
        unique=False,
    )
    op.create_table(
        "task_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "running",
                "succeeded",
                "failed",
                "timed_out",
                "lease_expired",
                "stopped",
                "pending_reconciliation",
                name="attempt_status",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("request_id", sa.String(), nullable=True),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("receipt_ref", sa.String(), nullable=True),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)",
            name=op.f("ck_task_attempts_finish_only_terminal"),
        ),
        sa.CheckConstraint(
            "(request_id IS NULL) = (dispatched_at IS NULL)",
            name=op.f("ck_task_attempts_dispatch_pair"),
        ),
        sa.CheckConstraint("number > 0", name=op.f("ck_task_attempts_positive_number")),
        sa.ForeignKeyConstraint(
            ["task_id"], ["research_tasks.id"], name=op.f("fk_task_attempts_task_id_research_tasks")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_attempts")),
        sa.UniqueConstraint("request_id", name=op.f("uq_task_attempts_request_id")),
        sa.UniqueConstraint("task_id", "number", name=op.f("uq_task_attempts_task_id_number")),
    )
    op.create_table(
        "task_dependencies",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("depends_on_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "task_id <> depends_on_id", name=op.f("ck_task_dependencies_distinct_dependency")
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "depends_on_id"],
            ["research_tasks.run_id", "research_tasks.id"],
            name=op.f("fk_task_dependencies_run_id_depends_on_id_research_tasks"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "task_id"],
            ["research_tasks.run_id", "research_tasks.id"],
            name=op.f("fk_task_dependencies_run_id_task_id_research_tasks"),
        ),
        sa.PrimaryKeyConstraint("task_id", "depends_on_id", name=op.f("pk_task_dependencies")),
    )
    op.create_index(
        "ix_task_dependencies_upstream", "task_dependencies", ["depends_on_id"], unique=False
    )
    op.create_table(
        "cache_entries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("scope_hash", sa.String(length=64), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("payload", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(state = 'ready' AND payload IS NOT NULL AND observed_at IS NOT NULL AND expires_at IS NOT NULL AND expires_at > observed_at) OR (state <> 'ready' AND payload IS NULL AND observed_at IS NULL AND expires_at IS NULL)",
            name=op.f("ck_cache_entries_complete_result"),
        ),
        sa.CheckConstraint(
            "(state = 'revoked') = (key_hash = 'revoked')",
            name=op.f("ck_cache_entries_scope_marker"),
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'ready', 'uncertain', 'revoked')",
            name=op.f("ck_cache_entries_state"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id", "file_id"],
            ["file_records.case_id", "file_records.id"],
            name=op.f("fk_cache_entries_case_id_file_id_file_records"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["shopping_cases.id"], name=op.f("fk_cache_entries_case_id_shopping_cases")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cache_entries")),
        sa.UniqueConstraint(
            "case_id",
            "scope_hash",
            "key_hash",
            name=op.f("uq_cache_entries_case_id_scope_hash_key_hash"),
        ),
    )
    op.create_index("ix_cache_expiry", "cache_entries", ["expires_at"], unique=False)
    op.create_index("ix_cache_file", "cache_entries", ["file_id"], unique=False)
    op.create_table(
        "evidence_records",
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=True),
        sa.Column("price_id", sa.Uuid(), nullable=True),
        sa.Column("file_id", sa.Uuid(), nullable=True),
        sa.Column("source_evidence_id", sa.Uuid(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "details",
            sa.JSON(none_as_null=True).with_variant(
                postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), "postgresql"
            ),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "price_id IS NULL OR product_id IS NOT NULL",
            name=op.f("ck_evidence_records_price_has_product"),
        ),
        sa.CheckConstraint(
            "source_evidence_id <> id", name=op.f("ck_evidence_records_not_own_source")
        ),
        sa.ForeignKeyConstraint(
            ["case_id", "file_id"],
            ["file_records.case_id", "file_records.id"],
            name=op.f("fk_evidence_records_case_id_file_id_file_records"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id", "run_id", "product_id", "price_id"],
            [
                "price_snapshots.case_id",
                "price_snapshots.run_id",
                "price_snapshots.product_id",
                "price_snapshots.id",
            ],
            name=op.f("fk_evidence_records_case_id_run_id_product_id_price_id_price_snapshots"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id", "run_id", "product_id"],
            ["products.case_id", "products.run_id", "products.id"],
            name=op.f("fk_evidence_records_case_id_run_id_product_id_products"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id", "run_id"],
            ["research_runs.case_id", "research_runs.id"],
            name=op.f("fk_evidence_records_case_id_run_id_research_runs"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id", "source_evidence_id"],
            ["evidence_records.case_id", "evidence_records.id"],
            name=op.f("fk_evidence_records_case_id_source_evidence_id_evidence_records"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evidence_records")),
        sa.UniqueConstraint("case_id", "id", name=op.f("uq_evidence_records_case_id_id")),
    )
    op.create_index(
        "ix_evidence_records_history",
        "evidence_records",
        ["case_id", "run_id", "observed_at"],
        unique=False,
    )


def downgrade() -> None:
    # 仅用于明确授权的回退。删除首版表会同时删除这些表中的数据。
    op.drop_index("ix_evidence_records_history", table_name="evidence_records")
    op.drop_table("evidence_records")
    op.drop_index("ix_cache_file", table_name="cache_entries")
    op.drop_index("ix_cache_expiry", table_name="cache_entries")
    op.drop_table("cache_entries")
    op.drop_index("ix_task_dependencies_upstream", table_name="task_dependencies")
    op.drop_table("task_dependencies")
    op.drop_table("task_attempts")
    op.drop_index("ix_price_snapshots_history", table_name="price_snapshots")
    op.drop_table("price_snapshots")
    op.drop_index("ix_files_scope_content", table_name="file_records")
    op.drop_index("ix_files_cleanup", table_name="file_records")
    op.drop_table("file_records")
    op.drop_index("ix_tasks_expiry", table_name="research_tasks")
    op.drop_index("ix_tasks_available", table_name="research_tasks")
    op.drop_table("research_tasks")
    op.drop_table("products")
    op.drop_table("research_runs")
    op.drop_table("shopping_cases")
