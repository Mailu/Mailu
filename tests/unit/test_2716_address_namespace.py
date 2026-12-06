"""A user and an alias must not own the same address (#2716)."""

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from mailu import models

MIGRATION = (
    pathlib.Path(models.__file__).resolve().parent.parent
    / 'migrations' / 'versions' / 'b3f1c7d9e2a4_mail_address.py'
)


@pytest.fixture
def domain(app):
    models.db.session.add(models.Domain(name='example.com'))
    models.db.session.commit()


def _user(email='alice@example.com'):
    user = models.User(email=email)
    user.set_password('password')
    return user


def _alias(email='alice@example.com'):
    return models.Alias(email=email, destination=['bob@example.org'])


@pytest.mark.parametrize('first, second', [(_user, _alias), (_alias, _user)])
def test_address_has_one_owner(domain, first, second):
    models.db.session.add(first())
    models.db.session.commit()
    models.db.session.add(second('Alice@example.com'))
    with pytest.raises(models.AddressConflict):
        models.db.session.commit()
    models.db.session.rollback()


def test_deleting_an_owner_frees_the_address(domain):
    user = _user()
    models.db.session.add(user)
    models.db.session.commit()
    models.db.session.delete(user)
    models.db.session.commit()
    models.db.session.add(_alias())
    models.db.session.commit()
    assert models.db.session.get(models.MailAddress, 'alice@example.com').address_type == 'alias'


def test_api_refuses_user_with_alias_address(domain, client):
    models.db.session.add(_alias())
    models.db.session.commit()
    response = client.post('/api/v1/user', headers={'Authorization': 'Bearer not-empty'},
                           json={'email': 'alice@example.com', 'raw_password': 'password'})
    assert response.status_code == 409


def test_config_import_refuses_alias_with_user_address(app, tmp_path):
    runner = app.test_cli_runner()
    config = (
        'domain: [{name: example.com}]\n'
        'user: [{email: alice@example.com, password: "{BLF-CRYPT}x"}]\n'
        'alias: [{email: alice@example.com, destination: [bob@example.org]}]\n'
    )
    source = tmp_path / 'config.yaml'
    source.write_text(config)
    result = runner.invoke(args=['mailu', 'config-import', str(source)])
    assert result.exit_code != 0
    assert 'AddressConflict' in result.output
    models.db.session.rollback()
    assert models.User.query.count() == 0


def _migrate(engine, *rows):
    with engine.begin() as conn:
        conn.exec_driver_sql('CREATE TABLE user (email VARCHAR(255) PRIMARY KEY)')
        conn.exec_driver_sql('CREATE TABLE alias (email VARCHAR(255) PRIMARY KEY)')
        for statement in rows:
            conn.exec_driver_sql(statement)
    spec = importlib.util.spec_from_file_location('mig_2716', MIGRATION)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.connect() as conn:
        migration.op = Operations(MigrationContext.configure(conn))
        with conn.begin():
            migration.upgrade()
        return conn.exec_driver_sql('SELECT email, address_type FROM mail_address ORDER BY email').all()


def test_migration_registers_existing_addresses():
    engine = sa.create_engine('sqlite://')
    rows = _migrate(engine, "INSERT INTO user VALUES ('a@example.com')",
                    "INSERT INTO alias VALUES ('b@example.com')")
    assert rows == [('a@example.com', 'user'), ('b@example.com', 'alias')]


def test_migration_lists_collisions():
    engine = sa.create_engine('sqlite://')
    with pytest.raises(RuntimeError, match='a@example.com'):
        _migrate(engine, "INSERT INTO user VALUES ('a@example.com')",
                 "INSERT INTO alias VALUES ('a@example.com')")
    assert 'mail_address' not in sa.inspect(engine).get_table_names()
