"""Give every mailbox a SCIM id

Revision ID: c4d2e6f8a1b3
Revises: a7d3e9c41b58
Create Date: 2026-12-03 12:00:00.000000

SCIM clients refer to users by an id that never changes or gets reused.
Existing mailboxes get one too, so an identity provider can link them.
"""

import uuid

from alembic import op
import sqlalchemy as sa

revision = 'c4d2e6f8a1b3'
down_revision = 'a7d3e9c41b58'
branch_labels = None
depends_on = None

BATCH_SIZE = 500


def _email_type(connection):
    """ MySQL and MariaDB need matching collations for a foreign key. """
    if connection.dialect.name not in {'mysql', 'mariadb'}:
        return sa.String(255)
    collation = connection.scalar(sa.text(
        "SELECT COLLATION_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()"
        " AND TABLE_NAME = 'user' AND COLUMN_NAME = 'email'"))
    return sa.String(255, collation=collation)


def upgrade():
    scim_user = op.create_table(
        'scim_user',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('user_email', _email_type(op.get_bind()), nullable=False),
        sa.Column('external_id', sa.String(255), nullable=True),
        sa.ForeignKeyConstraint(['user_email'], ['user.email'], name='scim_user_user_email_fkey', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name='scim_user_pkey'),
        sa.UniqueConstraint('user_email', name='scim_user_user_email_key'),
    )
    user = sa.table('user', sa.column('email'))
    emails = op.get_bind().execute(sa.select(user.c.email)).scalars().all()
    for start in range(0, len(emails), BATCH_SIZE):
        op.bulk_insert(scim_user, [
            {'id': str(uuid.uuid4()), 'user_email': email, 'external_id': None}
            for email in emails[start:start + BATCH_SIZE]
        ])


def downgrade():
    op.drop_table('scim_user')
