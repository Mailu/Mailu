""" The user API must respect the domain's maximum mailbox quota. """

from mailu import models

CAP = 3 * 10**9


def _bearer(app):
    return {'Authorization': f'Bearer {app.config["API_TOKEN"]}'}


def _domain(cap=CAP):
    models.db.session.add(models.Domain(name='example.com', max_quota_bytes=cap))
    models.db.session.commit()


def _post(client, app, **extra):
    return client.post('/api/v1/user', headers=_bearer(app),
                       json={'email': 'user@example.com', 'raw_password': 'password', **extra})


def _patch(client, app, quota):
    return client.patch('/api/v1/user/user@example.com', headers=_bearer(app), json={'quota_bytes': quota})


def _quota():
    models.db.session.expire_all()
    user = models.db.session.get(models.User, 'user@example.com')
    return user and user.quota_bytes


def test_create_above_maximum_is_refused(app, client):
    with app.app_context():
        _domain()
        assert _post(client, app, quota_bytes=CAP + 1).status_code == 400
        assert _post(client, app, quota_bytes=0).status_code == 400
        assert _quota() is None


def test_create_without_quota_stays_within_maximum(app, client):
    with app.app_context():
        _domain(cap=10**8)
        assert _post(client, app).status_code == 200
        assert _quota() == 10**8


def test_update_above_maximum_is_refused(app, client):
    with app.app_context():
        _domain()
        assert _post(client, app, quota_bytes=CAP).status_code == 200
        assert _patch(client, app, CAP + 1).status_code == 400
        assert _quota() == CAP


def test_mailbox_already_above_maximum_can_be_lowered(app, client):
    with app.app_context():
        _domain(cap=0)
        assert _post(client, app, quota_bytes=2 * CAP).status_code == 200
        models.db.session.get(models.Domain, 'example.com').max_quota_bytes = CAP
        models.db.session.commit()
        assert _patch(client, app, 2 * CAP).status_code == 200
        assert _patch(client, app, CAP + 1).status_code == 200
        assert _patch(client, app, 2 * CAP).status_code == 400
