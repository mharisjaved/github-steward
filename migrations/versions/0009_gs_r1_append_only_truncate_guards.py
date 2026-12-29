"""Reject TRUNCATE on every append-only table.

gs_r1_0008 did this for the operator audit history only. The table owner can still
disable triggers, so this guards against accidents, not against the owner.

Revision ID: gs_r1_0009
Revises: gs_r1_0008
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "gs_r1_0009"
down_revision: str | None = "gs_r1_0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "delivery_inbox",
    "canonical_observation",
    "analysis_view",
    "analysis_view_observation",
    "audit_event",
    "preparedness_profile",
    "preparedness_assessment",
    "preparedness_assessment_evidence",
    "installation_observation",
    "security_event",
)


def upgrade() -> None:
    """Extend the append-only rule to TRUNCATE."""
    for table in TABLES:
        op.execute(
            f"""
            CREATE TRIGGER trg_{table}_reject_truncate
            BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT
            EXECUTE FUNCTION gs_i1_reject_append_only_mutation()
            """
        )


def downgrade() -> None:
    """Remove only these guards; the rows stay."""
    for table in TABLES:
        op.execute(f"DROP TRIGGER trg_{table}_reject_truncate ON {table}")
