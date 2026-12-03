"""Disabling an account ends its sessions, so re-enabling it does not revive them."""

import time

import pytest

from mailu import models


@pytest.fixture
def user(app):
    app.config['WTF_CSRF_ENABLED'] = False
    domain = models.Domain(name='example.com')
    user = models.User(localpart='alice', domain=domain)
    user.set_password('test-password')
    models.db.session.add_all([domain, user])
    models.db.session.commit()
    return user


def _grant(user):
    now = int(time.time())
    grant = models.OAuth2Grant(
        user=user, client_id='mailu', scope='imap offline_access',
        access_expires_at=now + 3600, refresh_expires_at=now + 86400,
    )
    models.db.session.add(grant)
    models.db.session.commit()
    return grant


def _signed_in_browser(app, user):
    browser = app.test_client()
    with app.app_context():
        browser.get('/sso/login')
        response = browser.post('/sso/login', data={'email': user.email, 'pw': 'test-password'})
    assert response.status_code == 302
    return browser


def _is_signed_in(app, browser):
    with app.app_context():
        return browser.get('/sso/pw_change').status_code == 200


def test_cli_disable_ends_web_sessions_and_oauth_grants(app, user):
    browser = _signed_in_browser(app, user)
    grant = _grant(user)
    assert _is_signed_in(app, browser)

    result = app.test_cli_runner().invoke(args=['mailu', 'user', 'remove', user.email])
    assert result.exit_code == 0, result.output
    user.enabled = True
    models.db.session.commit()

    now = int(time.time())
    assert not _is_signed_in(app, browser)
    assert grant.access_expires_at <= now
    assert grant.refresh_expires_at <= now


def test_other_changes_keep_sessions(app, user):
    browser = _signed_in_browser(app, user)
    grant = _grant(user)
    refresh_expires_at = grant.refresh_expires_at

    user.enabled = True
    user.comment = 'unchanged state'
    models.db.session.commit()

    assert _is_signed_in(app, browser)
    assert grant.refresh_expires_at == refresh_expires_at
