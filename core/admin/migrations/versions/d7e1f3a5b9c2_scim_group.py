"""Remember which aliases are SCIM groups

Revision ID: d7e1f3a5b9c2
Revises: c4d2e6f8a1b3
Create Date: 2026-12-04 12:00:00.000000

Only aliases created through SCIM are groups, so there is nothing to backfill.
"""

from alembic import op
import sqlalchemy as sa

revision = 'd7e1f3a5b9c2'
down_revision = 'c4d2e6f8a1b3'
branch_labels = None
depends_on = None


def _email_type(connection):
    """ MySQL and MariaDB need matching collations for a foreign key. """
    if connection.dialect.name not in {'mysql', 'mariadb'}:
        return sa.String(255)
    collation = connection.scalar(sa.text(
        "SELECT COLLATION_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()"
        " AND TABLE_NAME = 'alias' AND COLUMN_NAME = 'email'"))
    return sa.String(255, collation=collation)


def upgrade():
    op.create_table(
        'scim_group',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('alias_email', _email_type(op.get_bind()), nullable=False),
        sa.Column('external_id', sa.String(255), nullable=True),
        sa.ForeignKeyConstraint(['alias_email'], ['alias.email'], name='scim_group_alias_email_fkey', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name='scim_group_pkey'),
        sa.UniqueConstraint('alias_email', name='scim_group_alias_email_key'),
    )


def downgrade():
    op.drop_table('scim_group')
