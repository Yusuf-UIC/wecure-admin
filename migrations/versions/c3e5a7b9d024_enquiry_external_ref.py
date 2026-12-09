"""enquiry external_ref: the sender's id for an enquiry (e.g. the website case id), unique, so a
resend of the same website case returns the existing case instead of creating a second one

Revision ID: c3e5a7b9d024
Revises: b2d4f6a8c013
Create Date: 2026-12-08 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c3e5a7b9d024'
down_revision: Union[str, Sequence[str], None] = 'b2d4f6a8c013'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('enquiries', sa.Column('external_ref', sa.String(length=64), nullable=True))
    op.create_index(op.f('ix_enquiries_external_ref'), 'enquiries', ['external_ref'], unique=True)


def downgrade() -> None:
    op.drop_index(op.f('ix_enquiries_external_ref'), table_name='enquiries')
    op.drop_column('enquiries', 'external_ref')
