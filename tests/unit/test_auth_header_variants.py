import pytest

TOKEN = 'a' * 32


@pytest.mark.parametrize('name,value,status', [
    ('authentication', f'u@example.com:{TOKEN}', 201),
    ('Authentication', f'u@example.com:{TOKEN}', 201),
    ('Authentication', f'u@example.com{TOKEN}', 401),
    ('Authentication', f'Token {TOKEN}', 401),
    # The separator is valid, but the leading space changes the account name.
    ('Authentication', f' u@example.com:{TOKEN}', 403),
])
def test_auth_header_variants(client, create_user_and_token, grant_domain_access, name, value, status):
    user, _ = create_user_and_token(email='u@example.com', token_str=TOKEN)
    grant_domain_access('example.com', user=user)
    response = client.post('/api/alias/random/new', headers={name: value}, json={})
    assert response.status_code == status
