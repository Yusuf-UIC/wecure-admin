"""security hardening: lockout counters, expiring activation links, append-only audit log

Revision ID: a7c3e9d21b44
Revises: 5cbc9904d01f
Create Date: 2026-12-01 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7c3e9d21b44'
down_revision: Union[str, Sequence[str], None] = '5cbc9904d01f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The audit trail can only grow: any UPDATE, DELETE or TRUNCATE on audit_log fails, for every database
# role that is not a superuser bypassing triggers. Changing history needs a deliberate migration.
AUDIT_GUARD = """
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only (% blocked)', TG_OP;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS audit_log_no_change ON audit_log;
CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();
DROP TRIGGER IF EXISTS audit_log_no_truncate ON audit_log;
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_log_append_only();
"""


def upgrade() -> None:
    op.add_column('users', sa.Column('failed_logins', sa.Integer(), server_default='0', nullable=False))
    op.add_column('users', sa.Column('locked_until', sa.DateTime(), nullable=True))
    op.add_column('users', sa.Column('last_login_at', sa.DateTime(), nullable=True))
    op.add_column('users', sa.Column('password_changed_at', sa.DateTime(), nullable=True))
    op.add_column('patients', sa.Column('activation_expires_at', sa.DateTime(), nullable=True))
    op.add_column('patients', sa.Column('failed_logins', sa.Integer(), server_default='0', nullable=False))
    op.add_column('patients', sa.Column('locked_until', sa.DateTime(), nullable=True))
    op.add_column('audit_log', sa.Column('ip', sa.String(length=64), server_default='', nullable=False))
    # Links already issued keep working for the normal validity period from now.
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("UPDATE patients SET activation_expires_at = (now() at time zone 'utc') + interval '72 hours' "
                   "WHERE activation_token <> ''")
        op.execute(AUDIT_GUARD)
    else:
        op.execute("UPDATE patients SET activation_expires_at = datetime('now', '+72 hours') "
                   "WHERE activation_token <> ''")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS audit_log_no_change ON audit_log")
        op.execute("DROP TRIGGER IF EXISTS audit_log_no_truncate ON audit_log")
        op.execute("DROP FUNCTION IF EXISTS audit_log_append_only()")
    op.drop_column('audit_log', 'ip')
    op.drop_column('patients', 'locked_until')
    op.drop_column('patients', 'failed_logins')
    op.drop_column('patients', 'activation_expires_at')
    op.drop_column('users', 'password_changed_at')
    op.drop_column('users', 'last_login_at')
    op.drop_column('users', 'locked_until')
    op.drop_column('users', 'failed_logins')
