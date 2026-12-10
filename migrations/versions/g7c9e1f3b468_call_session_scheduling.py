"""call_session scheduling: schedule_status, reschedule_note, agenda for call negotiation

Revision ID: g7c9e1f3b468
Revises: f6b8d0e2a357
Create Date: 2026-12-10 14:18:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'g7c9e1f3b468'
down_revision: Union[str, Sequence[str], None] = 'f6b8d0e2a357'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('call_sessions', sa.Column('schedule_status', sa.String(length=30), nullable=False, server_default=''))
    op.add_column('call_sessions', sa.Column('reschedule_note', sa.Text(), nullable=False, server_default=''))
    op.add_column('call_sessions', sa.Column('agenda', sa.String(length=300), nullable=False, server_default=''))


def downgrade() -> None:
    op.drop_column('call_sessions', 'agenda')
    op.drop_column('call_sessions', 'reschedule_note')
    op.drop_column('call_sessions', 'schedule_status')

