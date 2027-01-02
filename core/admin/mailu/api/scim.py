""" SCIM 2.0 provisioning of mailboxes and aliases (RFC 7643, RFC 7644).

An identity provider creates, updates, disables and deletes mailboxes through
/Users. userName is the mailbox address and cannot change. Deleting a user
disables the mailbox and keeps its data; its SCIM id stops working.

/Groups are aliases created through SCIM. The members are the SCIM users among
the alias destinations; other destinations are kept as they are.
"""

import hmac
import json
import re
import secrets
import uuid

import flask
import sqlalchemy
from werkzeug.exceptions import HTTPException

from mailu import models, utils

db = models.db

USER = 'urn:ietf:params:scim:schemas:core:2.0:User'
GROUP = 'urn:ietf:params:scim:schemas:core:2.0:Group'
GROUP_ALIAS = 'urn:ietf:params:scim:schemas:extension:mailu:2.0:Group'
LIST = 'urn:ietf:params:scim:api:messages:2.0:ListResponse'
PATCH = 'urn:ietf:params:scim:api:messages:2.0:PatchOp'
ERROR = 'urn:ietf:params:scim:api:messages:2.0:Error'
FILTER = re.compile(r'\s*(\w+)\s+eq\s+"([^"]*)"\s*', re.IGNORECASE)
MEMBER = re.compile(r'members\[\s*value\s+eq\s+"([^"]*)"\s*\]', re.IGNORECASE)
MAX_RESULTS = 200

blueprint = flask.Blueprint('scim', __name__)


class ScimError(Exception):
    def __init__(self, status, detail, scim_type=None):
        super().__init__(detail)
        self.status, self.detail, self.scim_type = status, detail, scim_type


def _response(payload, status=200):
    return flask.Response(json.dumps(payload), status, mimetype='application/scim+json')


@blueprint.errorhandler(ScimError)
def _scim_error(error):
    payload = {'schemas': [ERROR], 'status': str(error.status), 'detail': error.detail}
    if error.scim_type:
        payload['scimType'] = error.scim_type
    return _response(payload, error.status)


@blueprint.errorhandler(HTTPException)
def _http_error(error):
    return _scim_error(ScimError(error.code, error.description))


@blueprint.before_request
def _authorize():
    client_ip = flask.request.headers.get('X-Real-IP', flask.request.remote_addr)
    if utils.limiter.should_rate_limit_ip(client_ip):
        raise ScimError(429, 'Too many attempts from your IP (rate-limit)')
    token = flask.request.headers.get('Authorization', '').removeprefix('Bearer ')
    if not hmac.compare_digest(token.encode(), flask.current_app.config['SCIM_TOKEN'].encode()):
        utils.limiter.rate_limit_ip(client_ip)
        flask.current_app.logger.warning(f'Invalid SCIM token provided by {client_ip}.')
        raise ScimError(401, 'A valid SCIM bearer token is required')


def _domains():
    return {domain.strip().lower() for domain in flask.current_app.config['SCIM_DOMAINS'].split(',') if domain.strip()}


def _in_scope(email):
    domains = _domains()
    return '*' in domains or email.rsplit('@', 1)[1].lower() in domains


def _get(user_id):
    scim_user = db.session.get(models.ScimUser, user_id)
    if scim_user is None or not _in_scope(scim_user.user_email):
        raise ScimError(404, f'User {user_id} not found')
    return scim_user


def _resource(scim_user):
    user = scim_user.user
    payload = {
        'schemas': [USER],
        'id': scim_user.id,
        'userName': user.email,
        'active': user.enabled,
        'emails': [{'value': user.email, 'primary': True}],
        'meta': {'resourceType': 'User', 'location': flask.url_for('.user', user_id=scim_user.id, _external=True)},
    }
    if user.displayed_name:
        payload['displayName'] = user.displayed_name
        payload['name'] = {'formatted': user.displayed_name}
    if scim_user.external_id is not None:
        payload['externalId'] = scim_user.external_id
    return payload


def _json(schema):
    data = flask.request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        raise ScimError(400, 'The request body must be a JSON object', 'invalidSyntax')
    if schema not in (data.get('schemas') or []):
        raise ScimError(400, f'schemas must include {schema}', 'invalidSyntax')
    return data


def _email(data):
    email = data.get('userName')
    if not isinstance(email, str) or not utils.is_valid_email(email.strip()):
        raise ScimError(400, 'userName must be the address of the mailbox', 'invalidValue')
    email = email.strip().lower()
    emails = data.get('emails') or []
    if not isinstance(emails, list) or any(
        not isinstance(entry, dict) or str(entry.get('value') or email).strip().lower() != email for entry in emails
    ):
        raise ScimError(400, 'emails must match userName', 'invalidValue')
    return email


def _display_name(data):
    name = data.get('name') if isinstance(data.get('name'), dict) else {}
    parts = [part for part in (name.get('givenName'), name.get('familyName')) if isinstance(part, str) and part]
    value = data.get('displayName') or name.get('formatted') or ' '.join(parts)
    if not isinstance(value, str) or len(value.strip()) > 160:
        raise ScimError(400, 'displayName must be a string of at most 160 characters', 'invalidValue')
    return value.strip()


def _active(value):
    if isinstance(value, str) and value.lower() in ('true', 'false'):
        return value.lower() == 'true'
    if not isinstance(value, bool):
        raise ScimError(400, 'active must be a boolean', 'invalidValue')
    return value


def _external_id(value):
    if value is not None and (not isinstance(value, str) or len(value) > 255):
        raise ScimError(400, 'externalId must be a string of at most 255 characters', 'invalidValue')
    return value


def _replace(scim_user, data):
    if 'password' in data:
        raise ScimError(400, 'SCIM cannot change the password of an existing mailbox', 'mutability')
    scim_user.user.displayed_name = _display_name(data)
    scim_user.user.enabled = _active(data.get('active', True))
    scim_user.external_id = _external_id(data.get('externalId'))


def _set(scim_user, attribute, value):
    """ Apply one PATCH change; a removed attribute gets value None. """
    attribute = attribute.lower().removeprefix(USER.lower() + ':')
    user = scim_user.user
    if attribute == 'active':
        user.enabled = True if value is None else _active(value)
    elif attribute in ('displayname', 'name.formatted'):
        user.displayed_name = _display_name({'displayName': value or ''})
    elif attribute == 'name':
        user.displayed_name = _display_name({'name': value or {}})
    elif attribute == 'externalid':
        scim_user.external_id = _external_id(value)
    elif attribute == 'username':
        if _email({'userName': value}) != user.email:
            raise ScimError(400, 'userName cannot change', 'mutability')
    elif attribute == 'emails':
        _email({'userName': user.email, 'emails': value})
    elif attribute == 'password':
        raise ScimError(400, 'SCIM cannot change the password of an existing mailbox', 'mutability')
    else:
        raise ScimError(400, f'Attribute {attribute!r} cannot be changed', 'invalidPath')


def _patch(data, apply):
    """ Call apply(op, attribute, value) for every change of a PATCH request. """
    operations = data.get('Operations')
    if not isinstance(operations, list) or not operations:
        raise ScimError(400, 'Operations must be a non-empty list', 'invalidSyntax')
    for operation in operations:
        op = operation.get('op') if isinstance(operation, dict) else None
        if not isinstance(op, str) or op.lower() not in ('add', 'replace', 'remove'):
            raise ScimError(400, 'Each operation needs an op of add, replace or remove', 'invalidSyntax')
        op, path, value = op.lower(), operation.get('path'), operation.get('value')
        if path is None:
            if op == 'remove' or not isinstance(value, dict):
                raise ScimError(400, 'An operation without a path needs an object value', 'noTarget')
            changes = value.items()
        elif isinstance(path, str):
            changes = [(path, value)]
        else:
            raise ScimError(400, 'path must be a string', 'invalidPath')
        for attribute, change in changes:
            apply(op, attribute, change)


def _int_arg(name, default):
    try:
        return int(flask.request.args.get(name, default))
    except ValueError:
        raise ScimError(400, f'{name} must be an integer', 'invalidValue') from None


def _filter(query, model, owner, columns, render):
    """ Limit a list to SCIM_DOMAINS and to the one "attribute eq" filter SCIM clients use. """
    if '*' not in (domains := _domains()):
        query = query.filter(owner.domain_name.in_(domains) if domains else sqlalchemy.false())
    if filter_value := flask.request.args.get('filter'):
        match = FILTER.fullmatch(filter_value)
        column = {name.lower(): column for name, column in columns.items()}.get(match.group(1).lower()) if match else None
        if column is None:
            raise ScimError(400, f'Only {" eq, ".join(columns)} eq filters are supported', 'invalidFilter')
        value = match.group(2)
        if column is owner._email:
            query = query.filter(column == value.lower() if utils.is_valid_email(value) else sqlalchemy.false())
        else:
            query = query.filter(column == value)
    query = query.order_by(model.id)
    start = max(_int_arg('startIndex', 1), 1)
    count = min(max(_int_arg('count', MAX_RESULTS), 0), MAX_RESULTS)
    page = query.offset(start - 1).limit(count).all() if count else []
    return _response({
        'schemas': [LIST],
        'totalResults': query.count(),
        'startIndex': start,
        'itemsPerPage': len(page),
        'Resources': [render(item) for item in page],
    })


@blueprint.route('/Users', methods=['GET'])
def users():
    columns = {'userName': models.User._email, 'externalId': models.ScimUser.external_id}
    return _filter(models.ScimUser.query.join(models.User), models.ScimUser, models.User, columns, _resource)


@blueprint.route('/Users', methods=['POST'])
def create_user():
    data = _json(USER)
    email = _email(data)
    if not _in_scope(email):
        raise ScimError(403, f'{email} is outside the domains SCIM may manage')
    domain = db.session.get(models.Domain, email.rsplit('@', 1)[1])
    if domain is None:
        raise ScimError(400, f'Domain of {email} does not exist', 'invalidValue')
    if db.session.get(models.User, email) or db.session.get(models.Alias, email):
        raise ScimError(409, f'{email} is already used', 'uniqueness')
    if domain.max_users != -1 and len(domain.users) >= domain.max_users:
        raise ScimError(409, f'Too many users for domain {domain}', 'uniqueness')
    password = data.get('password')
    if password is not None and not isinstance(password, str):
        raise ScimError(400, 'password must be a string', 'invalidValue')
    user = models.User(email=email)
    user.set_password(password or secrets.token_urlsafe(), keep_sessions=True)
    db.session.add(user)
    try:
        db.session.flush()
        scim_user = models.ScimUser.query.filter_by(user_email=email).one()
        _replace(scim_user, {key: value for key, value in data.items() if key != 'password'})
        db.session.commit()
    except sqlalchemy.exc.IntegrityError:
        db.session.rollback()
        raise ScimError(409, f'{email} is already used', 'uniqueness') from None
    return _response(_resource(scim_user), 201)


@blueprint.route('/Users/<user_id>', methods=['GET', 'PUT', 'PATCH', 'DELETE'])
def user(user_id):
    scim_user = _get(user_id)
    if flask.request.method == 'DELETE':
        scim_user.user.enabled = False
        for scim_group in models.ScimGroup.query:
            _set_members(scim_group, remove=[scim_user])
        db.session.delete(scim_user)
        db.session.commit()
        return '', 204
    if flask.request.method == 'PUT':
        data = _json(USER)
        if _email(data) != scim_user.user.email:
            raise ScimError(400, 'userName cannot change', 'mutability')
        _replace(scim_user, data)
        db.session.commit()
    elif flask.request.method == 'PATCH':
        _patch(_json(PATCH), lambda op, attribute, value: _set(scim_user, attribute, None if op == 'remove' else value))
        db.session.commit()
    return _response(_resource(scim_user))


def _get_group(group_id):
    scim_group = db.session.get(models.ScimGroup, group_id)
    if scim_group is None or not _in_scope(scim_group.alias_email):
        raise ScimError(404, f'Group {group_id} not found')
    return scim_group


def _members(alias):
    """ The SCIM users among the destinations of an alias. """
    emails = [destination.lower() for destination in alias.destination if '@' in destination]
    if not emails:
        return []
    found = models.ScimUser.query.filter(models.ScimUser.user_email.in_(emails)).order_by(models.ScimUser.id)
    return [scim_user for scim_user in found if _in_scope(scim_user.user_email)]


def _set_members(scim_group, members=None, add=(), remove=()):
    """ Replace (members) or change (add, remove) the SCIM users an alias delivers to. """
    alias = scim_group.alias
    if members is not None:
        remove, add = _members(alias), members
    dropped = {scim_user.user_email for scim_user in remove}
    kept = [destination for destination in alias.destination if destination.lower() not in dropped]
    added = [scim_user.user_email for scim_user in add if scim_user.user_email not in map(str.lower, kept)]
    if kept + added != alias.destination:
        alias.destination = kept + added


def _scim_users(value, missing_ok=False):
    """ The SCIM users that members refer to; removing a member that is gone already is fine. """
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(member, dict) for member in value):
        raise ScimError(400, 'members must be a list of objects with a value', 'invalidValue')
    scim_users = []
    for member in value:
        scim_user = db.session.get(models.ScimUser, str(member.get('value')))
        if scim_user is not None and _in_scope(scim_user.user_email):
            scim_users.append(scim_user)
        elif not missing_ok:
            raise ScimError(400, f'Member {member.get("value")} is not a SCIM user', 'invalidValue')
    return scim_users


def _group_name(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 255:
        raise ScimError(400, 'displayName must be a string of 1 to 255 characters', 'invalidValue')
    return value.strip()


def _group(scim_group):
    alias = scim_group.alias
    payload = {
        'schemas': [GROUP, GROUP_ALIAS],
        'id': scim_group.id,
        'displayName': alias.comment or alias.email,
        GROUP_ALIAS: {'aliasAddress': alias.email},
        'members': [{
            'value': scim_user.id,
            'display': scim_user.user_email,
            'type': 'User',
            '$ref': flask.url_for('.user', user_id=scim_user.id, _external=True),
        } for scim_user in _members(alias)],
        'meta': {'resourceType': 'Group', 'location': flask.url_for('.group', group_id=scim_group.id, _external=True)},
    }
    if scim_group.external_id is not None:
        payload['externalId'] = scim_group.external_id
    return payload


def _alias_address(data):
    extension = data.get(GROUP_ALIAS)
    address = extension.get('aliasAddress') if isinstance(extension, dict) else None
    if not isinstance(address, str) or not utils.is_valid_email(address.strip()):
        raise ScimError(400, f'{GROUP_ALIAS} must have the aliasAddress of the group', 'invalidValue')
    return address.strip().lower()


def _replace_group(scim_group, data):
    scim_group.alias.comment = _group_name(data.get('displayName'))
    scim_group.external_id = _external_id(data.get('externalId'))
    _set_members(scim_group, members=_scim_users(data.get('members') or []))


def _set_group(scim_group, op, attribute, value):
    """ Apply one PATCH change to a group. """
    if member := MEMBER.fullmatch(attribute):
        if op != 'remove':
            raise ScimError(400, 'A members filter can only be removed', 'invalidPath')
        return _set_members(scim_group, remove=_scim_users({'value': member.group(1)}, missing_ok=True))
    attribute = attribute.lower().removeprefix(GROUP.lower() + ':')
    if attribute == 'members':
        if op == 'remove' and value is None:
            _set_members(scim_group, members=[])
        else:
            changes = {'add': 'add', 'replace': 'members', 'remove': 'remove'}
            _set_members(scim_group, **{changes[op]: _scim_users(value, missing_ok=op == 'remove')})
    elif attribute == 'displayname':
        if op == 'remove':
            raise ScimError(400, 'displayName is required', 'mutability')
        scim_group.alias.comment = _group_name(value)
    elif attribute == 'externalid':
        scim_group.external_id = None if op == 'remove' else _external_id(value)
    elif attribute in (GROUP_ALIAS.lower(), f'{GROUP_ALIAS.lower()}:aliasaddress'):
        if op == 'remove' or _alias_address({GROUP_ALIAS: value if isinstance(value, dict) else {'aliasAddress': value}}) != scim_group.alias_email:
            raise ScimError(400, 'aliasAddress cannot change', 'mutability')
    else:
        raise ScimError(400, f'Attribute {attribute!r} cannot be changed', 'invalidPath')


@blueprint.route('/Groups', methods=['GET'])
def groups():
    columns = {'displayName': models.Alias.comment, 'externalId': models.ScimGroup.external_id}
    return _filter(models.ScimGroup.query.join(models.Alias), models.ScimGroup, models.Alias, columns, _group)


@blueprint.route('/Groups', methods=['POST'])
def create_group():
    data = _json(GROUP)
    email = _alias_address(data)
    if not _in_scope(email):
        raise ScimError(403, f'{email} is outside the domains SCIM may manage')
    domain = db.session.get(models.Domain, email.rsplit('@', 1)[1])
    if domain is None:
        raise ScimError(400, f'Domain of {email} does not exist', 'invalidValue')
    if db.session.get(models.User, email) or db.session.get(models.Alias, email):
        raise ScimError(409, f'{email} is already used', 'uniqueness')
    if domain.max_aliases != -1 and len(domain.aliases) >= domain.max_aliases:
        raise ScimError(409, f'Too many aliases for domain {domain}', 'uniqueness')
    scim_group = models.ScimGroup(id=str(uuid.uuid4()), alias=models.Alias(email=email, destination=[]))
    _replace_group(scim_group, data)
    db.session.add(scim_group)
    try:
        db.session.commit()
    except sqlalchemy.exc.IntegrityError:
        db.session.rollback()
        raise ScimError(409, f'{email} is already used', 'uniqueness') from None
    return _response(_group(scim_group), 201)


@blueprint.route('/Groups/<group_id>', methods=['GET', 'PUT', 'PATCH', 'DELETE'])
def group(group_id):
    scim_group = _get_group(group_id)
    if flask.request.method == 'DELETE':
        db.session.delete(scim_group.alias)
        db.session.commit()
        return '', 204
    if flask.request.method == 'PUT':
        data = _json(GROUP)
        if GROUP_ALIAS in data and _alias_address(data) != scim_group.alias_email:
            raise ScimError(400, 'aliasAddress cannot change', 'mutability')
        _replace_group(scim_group, data)
        db.session.commit()
    elif flask.request.method == 'PATCH':
        _patch(_json(PATCH), lambda op, attribute, value: _set_group(scim_group, op, attribute, value))
        db.session.commit()
    return _response(_group(scim_group))


def _attribute(name, type_='string', **properties):
    return {
        'name': name, 'type': type_, 'multiValued': False, 'required': False, 'caseExact': False,
        'mutability': 'readWrite', 'returned': 'default', 'uniqueness': 'none', **properties,
    }


def _discovery(kind, resources, resource_id):
    """ Answer a discovery request for one resource, or list them all. """
    if resource_id is not None:
        if resource_id not in resources:
            raise ScimError(404, f'{kind} {resource_id} not found')
        return _response(resources[resource_id])
    return _response({
        'schemas': [LIST], 'totalResults': len(resources), 'startIndex': 1,
        'itemsPerPage': len(resources), 'Resources': list(resources.values()),
    })


@blueprint.route('/Schemas', methods=['GET'])
@blueprint.route('/Schemas/<schema_id>', methods=['GET'])
def schemas(schema_id=None):
    members = _attribute('members', 'complex', multiValued=True, subAttributes=[
        _attribute('value', mutability='immutable'), _attribute('display', mutability='readOnly'),
        _attribute('type', mutability='immutable'), _attribute('$ref', 'reference', mutability='immutable'),
    ])
    attributes = {
        USER: ('User', 'Mailbox', [
            _attribute('userName', required=True, mutability='immutable', uniqueness='server'),
            _attribute('displayName'),
            _attribute('name', 'complex', subAttributes=[_attribute('formatted')]),
            _attribute('emails', 'complex', multiValued=True, subAttributes=[_attribute('value'), _attribute('primary', 'boolean')]),
            _attribute('active', 'boolean'),
            _attribute('password', mutability='writeOnly', returned='never'),
        ]),
        GROUP: ('Group', 'Alias', [_attribute('displayName', required=True), members]),
        GROUP_ALIAS: ('Alias', 'Address of the alias', [
            _attribute('aliasAddress', required=True, mutability='immutable', uniqueness='server'),
        ]),
    }
    return _discovery('Schema', {schema: {
        'schemas': ['urn:ietf:params:scim:schemas:core:2.0:Schema'],
        'id': schema, 'name': name, 'description': description, 'attributes': schema_attributes,
        'meta': {'resourceType': 'Schema', 'location': flask.url_for('.schemas', schema_id=schema, _external=True)},
    } for schema, (name, description, schema_attributes) in attributes.items()}, schema_id)


@blueprint.route('/ResourceTypes', methods=['GET'])
@blueprint.route('/ResourceTypes/<type_id>', methods=['GET'])
def resource_types(type_id=None):
    types = {'User': (USER, []), 'Group': (GROUP, [{'schema': GROUP_ALIAS, 'required': True}])}
    return _discovery('Resource type', {name: {
        'schemas': ['urn:ietf:params:scim:schemas:core:2.0:ResourceType'],
        'id': name, 'name': name, 'endpoint': f'/{name}s', 'schema': schema, 'schemaExtensions': extensions,
        'meta': {'resourceType': 'ResourceType', 'location': flask.url_for('.resource_types', type_id=name, _external=True)},
    } for name, (schema, extensions) in types.items()}, type_id)


@blueprint.route('/ServiceProviderConfig', methods=['GET'])
def service_provider_config():
    return _response({
        'schemas': ['urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig'],
        'patch': {'supported': True},
        'bulk': {'supported': False, 'maxOperations': 0, 'maxPayloadSize': 0},
        # Only one "attribute eq" filter, which is not filter support as RFC 7644 defines it.
        'filter': {'supported': False, 'maxResults': MAX_RESULTS},
        'changePassword': {'supported': False},
        'sort': {'supported': False},
        'etag': {'supported': False},
        'authenticationSchemes': [{'type': 'oauthbearertoken', 'name': 'Bearer token', 'description': 'SCIM_TOKEN'}],
        'meta': {'resourceType': 'ServiceProviderConfig'},
    })
