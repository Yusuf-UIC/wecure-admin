"""message visible_to_patient

Revision ID: f4ebf0e01fd4
Revises: 16d8fe514934
Create Date: 2026-11-26 11:15:20.159065

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f4ebf0e01fd4'
down_revision: Union[str, Sequence[str], None] = '16d8fe514934'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Flag which messages are patient notifications (shown in the patient portal)."""
    with op.batch_alter_table("messages") as batch:
        batch.add_column(sa.Column("visible_to_patient", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))
    # Existing rows: a message is a patient notification when the audit log recorded it as one.
    op.execute("""
        UPDATE messages SET visible_to_patient = TRUE
        WHERE EXISTS (SELECT 1 FROM audit_log a
                      WHERE a.action = 'patient_notified' AND a.case_id = messages.case_id
                        AND a.detail = messages.subject)
    """)


def downgrade() -> None:
    with op.batch_alter_table("messages") as batch:
        batch.drop_column("visible_to_patient")
