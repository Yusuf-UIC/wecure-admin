"""message read_by_patient: track unread outbound messages per case in the Patient Portal

Revision ID: d4f6b8c0e135
Revises: c3e5a7b9d024
Create Date: 2026-12-09 13:05:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd4f6b8c0e135'
down_revision: Union[str, Sequence[str], None] = 'c3e5a7b9d024'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'messages',
        sa.Column('read_by_patient', sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column('messages', 'read_by_patient')

