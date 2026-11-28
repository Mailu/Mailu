"""Store config values as text instead of VARCHAR(255)

Revision ID: a7d3e9c41b58
Revises: f3b9c2d7e8a1
Create Date: 2026-11-28 13:30:00.000000

The quarantine summary state keeps one entry per mailbox in a single config
value, which overflowed VARCHAR(255) on MariaDB and PostgreSQL.
"""

from alembic import op
import sqlalchemy as sa

revision = 'a7d3e9c41b58'
down_revision = 'f3b9c2d7e8a1'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('config') as batch:
        batch.alter_column('value', existing_type=sa.String(length=255), type_=sa.Text())


def downgrade():
    # Values longer than 255 characters would not fit; drop them first.
    op.execute(sa.text('DELETE FROM config WHERE LENGTH(value) > 255'))
    with op.batch_alter_table('config') as batch:
        batch.alter_column('value', existing_type=sa.Text(), type_=sa.String(length=255))
