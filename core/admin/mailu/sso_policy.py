""" Mailboxes that must sign in through single sign-on.

The mailboxes in SSO_REQUIRED_DOMAINS cannot use their password: not on the
web sign-in form, for WebDAV, or for IMAP, POP3, SMTP and Sieve. Their web
sessions must come from header authentication (PROXY_AUTH_*) or a passkey with
user verification, and their app tokens and OAuth2 grants only work when such
a session created them.

Global administrators listed in SSO_BREAK_GLASS keep their password, for when
the identity provider is down. Every use of it is logged as a warning.
"""

import flask
import flask_login

SESSION_KEY = 'auth_method'
PASSWORD = 'password'
PASSKEY = 'passkey'
PASSKEY_UNVERIFIED = 'passkey-unverified'
PROXY = 'proxy'
SSO_METHODS = {PASSKEY, PROXY}


def _setting(name):
    return {item.strip().lower() for item in flask.current_app.config[name].split(',') if item.strip()}


def is_break_glass(user):
    return (bool(_setting('SSO_REQUIRED_DOMAINS')) and user.global_admin
            and user.email.lower() in _setting('SSO_BREAK_GLASS'))


def required(user):
    """ Whether the mailbox must sign in through single sign-on. """
    domains = _setting('SSO_REQUIRED_DOMAINS')
    return ('*' in domains or user.domain_name.lower() in domains) and not is_break_glass(user)


def allowed(user, method):
    """ Whether a session, token or grant made by a sign-in with method may act for user.
    Credentials from before methods were recorded have none, and count as password. """
    return method in SSO_METHODS or not required(user)


def may_add_passkey(user):
    """ Whether the current session may add a passkey to user. Mailboxes that must sign in
    through single sign-on add their own, so an administrator or a setup link cannot. """
    current = flask_login.current_user
    return not required(user) or (current.is_authenticated and current.email == user.email)


NO_PASSKEY = 'This user must add their passkeys themselves, after a single sign-on.'


def password_used(user, where):
    if is_break_glass(user):
        flask.current_app.logger.warning(f'Break-glass password used by {user.email} for {where}')


def login(user, method):
    """ Start a web session, remembering how it was signed in. """
    flask.session.regenerate()
    flask_login.login_user(user)
    flask.session[SESSION_KEY] = method


def session_method():
    return flask.session.get(SESSION_KEY, PASSWORD)


def load_user(email):
    """ Flask-Login user loader: sessions that the policy no longer allows are signed out. """
    from mailu import models
    user = models.User.get_active(email)
    return user if user is None or allowed(user, session_method()) else None
