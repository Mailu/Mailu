"""SCIM provisioning of mailboxes through /api/scim/v2/Users (#3708)."""

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from mailu import create_app_from_config, configuration, models

USER = 'urn:ietf:params:scim:schemas:core:2.0:User'
PATCH = 'urn:ietf:params:scim:api:messages:2.0:PatchOp'
TOKEN = 'scim-test-token'
HEADERS = {'Authorization': f'Bearer {TOKEN}', 'Content-Type': 'application/scim+json'}
BASE = '/api/scim/v2'


@pytest.fixture(autouse=True)
def scim_settings(monkeypatch):
    monkeypatch.setenv('SCIM_TOKEN', TOKEN)
    monkeypatch.setenv('SCIM_DOMAINS', 'example.com')


@pytest.fixture
def domains(app):
    models.db.session.add_all([models.Domain(name='example.com'), models.Domain(name='other.example')])
    models.db.session.commit()


def authentik_user(email='alice@example.com', active=True):
    """ The shape of authentik's default SCIM user mapping, with userName set to the address. """
    return {
        'schemas': [USER],
        'externalId': 'b7d1c0e0a6f94b6a8d1e5c2f3a4b5c6d',
        'userName': email,
        'name': {'formatted': 'Alice Example', 'givenName': 'Alice', 'familyName': 'Example'},
        'displayName': 'Alice Example',
        'locale': 'en',
        'active': active,
        'emails': [{'value': email, 'type': 'other', 'primary': True}],
    }


def create(client, **kwargs):
    response = client.post(f'{BASE}/Users', json=authentik_user(**kwargs), headers=HEADERS)
    assert response.status_code == 201, response.get_json()
    return response.get_json()['id']


def mailbox(email='alice@example.com'):
    models.db.session.expire_all()
    return models.User.get(email)


def patch(client, user_id, *operations):
    return client.patch(f'{BASE}/Users/{user_id}', headers=HEADERS,
                        json={'schemas': [PATCH], 'Operations': list(operations)})


@pytest.mark.parametrize('authorization', [None, 'Bearer wrong', f'Basic {TOKEN}'])
def test_requires_the_scim_token(client, domains, authorization):
    headers = {'Authorization': authorization} if authorization else {}
    response = client.get(f'{BASE}/Users', headers=headers)
    assert response.status_code == 401
    assert response.get_json()['schemas'] == ['urn:ietf:params:scim:api:messages:2.0:Error']


def test_api_token_is_not_accepted(app, client, domains):
    response = client.get(f'{BASE}/Users', headers={'Authorization': f'Bearer {app.config["API_TOKEN"]}'})
    assert response.status_code == 401


def test_disabled_without_scim_token(monkeypatch, env_setup):
    monkeypatch.setenv('SCIM_TOKEN', '')
    app = create_app_from_config(configuration.ConfigManager())
    assert not any(rule.rule.startswith(BASE) for rule in app.url_map.iter_rules())


def test_create_user(client, domains):
    response = client.post(f'{BASE}/Users', json=authentik_user(), headers=HEADERS)
    assert response.status_code == 201
    assert response.mimetype == 'application/scim+json'
    body = response.get_json()
    assert body['userName'] == 'alice@example.com'
    assert body['externalId'] == 'b7d1c0e0a6f94b6a8d1e5c2f3a4b5c6d'
    assert body['meta']['location'].endswith(f'{BASE}/Users/{body["id"]}')
    user = mailbox()
    assert user.enabled and user.displayed_name == 'Alice Example'
    assert client.get(f'{BASE}/Users/{body["id"]}', headers=HEADERS).get_json() == body


def test_existing_mailbox_can_be_linked(client, domains):
    user = models.User(email='bob@example.com', displayed_name='Bob')
    user.set_password('password')
    models.db.session.add(user)
    models.db.session.commit()

    response = client.post(f'{BASE}/Users', json=authentik_user('bob@example.com'), headers=HEADERS)
    assert response.status_code == 409
    assert response.get_json()['scimType'] == 'uniqueness'
    found = client.get(f'{BASE}/Users', query_string={'filter': 'userName eq "Bob@example.com"'}, headers=HEADERS)
    assert [resource['id'] for resource in found.get_json()['Resources']] == [user.scim_user.id]


def test_address_of_an_alias_is_refused(client, domains):
    models.db.session.add(models.Alias(email='alice@example.com', destination=['bob@example.com']))
    models.db.session.commit()
    response = client.post(f'{BASE}/Users', json=authentik_user(), headers=HEADERS)
    assert response.status_code == 409
    assert mailbox() is None


def test_scope_is_limited_to_scim_domains(client, domains):
    response = client.post(f'{BASE}/Users', json=authentik_user('carol@other.example'), headers=HEADERS)
    assert response.status_code == 403
    outsider = models.User(email='dave@other.example')
    outsider.set_password('password')
    models.db.session.add(outsider)
    models.db.session.commit()
    create(client)

    listed = client.get(f'{BASE}/Users', headers=HEADERS).get_json()
    assert [resource['userName'] for resource in listed['Resources']] == ['alice@example.com']
    assert client.get(f'{BASE}/Users/{outsider.scim_user.id}', headers=HEADERS).status_code == 404
    assert client.delete(f'{BASE}/Users/{outsider.scim_user.id}', headers=HEADERS).status_code == 404
    assert mailbox('dave@other.example').enabled


def test_replace_deactivates_and_keeps_address(client, domains):
    user_id = create(client)
    response = client.put(f'{BASE}/Users/{user_id}', json=authentik_user(active=False), headers=HEADERS)
    assert response.status_code == 200
    assert response.get_json()['active'] is False
    assert not mailbox().enabled

    renamed = client.put(f'{BASE}/Users/{user_id}', json=authentik_user('alicia@example.com'), headers=HEADERS)
    assert renamed.status_code == 400 and renamed.get_json()['scimType'] == 'mutability'
    with_password = dict(authentik_user(), password='new-password')
    assert client.put(f'{BASE}/Users/{user_id}', json=with_password, headers=HEADERS).status_code == 400


def test_patch(client, domains):
    user_id = create(client)
    response = patch(client, user_id,
                     {'op': 'replace', 'path': 'active', 'value': 'False'},
                     {'op': 'replace', 'value': {'displayName': 'Alice B. Example'}},
                     {'op': 'remove', 'path': 'externalId'})
    assert response.status_code == 200, response.get_json()
    assert 'externalId' not in response.get_json()
    user = mailbox()
    assert not user.enabled and user.displayed_name == 'Alice B. Example'

    assert patch(client, user_id, {'op': 'replace', 'path': 'quota', 'value': 1}).get_json()['scimType'] == 'invalidPath'
    assert patch(client, user_id, {'op': 'replace', 'path': 'password', 'value': 'x'}).get_json()['scimType'] == 'mutability'
    assert patch(client, user_id, {'op': 'replace', 'value': {'userName': 'eve@example.com'}}).status_code == 400
    assert patch(client, user_id, {'op': 'move', 'path': 'active'}).status_code == 400


def test_delete_disables_mailbox_and_retires_id(client, domains):
    user_id = create(client)
    assert client.delete(f'{BASE}/Users/{user_id}', headers=HEADERS).status_code == 204
    user = mailbox()
    assert user is not None and not user.enabled
    assert client.get(f'{BASE}/Users/{user_id}', headers=HEADERS).status_code == 404
    assert client.post(f'{BASE}/Users', json=authentik_user(), headers=HEADERS).status_code == 409


def test_list_filters_and_pages(client, domains):
    ids = {create(client, email=f'user{index}@example.com') for index in range(3)}
    page = client.get(f'{BASE}/Users', query_string={'startIndex': 2, 'count': 1}, headers=HEADERS).get_json()
    assert (page['totalResults'], page['startIndex'], page['itemsPerPage']) == (3, 2, 1)
    by_external_id = client.get(f'{BASE}/Users', headers=HEADERS,
                                query_string={'filter': 'externalId eq "b7d1c0e0a6f94b6a8d1e5c2f3a4b5c6d"'})
    assert {resource['id'] for resource in by_external_id.get_json()['Resources']} == ids
    invalid = client.get(f'{BASE}/Users', query_string={'filter': 'displayName co "x"'}, headers=HEADERS)
    assert invalid.status_code == 400 and invalid.get_json()['scimType'] == 'invalidFilter'


@pytest.mark.parametrize('path', ['/ServiceProviderConfig', '/ResourceTypes', '/ResourceTypes/User', '/Schemas', f'/Schemas/{USER}'])
def test_discovery(client, path):
    assert client.get(f'{BASE}{path}', headers=HEADERS).status_code == 200


def test_migration_gives_existing_mailboxes_an_id():
    migration_file = (pathlib.Path(models.__file__).resolve().parent.parent
                      / 'migrations' / 'versions' / 'c4d2e6f8a1b3_scim_user.py')
    spec = importlib.util.spec_from_file_location('mig_3708', migration_file)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine('sqlite://')
    with engine.begin() as conn:
        conn.exec_driver_sql('CREATE TABLE user (email VARCHAR(255) PRIMARY KEY)')
        conn.exec_driver_sql("INSERT INTO user VALUES ('a@example.com'), ('b@example.com')")
    with engine.connect() as conn:
        migration.op = Operations(MigrationContext.configure(conn))
        with conn.begin():
            migration.upgrade()
        rows = conn.exec_driver_sql('SELECT user_email, id FROM scim_user ORDER BY user_email').all()
    assert [email for email, _ in rows] == ['a@example.com', 'b@example.com']
    assert len({scim_id for _, scim_id in rows}) == 2
