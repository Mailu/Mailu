"""Record how the session that created a credential signed in

Revision ID: e9b3d5f7a1c4
Revises: a7d3e9c41b58
Create Date: 2026-12-15 12:00:00.000000

Mailboxes that cannot use their password only accept app tokens and OAuth2
grants created by a session that signed in without one. Existing ones stay empty,
which counts as a password sign-in.
"""

from alembic import op
import sqlalchemy as sa

revision = 'e9b3d5f7a1c4'
down_revision = 'a7d3e9c41b58'
branch_labels = None
depends_on = None

TABLES = ('token', 'oauth2_authorization_code', 'oauth2_grant')


def upgrade():
    for table in TABLES:
        with op.batch_alter_table(table) as batch_op:
            batch_op.add_column(sa.Column('auth_method', sa.String(32), nullable=True))


def downgrade():
    for table in TABLES:
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_column('auth_method')
