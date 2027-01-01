from datetime import datetime, timezone

from mailu import setup_tokens


def _bearer(app):
    return {'Authorization': f'Bearer {app.config["API_TOKEN"]}'}


def test_generate_setup_link_returns_json(app, client, create_user_and_token):
    user, _ = create_user_and_token()
    rv = client.post(f'/api/v1/user/{user.email}/setup-link', headers=_bearer(app))
    assert rv.status_code == 200
    payload = rv.get_json()
    assert payload['code'] == 200
    assert '/account/setup/' in payload['url']
    expires_at = datetime.fromisoformat(payload['expires_at'])
    assert expires_at > datetime.now(timezone.utc)
    token = payload['url'].rstrip('/').rsplit('/', 1)[-1]
    assert setup_tokens.lookup(token) is not None


def test_generate_setup_link_unknown_user(app, client, create_user_and_token):
    create_user_and_token()
    rv = client.post('/api/v1/user/missing@example.com/setup-link', headers=_bearer(app))
    assert rv.status_code == 404
    assert rv.get_json()['code'] == 404
