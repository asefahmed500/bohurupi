"""AI agent platform tables: definitions, runs, steps, approvals, memory, rules, audit

Revision ID: d4e1f8a9b3c5
Revises: c3d9e7f1a2b4
Idempotent (create_all may already have created these tables in dev).
"""
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "d4e1f8a9b3c5"
down_revision: str | None = "c3d9e7f1a2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STRING = sqlmodel.sql.sqltypes.AutoString
JSON = sa.JSON()


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    existing = _tables()

    if "agentdefinition" not in existing:
        op.create_table(
            "agentdefinition",
            sa.Column("slug", STRING, nullable=False),
            sa.Column("name", STRING, nullable=False),
            sa.Column("description", STRING, nullable=False),
            sa.Column("category", STRING, nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("system_prompt", STRING, nullable=False),
            sa.Column("allowed_roles", JSON, nullable=True),
            sa.Column("allowed_tools", JSON, nullable=True),
            sa.Column("autonomy_mode", STRING, nullable=False),
            sa.Column("status", STRING, nullable=False),
            sa.Column("max_steps", sa.Integer(), nullable=False),
            sa.Column("timeout_s", sa.Integer(), nullable=False),
            sa.Column("model_name", STRING, nullable=False),
            sa.Column("config", JSON, nullable=True),
            sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("slug"),
        )

    if "agentrun" not in existing:
        op.create_table(
            "agentrun",
            sa.Column("id", STRING, nullable=False),
            sa.Column("agent_slug", STRING, nullable=False),
            sa.Column("parent_run_id", STRING, nullable=True),
            sa.Column("user_id", STRING, nullable=False),
            sa.Column("user_role", STRING, nullable=False),
            sa.Column("autonomy_mode", STRING, nullable=False),
            sa.Column("goal", STRING, nullable=False),
            sa.Column("understood_intent", STRING, nullable=False),
            sa.Column("status", STRING, nullable=False),
            sa.Column("plan", JSON, nullable=True),
            sa.Column("accessed_resources", JSON, nullable=True),
            sa.Column("actions_taken", JSON, nullable=True),
            sa.Column("shared_context", JSON, nullable=True),
            sa.Column("result_summary", STRING, nullable=False),
            sa.Column("result_data", JSON, nullable=True),
            sa.Column("error", STRING, nullable=True),
            sa.Column("model_used", STRING, nullable=False),
            sa.Column("tokens_used", sa.Integer(), nullable=False),
            sa.Column("cost_usd", sa.Float(), nullable=False),
            sa.Column("retry_count", sa.Integer(), nullable=False),
            sa.Column("idempotency_key", STRING, nullable=True),
            sa.Column("started_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
            sa.Column("finished_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
            sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        for col in ("agent_slug", "parent_run_id", "user_id", "idempotency_key", "created_at"):
            with op.batch_alter_table("agentrun", schema=None) as b:
                b.create_index(f"ix_agentrun_{col}", [col])
    else:
        run_cols = _columns("agentrun")
        if "shared_context" not in run_cols:
            with op.batch_alter_table("agentrun", schema=None) as b:
                b.add_column(sa.Column("shared_context", JSON, nullable=True))
        if "model_used" not in run_cols:
            with op.batch_alter_table("agentrun", schema=None) as b:
                b.add_column(sa.Column("model_used", STRING, nullable=False, server_default=""))

    if "agentstep" not in existing:
        op.create_table(
            "agentstep",
            sa.Column("id", STRING, nullable=False),
            sa.Column("run_id", STRING, nullable=False),
            sa.Column("step_index", sa.Integer(), nullable=False),
            sa.Column("step_type", STRING, nullable=False),
            sa.Column("agent_slug", STRING, nullable=False),
            sa.Column("tool_name", STRING, nullable=True),
            sa.Column("input_data", JSON, nullable=True),
            sa.Column("output_data", JSON, nullable=True),
            sa.Column("status", STRING, nullable=False),
            sa.Column("error", STRING, nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=False),
            sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.ForeignKeyConstraint(["run_id"], ["agentrun.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        with op.batch_alter_table("agentstep", schema=None) as b:
            b.create_index("ix_agentstep_run_id", ["run_id"])

    if "agentapproval" not in existing:
        op.create_table(
            "agentapproval",
            sa.Column("id", STRING, nullable=False),
            sa.Column("run_id", STRING, nullable=False),
            sa.Column("step_id", STRING, nullable=True),
            sa.Column("agent_slug", STRING, nullable=False),
            sa.Column("tool_name", STRING, nullable=False),
            sa.Column("action_summary", STRING, nullable=False),
            sa.Column("arguments", JSON, nullable=True),
            sa.Column("requested_by_user_id", STRING, nullable=False),
            sa.Column("required_role", STRING, nullable=False),
            sa.Column("status", STRING, nullable=False),
            sa.Column("decided_by_user_id", STRING, nullable=True),
            sa.Column("decision_note", STRING, nullable=False),
            sa.Column("expires_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.Column("decided_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
            sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.ForeignKeyConstraint(["run_id"], ["agentrun.id"]),
            sa.ForeignKeyConstraint(["step_id"], ["agentstep.id"]),
            sa.ForeignKeyConstraint(["requested_by_user_id"], ["user.id"]),
            sa.ForeignKeyConstraint(["decided_by_user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        for col in ("run_id", "step_id", "requested_by_user_id", "created_at"):
            with op.batch_alter_table("agentapproval", schema=None) as b:
                b.create_index(f"ix_agentapproval_{col}", [col])

    if "agentmemory" not in existing:
        op.create_table(
            "agentmemory",
            sa.Column("id", STRING, nullable=False),
            sa.Column("scope", STRING, nullable=False),
            sa.Column("owner_id", STRING, nullable=False),
            sa.Column("agent_slug", STRING, nullable=False),
            sa.Column("key", STRING, nullable=False),
            sa.Column("value", JSON, nullable=True),
            sa.Column("expires_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
            sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        for col in ("owner_id", "agent_slug", "key"):
            with op.batch_alter_table("agentmemory", schema=None) as b:
                b.create_index(f"ix_agentmemory_{col}", [col])

    if "agentautomationrule" not in existing:
        op.create_table(
            "agentautomationrule",
            sa.Column("id", STRING, nullable=False),
            sa.Column("name", STRING, nullable=False),
            sa.Column("agent_slug", STRING, nullable=False),
            sa.Column("trigger_type", STRING, nullable=False),
            sa.Column("trigger_config", JSON, nullable=True),
            sa.Column("goal_template", STRING, nullable=False),
            sa.Column("autonomy_mode", STRING, nullable=False),
            sa.Column("owner_id", STRING, nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("last_run_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
            sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.ForeignKeyConstraint(["owner_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        for col in ("agent_slug", "owner_id"):
            with op.batch_alter_table("agentautomationrule", schema=None) as b:
                b.create_index(f"ix_agentautomationrule_{col}", [col])

    if "agentauditevent" not in existing:
        op.create_table(
            "agentauditevent",
            sa.Column("id", STRING, nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("run_id", STRING, nullable=True),
            sa.Column("user_id", STRING, nullable=False),
            sa.Column("user_role", STRING, nullable=False),
            sa.Column("agent_slug", STRING, nullable=False),
            sa.Column("action", STRING, nullable=False),
            sa.Column("resource", STRING, nullable=False),
            sa.Column("outcome", STRING, nullable=False),
            sa.Column("details", JSON, nullable=True),
            sa.Column("prev_hash", STRING, nullable=False),
            sa.Column("event_hash", STRING, nullable=False),
            sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        for col in ("run_id", "user_id", "agent_slug", "event_hash", "created_at"):
            with op.batch_alter_table("agentauditevent", schema=None) as b:
                b.create_index(f"ix_agentauditevent_{col}", [col])
        with op.batch_alter_table("agentauditevent", schema=None) as b:
            b.create_index("ix_agentauditevent_seq", ["seq"], unique=True)
    else:
        audit_cols = _columns("agentauditevent")
        if "seq" not in audit_cols:
            with op.batch_alter_table("agentauditevent", schema=None) as b:
                b.add_column(sa.Column("seq", sa.Integer(), nullable=False, server_default="0"))
            conn = op.get_bind()
            rows = conn.execute(
                sa.text("SELECT id FROM agentauditevent ORDER BY created_at ASC, id ASC")
            ).fetchall()
            for idx, (row_id,) in enumerate(rows, start=1):
                conn.execute(
                    sa.text("UPDATE agentauditevent SET seq = :seq WHERE id = :id"),
                    {"seq": idx, "id": row_id},
                )
            with op.batch_alter_table("agentauditevent", schema=None) as b:
                b.create_index("ix_agentauditevent_seq", ["seq"], unique=True)


def downgrade() -> None:
    for name in (
        "agentauditevent",
        "agentautomationrule",
        "agentmemory",
        "agentapproval",
        "agentstep",
        "agentrun",
        "agentdefinition",
    ):
        if name in _tables():
            op.drop_table(name)
