"""call_sessions: encrypted audio/video call tracking (coordinator calls vs paid consultations)

Revision ID: f6b8d0e2a357
Revises: e5a7c9d1f246
Create Date: 2026-12-09 17:52:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f6b8d0e2a357'
down_revision: Union[str, Sequence[str], None] = 'e5a7c9d1f246'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'call_sessions',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('case_id', sa.Integer(), sa.ForeignKey('cases.id'), nullable=False),
        sa.Column('consultation_id', sa.Integer(), sa.ForeignKey('consultations.id'), nullable=True),
        sa.Column('call_type', sa.String(length=30), nullable=False, server_default='coordinator_call'),
        sa.Column('mode', sa.String(length=10), nullable=False, server_default='video'),
        sa.Column('room_name', sa.String(length=80), nullable=False),
        sa.Column('initiated_by_role', sa.String(length=30), nullable=False, server_default='coordinator'),
        sa.Column('initiated_by_user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False, server_default='ringing'),
        sa.Column('scheduled_at', sa.DateTime(), nullable=True),
        sa.Column('started_at', sa.DateTime(), nullable=True),
        sa.Column('ended_at', sa.DateTime(), nullable=True),
        sa.Column('duration_seconds', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('outcome_notes', sa.Text(), nullable=False, server_default=''),
        sa.Column('internal_notes', sa.Text(), nullable=False, server_default=''),
        sa.Column('recording_enabled', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    op.create_index(op.f('ix_call_sessions_case_id'), 'call_sessions', ['case_id'])
    op.create_index(op.f('ix_call_sessions_room_name'), 'call_sessions', ['room_name'], unique=True)


def downgrade() -> None:
    op.drop_index(op.f('ix_call_sessions_room_name'), table_name='call_sessions')
    op.drop_index(op.f('ix_call_sessions_case_id'), table_name='call_sessions')
    op.drop_table('call_sessions')

