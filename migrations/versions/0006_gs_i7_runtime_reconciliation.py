"""Add durable refresh generations and scheduler-origin work.

Revision ID: gs_i7_0006
Revises: gs_i6_0005
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "gs_i7_0006"
down_revision: str | None = "gs_i6_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID = postgresql.UUID(as_uuid=True)
_TIMESTAMP = postgresql.TIMESTAMP(timezone=True)


def upgrade() -> None:
    """Install the PostgreSQL-owned convergent refresh scheduler."""

    op.create_table(
        "scheduled_refresh",
        sa.Column("scheduled_refresh_id", _UUID, nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("target_kind", sa.Text(), nullable=False),
        sa.Column("repository_id", sa.BigInteger(), nullable=True),
        sa.Column("pull_number", sa.BigInteger(), nullable=True),
        sa.Column("installation_id", sa.BigInteger(), nullable=True),
        sa.Column("requested_generation", sa.BigInteger(), nullable=False),
        sa.Column("materialized_generation", sa.BigInteger(), nullable=False),
        sa.Column("settled_generation", sa.BigInteger(), nullable=False),
        sa.Column("next_due_at", _TIMESTAMP, nullable=False),
        sa.Column("not_before_at", _TIMESTAMP, nullable=False),
        sa.Column(
            "version", sa.BigInteger(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("last_success_at", _TIMESTAMP, nullable=True),
        sa.Column(
            "created_at",
            _TIMESTAMP,
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            _TIMESTAMP,
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("scheduled_refresh_id", name="pk_scheduled_refresh"),
        sa.CheckConstraint("provider = 'github'", name="ck_scheduled_refresh_provider"),
        sa.CheckConstraint(
            "target_kind IN ('PULL_REQUEST', 'REPOSITORY', 'AUTHORIZATION')",
            name="ck_scheduled_refresh_target_kind_inventory",
        ),
        sa.CheckConstraint(
            "(target_kind = 'PULL_REQUEST' AND repository_id > 0 "
            "AND pull_number > 0 AND installation_id IS NULL) OR "
            "(target_kind = 'REPOSITORY' AND repository_id > 0 "
            "AND pull_number IS NULL AND installation_id IS NULL) OR "
            "(target_kind = 'AUTHORIZATION' AND repository_id IS NULL "
            "AND pull_number IS NULL AND installation_id > 0)",
            name="ck_scheduled_refresh_target_shape",
        ),
        sa.CheckConstraint(
            "settled_generation >= 0 "
            "AND settled_generation <= materialized_generation "
            "AND materialized_generation <= requested_generation",
            name="ck_scheduled_refresh_generation_order",
        ),
        sa.CheckConstraint("version >= 0", name="ck_scheduled_refresh_version"),
    )
    op.create_index(
        "uq_scheduled_refresh_pull_request_target",
        "scheduled_refresh",
        ["provider", "repository_id", "pull_number"],
        unique=True,
        postgresql_where=sa.text("target_kind = 'PULL_REQUEST'"),
    )
    op.create_index(
        "uq_scheduled_refresh_repository_target",
        "scheduled_refresh",
        ["provider", "repository_id"],
        unique=True,
        postgresql_where=sa.text("target_kind = 'REPOSITORY'"),
    )
    op.create_index(
        "uq_scheduled_refresh_authorization_target",
        "scheduled_refresh",
        ["provider", "installation_id"],
        unique=True,
        postgresql_where=sa.text("target_kind = 'AUTHORIZATION'"),
    )
    op.create_index(
        "ix_scheduled_refresh_due",
        "scheduled_refresh",
        ["next_due_at", "not_before_at", "settled_generation"],
        unique=False,
    )

    op.alter_column("work_record", "delivery_id", existing_type=_UUID, nullable=True)
    op.add_column(
        "work_record", sa.Column("scheduled_refresh_id", _UUID, nullable=True)
    )
    op.add_column(
        "work_record", sa.Column("refresh_generation", sa.BigInteger(), nullable=True)
    )
    op.create_foreign_key(
        "fk_work_record_scheduled_refresh",
        "work_record",
        "scheduled_refresh",
        ["scheduled_refresh_id"],
        ["scheduled_refresh_id"],
    )
    op.create_check_constraint(
        "ck_work_record_origin_exactly_one",
        "work_record",
        "(delivery_id IS NOT NULL AND scheduled_refresh_id IS NULL "
        "AND refresh_generation IS NULL) OR "
        "(delivery_id IS NULL AND scheduled_refresh_id IS NOT NULL "
        "AND refresh_generation IS NOT NULL AND refresh_generation >= 0)",
    )
    op.create_unique_constraint(
        "uq_work_record_scheduler_generation",
        "work_record",
        ["scheduled_refresh_id", "refresh_generation"],
    )


def downgrade() -> None:
    """Remove GS-I7 scheduler state while preserving all delivery-origin history."""

    op.execute(
        "DELETE FROM work_attempt WHERE work_record_id IN "
        "(SELECT work_record_id FROM work_record WHERE delivery_id IS NULL)"
    )
    op.execute("DELETE FROM work_record WHERE delivery_id IS NULL")
    op.drop_constraint(
        "uq_work_record_scheduler_generation", "work_record", type_="unique"
    )
    op.drop_constraint(
        "ck_work_record_origin_exactly_one", "work_record", type_="check"
    )
    op.drop_constraint(
        "fk_work_record_scheduled_refresh", "work_record", type_="foreignkey"
    )
    op.drop_column("work_record", "refresh_generation")
    op.drop_column("work_record", "scheduled_refresh_id")
    op.alter_column("work_record", "delivery_id", existing_type=_UUID, nullable=False)

    op.drop_index("ix_scheduled_refresh_due", table_name="scheduled_refresh")
    op.drop_index(
        "uq_scheduled_refresh_authorization_target", table_name="scheduled_refresh"
    )
    op.drop_index(
        "uq_scheduled_refresh_repository_target", table_name="scheduled_refresh"
    )
    op.drop_index(
        "uq_scheduled_refresh_pull_request_target", table_name="scheduled_refresh"
    )
    op.drop_table("scheduled_refresh")
