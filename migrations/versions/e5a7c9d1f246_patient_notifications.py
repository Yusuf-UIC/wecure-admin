"""patient_notifications: persistent notification center feed for the Patient Portal

Revision ID: e5a7c9d1f246
Revises: d4f6b8c0e135
Create Date: 2026-12-09 16:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e5a7c9d1f246'
down_revision: Union[str, Sequence[str], None] = 'd4f6b8c0e135'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'patient_notifications',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('patient_id', sa.Integer(), sa.ForeignKey('patients.id'), nullable=False),
        sa.Column('case_id', sa.Integer(), sa.ForeignKey('cases.id'), nullable=True),
        sa.Column('case_ref', sa.String(length=30), nullable=False, server_default=''),
        sa.Column('event_type', sa.String(length=40), nullable=False, server_default='info'),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('body', sa.String(length=500), nullable=False, server_default=''),
        sa.Column('link_tab', sa.String(length=30), nullable=False, server_default='dashboard'),
        sa.Column('is_read', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    op.create_index(op.f('ix_patient_notifications_patient_id'), 'patient_notifications', ['patient_id'])
    op.create_index(op.f('ix_patient_notifications_case_id'), 'patient_notifications', ['case_id'])


def downgrade() -> None:
    op.drop_index(op.f('ix_patient_notifications_case_id'), table_name='patient_notifications')
    op.drop_index(op.f('ix_patient_notifications_patient_id'), table_name='patient_notifications')
    op.drop_table('patient_notifications')

