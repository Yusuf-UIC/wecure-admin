"""online payments: how each payment was made (manual by finance, or online by the patient)

Revision ID: b2d4f6a8c013
Revises: a7c3e9d21b44
Create Date: 2026-12-03 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b2d4f6a8c013'
down_revision: Union[str, Sequence[str], None] = 'a7c3e9d21b44'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('payments', sa.Column('method', sa.String(length=20), server_default='manual', nullable=False))


def downgrade() -> None:
    op.drop_column('payments', 'method')
