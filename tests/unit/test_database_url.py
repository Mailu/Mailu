"""PostgreSQL URLs must use the pg8000 driver shipped in the images."""

import ssl

import flask
import pytest

from mailu import configuration


def _config(monkeypatch, **env):
    for name in ('DB_FLAVOR', 'SQLALCHEMY_DATABASE_URI', 'SQLALCHEMY_ENGINE_OPTIONS'):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    config = configuration.ConfigManager()
    config.init_app(flask.Flask(__name__))
    return config.config


@pytest.mark.parametrize('uri', [
    'postgresql://mailu:pw@db/mailu', 'postgres://mailu:pw@db/mailu',
    'postgresql+psycopg://mailu:pw@db/mailu', 'postgresql+psycopg2://mailu:pw@db/mailu',
    'postgresql+pg8000://mailu:pw@db/mailu',
])
def test_postgresql_urls_use_pg8000(monkeypatch, uri):
    config = _config(monkeypatch, SQLALCHEMY_DATABASE_URI=uri)
    assert config['SQLALCHEMY_DATABASE_URI'] == 'postgresql+pg8000://mailu:pw@db/mailu'
    assert 'connect_args' not in (config.get('SQLALCHEMY_ENGINE_OPTIONS') or {})


def test_postgresql_flavor_uses_pg8000(monkeypatch):
    config = _config(monkeypatch, DB_FLAVOR='postgresql', DB_USER='mailu', DB_PW='pw',
                     DB_HOST='db', DB_NAME='mailu')
    assert config['SQLALCHEMY_DATABASE_URI'].startswith('postgresql+pg8000://mailu:pw@db/mailu')


def test_other_databases_are_kept(monkeypatch):
    config = _config(monkeypatch, SQLALCHEMY_DATABASE_URI='sqlite:///:memory:')
    assert config['SQLALCHEMY_DATABASE_URI'] == 'sqlite:///:memory:'


def _ssl_context(monkeypatch, appendix):
    config = _config(monkeypatch, DB_FLAVOR='postgresql', DB_USER='mailu', DB_PW='pw',
                     DB_HOST='db', DB_NAME='mailu', DB_APPENDIX=appendix)
    assert config['SQLALCHEMY_DATABASE_URI'] == 'postgresql+pg8000://mailu:pw@db/mailu'
    return (config.get('SQLALCHEMY_ENGINE_OPTIONS') or {}).get('connect_args', {}).get('ssl_context')


def test_sslmode_disable_and_prefer_need_no_context(monkeypatch):
    assert _ssl_context(monkeypatch, '?sslmode=disable') is None
    assert _ssl_context(monkeypatch, '?sslmode=prefer') is None


def test_sslmode_require_encrypts_without_verifying(monkeypatch):
    context = _ssl_context(monkeypatch, '?sslmode=require')
    assert context.verify_mode == ssl.CERT_NONE and not context.check_hostname


def test_sslmode_verify_full_checks_certificate_and_host(monkeypatch):
    context = _ssl_context(monkeypatch, '?sslmode=verify-full')
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_sslmode_verify_ca_checks_certificate_only(monkeypatch):
    context = _ssl_context(monkeypatch, '?sslmode=verify-ca')
    assert context.verify_mode == ssl.CERT_REQUIRED and not context.check_hostname


def test_other_url_options_are_kept(monkeypatch):
    config = _config(monkeypatch, SQLALCHEMY_DATABASE_URI='postgresql://mailu:pw@db/mailu?sslmode=require&application_name=mailu')
    assert config['SQLALCHEMY_DATABASE_URI'] == 'postgresql+pg8000://mailu:pw@db/mailu?application_name=mailu'
