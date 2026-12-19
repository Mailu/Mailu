"""Mailboxes in PASSWORDLESS_DOMAINS cannot use their password."""

import base64
import hashlib
import importlib.util
import ipaddress
import logging
import pathlib
from urllib.parse import parse_qs, urlsplit

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from mailu import models, setup_tokens, passwordless, utils
from mailu.internal.nginx import check_credentials

TOKEN = 'b' * 32


@pytest.fixture
def users(app):
    app.config.update(
        PASSWORDLESS_DOMAINS='sso.example', PASSWORDLESS_BREAK_GLASS='admin@sso.example',
        PROXY_AUTH_WHITELIST={ipaddress.ip_network('127.0.0.0/8')}, WTF_CSRF_ENABLED=False,
        HOSTNAME='mail.example.org', TLS_FLAVOR='cert', AUTH_REQUIRE_TOKENS=False,
    )
    models.db.session.add_all([models.Domain(name='sso.example'), models.Domain(name='other.example')])
    created = {}
    for email, admin in [('alice@sso.example', False), ('admin@sso.example', True), ('bob@other.example', False)]:
        user = models.User(email=email, global_admin=admin)
        user.set_password('password')
        token = models.Token(user=user)
        token.set_password(TOKEN)
        models.db.session.add_all([user, token])
        created[email.split('@')[0]] = user
    models.db.session.commit()
    return created


def request(client, method, path, **kwargs):
    # a fresh app context per request, so Flask-Login does not reuse the last user
    with client.application.app_context():
        return client.open(path, method=method, **kwargs)


def password_login(client, email):
    return request(client, 'POST', '/sso/login', data={'email': email, 'pw': 'password'})


def proxy_login(client, email):
    return request(client, 'GET', '/sso/login', headers={'X-Auth-Email': email})


def signed_in(client):
    return request(client, 'GET', '/admin/token/list').status_code == 200


def test_password_is_refused_everywhere(client, users):
    assert not signed_in(client) and password_login(client, 'alice@sso.example').status_code == 200
    assert not signed_in(client)
    assert not check_credentials(users['alice'], 'password', '127.0.0.1', 'imap')
    assert not check_credentials(users['alice'], 'password', '127.0.0.1', 'web')
    assert check_credentials(users['bob'], 'password', '127.0.0.1', 'imap')
    password_login(client, 'bob@other.example')
    assert signed_in(client)


def test_break_glass_keeps_password_for_web_sign_in_only(app, client, users, caplog):
    caplog.set_level(logging.WARNING)
    assert password_login(client, 'admin@sso.example').status_code == 302
    assert signed_in(client)
    assert [r.message for r in caplog.records if 'Break-glass' in r.message] == [
        'Break-glass password used by admin@sso.example for web sign-in',
    ]
    for protocol in ('imap', 'smtp', 'web'):
        assert not check_credentials(users['admin'], 'password', '127.0.0.1', protocol)
    assert not check_credentials(users['admin'], webmail_token(client), '127.0.0.1', 'imap', '10143')
    request(client, 'POST', '/admin/token/create', data={'raw_password': 'e' * 32})
    assert models.Token.query.count() == 3

    users['admin'].global_admin = False
    models.db.session.commit()
    assert not signed_in(client)


def test_proxy_session_is_kept_and_password_session_ends(app, client, users):
    proxy_login(client, 'alice@sso.example')
    assert signed_in(client)

    app.config['PASSWORDLESS_DOMAINS'] = ''
    other = app.test_client()
    password_login(other, 'alice@sso.example')
    assert signed_in(other)
    app.config['PASSWORDLESS_DOMAINS'] = 'sso.example'
    assert not signed_in(other)
    assert signed_in(client)


def webmail_token(client):
    return request(client, 'GET', '/internal/auth/user').headers['X-User-Token']


def test_webmail_token_needs_a_single_sign_on_session(app, client, users):
    app.config['PASSWORDLESS_DOMAINS'] = ''
    password_login(client, 'alice@sso.example')
    token = webmail_token(client)
    assert check_credentials(users['alice'], token, '127.0.0.1', 'imap', '10143')
    app.config['PASSWORDLESS_DOMAINS'] = 'sso.example'
    assert not check_credentials(users['alice'], token, '127.0.0.1', 'imap', '10143')

    proxy_login(client, 'alice@sso.example')
    assert check_credentials(users['alice'], webmail_token(client), '127.0.0.1', 'imap', '10143')


def test_passkeys_are_added_by_the_user_after_single_sign_on(client, users):
    admin = client.application.test_client()
    password_login(admin, 'admin@sso.example')
    assert request(admin, 'POST', '/admin/user/passkeys/alice@sso.example/options').status_code == 403
    assert request(admin, 'POST', '/admin/user/passkeys/alice@sso.example').status_code == 403
    assert request(admin, 'POST', '/admin/user/passkeys/bob@other.example/options').status_code == 200

    link, _ = setup_tokens.issue(users['alice'], 3600)
    models.db.session.commit()
    assert request(client, 'POST', f'/sso/account/setup/{link}/options').status_code == 403
    proxy_login(client, 'alice@sso.example')
    assert request(client, 'POST', f'/sso/account/setup/{link}/options').status_code == 200
    assert request(client, 'POST', '/admin/user/passkeys/options').status_code == 200


def test_unverified_passkey_is_not_single_sign_on(users):
    assert passwordless.allowed(users['alice'], passwordless.PASSKEY)
    assert not passwordless.allowed(users['alice'], passwordless.PASSKEY_UNVERIFIED)
    assert not passwordless.allowed(users['alice'], None)
    assert passwordless.allowed(users['bob'], None)


def test_tokens_need_a_single_sign_on_session(client, users):
    assert not check_credentials(users['alice'], TOKEN, '127.0.0.1', 'imap')
    assert check_credentials(users['bob'], TOKEN, '127.0.0.1', 'imap')
    assert not utils.check_credentials_for_api(users['alice'], TOKEN, '127.0.0.1')
    assert utils.check_credentials_for_api(users['bob'], TOKEN, '127.0.0.1')

    proxy_login(client, 'alice@sso.example')
    secret = 'c' * 32
    request(client, 'POST', '/admin/token/create', data={'raw_password': secret, 'comment': 'phone'})
    assert models.Token.query.filter_by(comment='phone').one().auth_method == passwordless.PROXY
    models.db.session.expire_all()
    assert check_credentials(users['alice'], secret, '127.0.0.1', 'imap')
    assert utils.check_credentials_for_api(users['alice'], secret, '127.0.0.1')

    admin = client.application.test_client()
    password_login(admin, 'admin@sso.example')
    response = request(admin, 'POST', '/admin/token/create/alice@sso.example', data={'raw_password': 'd' * 32})
    assert response.status_code == 302 and models.Token.query.count() == 4

    api = client.post('/api/v1/token', json={'email': 'alice@sso.example'}, headers={'Authorization': 'Bearer not-empty'})
    assert api.status_code == 403 and 'without a password' in api.get_json()['message']


def authorize(client):
    verifier = 'k' * 43
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    authorization = {
        'client_id': 'mailu', 'response_type': 'code', 'redirect_uri': 'http://127.0.0.1:49152/',
        'scope': 'imap offline_access', 'code_challenge': challenge, 'code_challenge_method': 'S256',
    }
    assert request(client, 'GET', '/admin/oauth2/authorize', query_string=authorization).status_code == 200
    response = request(client, 'POST', '/admin/oauth2/authorize', data=dict(
        authorization, selected_scopes=['imap', 'offline_access'], approve='Allow access'))
    code = parse_qs(urlsplit(response.headers['Location']).query)['code'][0]
    return request(client, 'POST', '/admin/oauth2/token', data={
        'grant_type': 'authorization_code', 'client_id': 'mailu', 'code': code,
        'redirect_uri': authorization['redirect_uri'], 'code_verifier': verifier,
    }).get_json()


def introspect(client, tokens):
    return client.post('/internal/oauth2/introspect', data={'token': tokens['access_token']}).get_json()['active']


def test_oauth_grants_need_a_single_sign_on_session(app, client, users):
    proxy_login(client, 'alice@sso.example')
    tokens = authorize(client)
    assert models.OAuth2Grant.query.one().auth_method == passwordless.PROXY
    assert introspect(client, tokens)

    models.OAuth2Grant.query.one().auth_method = None
    models.db.session.commit()
    assert not introspect(client, tokens)
    refresh = client.post('/admin/oauth2/token', data={
        'grant_type': 'refresh_token', 'client_id': 'mailu', 'refresh_token': tokens['refresh_token'],
    })
    assert refresh.status_code == 400 and models.OAuth2Grant.query.count() == 0


def test_migration_adds_auth_method():
    migration_file = (pathlib.Path(models.__file__).resolve().parent.parent
                      / 'migrations' / 'versions' / 'e9b3d5f7a1c4_credential_auth_method.py')
    spec = importlib.util.spec_from_file_location('mig_auth_method', migration_file)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine('sqlite://')
    with engine.begin() as conn:
        for table in migration.TABLES:
            conn.exec_driver_sql(f'CREATE TABLE {table} (id INTEGER PRIMARY KEY)')
    with engine.connect() as conn:
        migration.op = Operations(MigrationContext.configure(conn))
        with conn.begin():
            migration.upgrade()
        for table in migration.TABLES:
            assert 'auth_method' in [column['name'] for column in sa.inspect(conn).get_columns(table)]
