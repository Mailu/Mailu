from mailu import models


def test_fetch_result_is_stored(app, client, create_user_and_token):
    user, _ = create_user_and_token()
    fetch = models.Fetch(user=user, protocol='imap', host='imap.example.com', port=993,
                         username='remote', password='secret')
    models.db.session.add(fetch)
    models.db.session.commit()

    assert client.post(f'/internal/fetch/{fetch.id}', json='fetchmail: authorization failure').status_code == 200
    models.db.session.expire_all()
    assert models.db.session.get(models.Fetch, fetch.id).error == 'fetchmail: authorization failure'

    client.post(f'/internal/fetch/{fetch.id}', json='x' * 2000)
    models.db.session.expire_all()
    assert len(models.db.session.get(models.Fetch, fetch.id).error) == 1023
