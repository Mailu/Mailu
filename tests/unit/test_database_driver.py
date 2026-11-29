import flask
import pytest

from mailu import configuration


def _database_uri(monkeypatch, **env):
    for name in ('DB_FLAVOR', 'SQLALCHEMY_DATABASE_URI'):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    config = configuration.ConfigManager()
    config.init_app(flask.Flask(__name__))
    return config.config['SQLALCHEMY_DATABASE_URI']


def test_mysql_flavor_uses_pymysql(monkeypatch):
    uri = _database_uri(monkeypatch, DB_FLAVOR='mysql', DB_USER='mailu', DB_PW='pw', DB_HOST='db', DB_NAME='mailu')
    assert uri.startswith('mysql+pymysql://mailu:pw@db/mailu')


@pytest.mark.parametrize('uri, expected', [
    ('mysql://mailu:pw@db/mailu', 'mysql+pymysql://mailu:pw@db/mailu'),
    ('mysql+mysqldb://mailu:pw@db/mailu', 'mysql+pymysql://mailu:pw@db/mailu'),
    ('mysql+mysqlconnector://mailu:pw@db/mailu?charset=utf8mb4', 'mysql+pymysql://mailu:pw@db/mailu?charset=utf8mb4'),
    ('mariadb+mariadbconnector://mailu:pw@db/mailu', 'mariadb+pymysql://mailu:pw@db/mailu'),
    ('mysql+pymysql://mailu:pw@db/mailu', 'mysql+pymysql://mailu:pw@db/mailu'),
    ('postgresql://mailu:pw@db/mailu', 'postgresql://mailu:pw@db/mailu'),
])
def test_other_mysql_drivers_are_switched_to_pymysql(monkeypatch, uri, expected):
    assert _database_uri(monkeypatch, SQLALCHEMY_DATABASE_URI=uri) == expected


def test_pymysql_is_installed():
    import sqlalchemy
    engine = sqlalchemy.create_engine('mysql+pymysql://mailu:pw@db/mailu')
    assert engine.dialect.driver == 'pymysql'
