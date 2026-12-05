"""Regression tests for #2685 -- a domain manager must not be able to take over
an account that outranks them.

``access.domain_admin`` (user_edit, user_password) and ``access.owner``
(token_create) authorize purely on the *target's* domain: ``domain in
current_user.get_managed_domains()``. With no rank check, a manager of a domain
can reset the password of -- or mint an API token for -- a global admin (or a
manager of another domain) who merely owns a mailbox in the managed domain,
taking over that privileged account.

These tests exercise the authorization decorators via GET (the decorator runs
before the view body): 200 == access granted, 403 == denied. Without the fix the
403 cases return 200.
"""

import pytest

from mailu import models


class TestDomainAdminPrivesc:

    @staticmethod
    def _login(client, user):
        with client.session_transaction() as sess:
            sess['_user_id'] = user.get_id()
            sess['_fresh'] = True

    @staticmethod
    def _user(localpart, domain_name, *, global_admin=False, manages=()):
        user = models.User(localpart=localpart, domain_name=domain_name)
        user.set_password('password')
        user.global_admin = global_admin
        models.db.session.add(user)
        models.db.session.commit()
        for dom in manages:
            dom.managers.append(user)
        models.db.session.commit()
        return user

    def _setup(self):
        example = models.Domain(name='example.com')
        other = models.Domain(name='other.com')
        models.db.session.add_all([example, other])
        models.db.session.commit()
        return {
            'example': example,
            'other': other,
            # manager of example.com
            'mgr': self._user('mgr', 'example.com', manages=[example]),
            # global admin who happens to own a mailbox in example.com
            'admin': self._user('admin', 'example.com', global_admin=True),
            # plain mailbox in example.com (subordinate)
            'plain': self._user('plain', 'example.com'),
            # manager of another domain, but owns a mailbox in example.com
            'othermgr': self._user('othermgr', 'example.com', manages=[other]),
        }

    def _get(self, app, client, path):
        prefix = app.config['WEB_ADMIN']
        return client.get(f'{prefix}{path}').status_code

    def _owned_alias(self, owner_email, localpart='private'):
        alias = models.Alias(
            localpart=localpart, domain_name='example.com',
            destination=['plain@example.com'], owner_email=owner_email,
        )
        models.db.session.add(alias)
        models.db.session.commit()
        return alias

    @pytest.mark.parametrize('owner_key', ['admin', 'othermgr'])
    def test_manager_cannot_edit_or_delete_higher_privileged_owner_alias(self, app, client, owner_key):
        with app.app_context():
            u = self._setup()
            alias = self._owned_alias(u[owner_key].email)
            self._login(client, u['mgr'])
            app.config['WTF_CSRF_ENABLED'] = False
            prefix = app.config['WEB_ADMIN']

            assert self._get(app, client, f'/alias/edit/{alias.email}') == 403
            assert self._get(app, client, f'/alias/delete/{alias.email}') == 403
            assert client.post(f'{prefix}/alias/edit/{alias.email}', data={
                'localpart': alias.localpart,
                'destination': ['attacker@external.test'],
                'submit': 'Save',
            }).status_code == 403
            assert client.post(f'{prefix}/alias/delete/{alias.email}', data={
                'submit': 'Confirm',
            }).status_code == 403

            models.db.session.refresh(alias)
            assert alias.destination == ['plain@example.com']
            assert models.db.session.get(models.Alias, alias.email) is alias

    def test_global_admin_can_edit_and_delete_owner_alias(self, app, client):
        with app.app_context():
            u = self._setup()
            alias = self._owned_alias(u['admin'].email)
            self._login(client, u['admin'])
            app.config['WTF_CSRF_ENABLED'] = False
            prefix = app.config['WEB_ADMIN']

            assert self._get(app, client, f'/alias/edit/{alias.email}') == 200
            assert self._get(app, client, f'/alias/delete/{alias.email}') == 200
            assert client.post(f'{prefix}/alias/edit/{alias.email}', data={
                'localpart': alias.localpart,
                'destination': ['updated@example.net'],
                'submit': 'Save',
            }).status_code == 302
            models.db.session.refresh(alias)
            assert alias.destination == ['updated@example.net']

            assert client.post(f'{prefix}/alias/delete/{alias.email}', data={
                'submit': 'Confirm',
            }).status_code == 302
            assert models.db.session.get(models.Alias, alias.email) is None

    def test_orphaned_owner_alias_is_global_admin_only(self, app, client):
        with app.app_context():
            u = self._setup()
            alias = self._owned_alias('missing@example.com')
            assert alias.owner is None
            alias_email = alias.email
            admin_email = u['admin'].email
            self._login(client, u['mgr'])
            assert self._get(app, client, f'/alias/edit/{alias.email}') == 403
            assert self._get(app, client, f'/alias/delete/{alias.email}') == 403

        # Use a fresh app context so Flask-Login does not reuse the manager
        # cached in ``g`` from the requests above.
        with app.app_context():
            self._login(client, models.db.session.get(models.User, admin_email))
            assert self._get(app, client, f'/alias/edit/{alias_email}') == 200

    def test_domain_manager_can_edit_unowned_domain_alias(self, app, client):
        with app.app_context():
            u = self._setup()
            alias = self._owned_alias(None, localpart='shared')
            self._login(client, u['mgr'])
            assert self._get(app, client, f'/alias/edit/{alias.email}') == 200

    # --- privesc must be denied (403) -----------------------------------

    def test_manager_cannot_reset_global_admin_password(self, app, client):
        with app.app_context():
            u = self._setup()
            self._login(client, u['mgr'])
            assert self._get(app, client, '/user/password/admin@example.com') == 403

    def test_manager_cannot_edit_global_admin(self, app, client):
        with app.app_context():
            u = self._setup()
            self._login(client, u['mgr'])
            assert self._get(app, client, '/user/edit/admin@example.com') == 403

    def test_manager_cannot_create_token_for_global_admin(self, app, client):
        with app.app_context():
            u = self._setup()
            self._login(client, u['mgr'])
            assert self._get(app, client, '/token/create/admin@example.com') == 403

    def test_manager_cannot_reset_other_domain_manager_password(self, app, client):
        with app.app_context():
            u = self._setup()
            self._login(client, u['mgr'])
            assert self._get(app, client, '/user/password/othermgr@example.com') == 403

    # --- legitimate management must keep working (no regression) ---------

    def test_manager_can_reset_subordinate_password(self, app, client):
        with app.app_context():
            u = self._setup()
            self._login(client, u['mgr'])
            assert self._get(app, client, '/user/password/plain@example.com') == 200

    def test_manager_can_edit_subordinate(self, app, client):
        with app.app_context():
            u = self._setup()
            self._login(client, u['mgr'])
            assert self._get(app, client, '/user/edit/plain@example.com') == 200

    def test_global_admin_can_reset_manager_password(self, app, client):
        with app.app_context():
            u = self._setup()
            self._login(client, u['admin'])
            assert self._get(app, client, '/user/password/mgr@example.com') == 200

    def test_user_can_create_own_token(self, app, client):
        with app.app_context():
            u = self._setup()
            self._login(client, u['mgr'])
            assert self._get(app, client, '/token/create/mgr@example.com') == 200
