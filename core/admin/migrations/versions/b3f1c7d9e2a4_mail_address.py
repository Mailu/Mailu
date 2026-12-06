"""Keep user and alias addresses in one namespace

Revision ID: b3f1c7d9e2a4
Revises: a7d3e9c41b58
Create Date: 2026-11-29 12:00:00.000000

Users and aliases have separate primary keys, so both could own the same
address (#2716). The mail_address table holds one row per address, and each
user and alias references its row with a matching type. The upgrade refuses
to run while an address is both a user and an alias.
"""

from alembic import op
import sqlalchemy as sa

revision = 'b3f1c7d9e2a4'
down_revision = 'a7d3e9c41b58'
branch_labels = None
depends_on = None

user = sa.table('user', sa.column('email'))
alias = sa.table('alias', sa.column('email'))
mail_address = sa.table('mail_address', sa.column('email'), sa.column('address_type'))


def _string(connection, length):
    """ MySQL and MariaDB need matching collations for a foreign key. """
    if connection.dialect.name not in {'mysql', 'mariadb'}:
        return sa.String(length)
    collation = connection.scalar(sa.text(
        "SELECT COLLATION_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()"
        " AND TABLE_NAME = 'user' AND COLUMN_NAME = 'email'"))
    return sa.String(length, collation=collation)


def upgrade():
    connection = op.get_bind()
    # MySQL commits DDL straight away, so check before changing anything.
    collisions = connection.scalars(
        sa.select(user.c.email).join(alias, user.c.email == alias.c.email).order_by(user.c.email).limit(21)
    ).all()
    if collisions:
        listing = '\n'.join(f'  {email}' for email in collisions[:20])
        more = '\n  ...' if len(collisions) > 20 else ''
        raise RuntimeError(
            'These addresses exist as both a user and an alias:\n'
            f'{listing}{more}\nRemove or rename the user or the alias, then retry.'
        )

    email_type, address_type = _string(connection, 255), _string(connection, 5)
    op.create_table(
        'mail_address',
        sa.Column('email', email_type, nullable=False),
        sa.Column('address_type', address_type, nullable=False),
        sa.CheckConstraint("address_type IN ('user', 'alias')", name='mail_address_type_check'),
        sa.PrimaryKeyConstraint('email', name='mail_address_pkey'),
        sa.UniqueConstraint('email', 'address_type', name='mail_address_email_type_key'),
    )
    for table, kind in ((user, 'user'), (alias, 'alias')):
        connection.execute(mail_address.insert().from_select(
            ['email', 'address_type'], sa.select(table.c.email, sa.literal(kind))))
        with op.batch_alter_table(kind) as batch:
            batch.add_column(sa.Column('address_type', address_type, nullable=False, server_default=kind))
            batch.create_check_constraint(f'{kind}_address_type_check', f"address_type = '{kind}'")
            batch.create_foreign_key(f'{kind}_mail_address_fkey', 'mail_address',
                                     ['email', 'address_type'], ['email', 'address_type'])


def downgrade():
    for kind in ('user', 'alias'):
        with op.batch_alter_table(kind) as batch:
            batch.drop_constraint(f'{kind}_mail_address_fkey', type_='foreignkey')
            batch.drop_constraint(f'{kind}_address_type_check', type_='check')
            batch.drop_column('address_type')
    op.drop_table('mail_address')
