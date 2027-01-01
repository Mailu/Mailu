from mailu import models


def _bearer(app):
    return {'Authorization': f'Bearer {app.config["API_TOKEN"]}'}


def test_create_alias_without_destination_returns_400(app, client, create_user_and_token):
    create_user_and_token()
    rv = client.post('/api/v1/alias', json={'email': 'alias@example.com'}, headers=_bearer(app))
    assert rv.status_code == 400
    assert models.Alias.query.filter_by(email='alias@example.com').first() is None
