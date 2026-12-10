""" PATCH /api/v1/user/<email> must clear forward_destination when it is sent
    as an empty list while forwarding is disabled. It used to answer 200 and
    keep the stored destinations, so they could never be removed via the API.
"""

from mailu import models


def _bearer(app):
    return {'Authorization': f'Bearer {app.config["API_TOKEN"]}'}


def _make_user(email='forward@example.com', destinations=('one@example.org',), enabled=False):
    models.db.session.add(models.Domain(name=email.split('@', 1)[1]))
    user = models.User(localpart=email.split('@', 1)[0], domain_name=email.split('@', 1)[1],
                       forward_enabled=enabled, forward_destination=list(destinations))
    user.set_password('password')
    models.db.session.add(user)
    models.db.session.commit()
    return user


def _destinations(email):
    models.db.session.expire_all()
    return list(models.db.session.get(models.User, email).forward_destination)


def test_patch_user_empty_forward_destination_clears_it(app, client):
    with app.app_context():
        user = _make_user()
        rv = client.patch(f'/api/v1/user/{user.email}',
                          json={'forward_enabled': False, 'forward_destination': []}, headers=_bearer(app))
        assert rv.status_code == 200
        assert _destinations(user.email) == []


def test_patch_user_empty_forward_destination_alone_clears_it(app, client):
    with app.app_context():
        user = _make_user()
        rv = client.patch(f'/api/v1/user/{user.email}',
                          json={'forward_destination': []}, headers=_bearer(app))
        assert rv.status_code == 200
        assert _destinations(user.email) == []


def test_patch_user_without_forward_destination_keeps_it(app, client):
    with app.app_context():
        user = _make_user()
        rv = client.patch(f'/api/v1/user/{user.email}',
                          json={'forward_keep': False}, headers=_bearer(app))
        assert rv.status_code == 200
        assert _destinations(user.email) == ['one@example.org']


def test_patch_user_empty_forward_destination_while_enabled_is_refused(app, client):
    with app.app_context():
        user = _make_user(enabled=True)
        rv = client.patch(f'/api/v1/user/{user.email}',
                          json={'forward_destination': []}, headers=_bearer(app))
        assert rv.status_code == 400
        assert _destinations(user.email) == ['one@example.org']
