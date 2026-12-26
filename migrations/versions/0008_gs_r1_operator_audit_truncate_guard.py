"""Reject TRUNCATE on the operator audit history.

The gs_i8_0007 trigger rejects UPDATE and DELETE only. The table owner can still
disable triggers, so this guards against accidents, not against the owner.

Downgrading below gs_i8_0007 drops operator_audit_event with every row in it.
Export that table first if the history matters.

Revision ID: gs_r1_0008
Revises: gs_i8_0007
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "gs_r1_0008"
down_revision: str | None = "gs_i8_0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Extend the append-only rule to TRUNCATE."""
    op.execute(
        """
        CREATE TRIGGER trg_operator_audit_event_reject_truncate
        BEFORE TRUNCATE ON operator_audit_event
        FOR EACH STATEMENT
        EXECUTE FUNCTION gs_i1_reject_append_only_mutation()
        """
    )


def downgrade() -> None:
    """Remove only this guard; the audit rows stay."""
    op.execute(
        "DROP TRIGGER trg_operator_audit_event_reject_truncate ON operator_audit_event"
    )
