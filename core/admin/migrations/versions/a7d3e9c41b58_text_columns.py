"""Store config values and address lists as text

Revision ID: a7d3e9c41b58
Revises: da2450b982af
Create Date: 2026-11-28 13:30:00.000000

The quarantine summary state keeps one entry per mailbox in a single config
value, which overflowed VARCHAR(255) on MariaDB and PostgreSQL. The models
allow 4096 characters for forwarding destinations, alias destinations and
token IPs, but the migrations created them shorter. Fetch folders use the
same list type, so they become text as well.
"""

from alembic import op
import sqlalchemy as sa

revision = 'a7d3e9c41b58'
down_revision = 'da2450b982af'
branch_labels = None
depends_on = None

# table, column, previous length, nullable
COLUMNS = [
    ('config', 'value', 255, True),
    ('user', 'forward_destination', 255, True),
    ('alias', 'destination', 1023, False),
    ('token', 'ip', 255, True),
    ('fetch', 'folders', 4096, True),
]


def upgrade():
    for table, column, length, nullable in COLUMNS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column(column, existing_type=sa.String(length=length),
                               existing_nullable=nullable, type_=sa.Text())


def downgrade():
    # Config values longer than 255 characters would not fit; drop them first.
    op.execute(sa.text('DELETE FROM config WHERE LENGTH(value) > 255'))
    for table, column, length, nullable in COLUMNS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column(column, existing_type=sa.Text(),
                               existing_nullable=nullable, type_=sa.String(length=length))
