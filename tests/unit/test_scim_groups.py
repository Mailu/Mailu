"""SCIM groups are aliases whose members are SCIM users (#3708)."""

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from mailu import models

USER = 'urn:ietf:params:scim:schemas:core:2.0:User'
GROUP = 'urn:ietf:params:scim:schemas:core:2.0:Group'
GROUP_ALIAS = 'urn:ietf:params:scim:schemas:extension:mailu:2.0:Group'
PATCH = 'urn:ietf:params:scim:api:messages:2.0:PatchOp'
TOKEN = 'scim-test-token'
HEADERS = {'Authorization': f'Bearer {TOKEN}', 'Content-Type': 'application/scim+json'}
BASE = '/api/scim/v2'


@pytest.fixture(autouse=True)
def scim_settings(monkeypatch):
    monkeypatch.setenv('SCIM_TOKEN', TOKEN)
    monkeypatch.setenv('SCIM_DOMAINS', 'example.com')


@pytest.fixture
def users(client):
    models.db.session.add_all([models.Domain(name='example.com'), models.Domain(name='other.example')])
    models.db.session.commit()
    ids = []
    for name in ('alice', 'bob'):
        response = client.post(f'{BASE}/Users', headers=HEADERS, json={
            'schemas': [USER], 'userName': f'{name}@example.com', 'displayName': name.title(),
        })
        assert response.status_code == 201
        ids.append(response.get_json()['id'])
    return ids


def group_body(members, address='sales@example.com', name='Sales'):
    """ authentik's group mapping with the alias address that Mailu needs. """
    return {
        'schemas': [GROUP, GROUP_ALIAS],
        'displayName': name,
        'externalId': 'c3f5a7d9e1b2',
        GROUP_ALIAS: {'aliasAddress': address},
        'members': [{'value': member} for member in members],
    }


def create(client, members, **kwargs):
    response = client.post(f'{BASE}/Groups', json=group_body(members, **kwargs), headers=HEADERS)
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def alias(email='sales@example.com'):
    models.db.session.expire_all()
    return models.db.session.get(models.Alias, email)


def patch(client, group_id, *operations):
    return client.patch(f'{BASE}/Groups/{group_id}', headers=HEADERS,
                        json={'schemas': [PATCH], 'Operations': list(operations)})


def test_create_group(client, users):
    body = create(client, users)
    assert body['displayName'] == 'Sales' and body[GROUP_ALIAS] == {'aliasAddress': 'sales@example.com'}
    assert {member['value'] for member in body['members']} == set(users)
    assert sorted(alias().destination) == ['alice@example.com', 'bob@example.com']
    assert alias().comment == 'Sales'
    assert client.get(f'{BASE}/Groups/{body["id"]}', headers=HEADERS).get_json() == body


def test_address_must_be_free_and_in_scope(client, users):
    models.db.session.add(models.Alias(email='team@example.com', destination=['alice@example.com']))
    models.db.session.commit()
    assert client.post(f'{BASE}/Groups', json=group_body([], 'team@example.com'), headers=HEADERS).status_code == 409
    assert client.post(f'{BASE}/Groups', json=group_body([], 'alice@example.com'), headers=HEADERS).status_code == 409
    assert client.post(f'{BASE}/Groups', json=group_body([], 'sales@other.example'), headers=HEADERS).status_code == 403
    no_address = dict(group_body([]), **{GROUP_ALIAS: {}})
    assert client.post(f'{BASE}/Groups', json=no_address, headers=HEADERS).status_code == 400
    unknown = client.post(f'{BASE}/Groups', json=group_body(['no-such-id']), headers=HEADERS)
    assert unknown.status_code == 400 and alias() is None


def test_aliases_not_made_by_scim_are_hidden(client, users):
    models.db.session.add(models.Alias(email='team@example.com', destination=['alice@example.com']))
    models.db.session.commit()
    listed = client.get(f'{BASE}/Groups', headers=HEADERS).get_json()
    assert listed['totalResults'] == 0


def test_patch_members_like_authentik(client, users):
    alice, bob = users
    group_id = create(client, [alice])['id']
    response = patch(client, group_id, {'op': 'add', 'path': 'members', 'value': [{'value': bob}]})
    assert response.status_code == 200, response.get_json()
    assert sorted(alias().destination) == ['alice@example.com', 'bob@example.com']

    assert patch(client, group_id, {'op': 'remove', 'path': 'members', 'value': [{'value': alice}]}).status_code == 200
    assert alias().destination == ['bob@example.com']
    assert patch(client, group_id, {'op': 'remove', 'path': f'members[value eq "{bob}"]'}).status_code == 200
    assert alias().destination == []
    assert patch(client, group_id, {'op': 'replace', 'value': {'displayName': 'Sales team'}}).status_code == 200
    assert alias().comment == 'Sales team'
    renamed = patch(client, group_id, {'op': 'replace', 'path': f'{GROUP_ALIAS}:aliasAddress', 'value': 'x@example.com'})
    assert renamed.status_code == 400 and renamed.get_json()['scimType'] == 'mutability'


def test_other_destinations_are_kept(client, users):
    alice, bob = users
    group_id = create(client, [alice])['id']
    sales = alias()
    sales.destination = sales.destination + ['partner@example.org']
    models.db.session.commit()

    response = client.put(f'{BASE}/Groups/{group_id}', json=group_body([bob]), headers=HEADERS)
    assert response.status_code == 200
    assert [member['value'] for member in response.get_json()['members']] == [bob]
    assert sorted(alias().destination) == ['bob@example.com', 'partner@example.org']


def test_deleted_user_leaves_groups(client, users):
    alice, bob = users
    create(client, [alice, bob])
    assert client.delete(f'{BASE}/Users/{alice}', headers=HEADERS).status_code == 204
    assert alias().destination == ['bob@example.com']
    group_id = models.ScimGroup.query.one().id
    assert patch(client, group_id, {'op': 'remove', 'path': 'members', 'value': [{'value': alice}]}).status_code == 200


def test_delete_group_removes_alias(client, users):
    group_id = create(client, users)['id']
    assert client.delete(f'{BASE}/Groups/{group_id}', headers=HEADERS).status_code == 204
    assert alias() is None
    assert client.get(f'{BASE}/Groups/{group_id}', headers=HEADERS).status_code == 404
    assert models.User.get('alice@example.com').enabled


def test_list_filters(client, users):
    sales = create(client, users)
    create(client, [], address='support@example.com', name='Support')
    found = client.get(f'{BASE}/Groups', query_string={'filter': 'displayName eq "Sales"'}, headers=HEADERS).get_json()
    assert [group['id'] for group in found['Resources']] == [sales['id']]
    invalid = client.get(f'{BASE}/Groups', query_string={'filter': 'userName eq "Sales"'}, headers=HEADERS)
    assert invalid.status_code == 400 and invalid.get_json()['scimType'] == 'invalidFilter'


@pytest.mark.parametrize('path', ['/ResourceTypes/Group', f'/Schemas/{GROUP}', f'/Schemas/{GROUP_ALIAS}'])
def test_discovery(client, path):
    assert client.get(f'{BASE}{path}', headers=HEADERS).status_code == 200


def test_migration_creates_scim_group():
    migration_file = (pathlib.Path(models.__file__).resolve().parent.parent
                      / 'migrations' / 'versions' / 'd7e1f3a5b9c2_scim_group.py')
    spec = importlib.util.spec_from_file_location('mig_scim_group', migration_file)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine('sqlite://')
    with engine.begin() as conn:
        conn.exec_driver_sql('CREATE TABLE alias (email VARCHAR(255) PRIMARY KEY)')
    with engine.connect() as conn:
        migration.op = Operations(MigrationContext.configure(conn))
        with conn.begin():
            migration.upgrade()
        assert 'scim_group' in sa.inspect(conn).get_table_names()
