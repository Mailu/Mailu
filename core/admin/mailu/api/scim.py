""" SCIM 2.0 provisioning of mailboxes (RFC 7643, RFC 7644).

An identity provider creates, updates, disables and deletes mailboxes through
/Users. userName is the mailbox address and cannot change. Deleting a user
disables the mailbox and keeps its data; its SCIM id stops working.
"""

import hmac
import json
import re
import secrets

import flask
import sqlalchemy
from werkzeug.exceptions import HTTPException

from mailu import models, utils

db = models.db

USER = 'urn:ietf:params:scim:schemas:core:2.0:User'
LIST = 'urn:ietf:params:scim:api:messages:2.0:ListResponse'
PATCH = 'urn:ietf:params:scim:api:messages:2.0:PatchOp'
ERROR = 'urn:ietf:params:scim:api:messages:2.0:Error'
FILTER = re.compile(r'\s*(userName|externalId)\s+eq\s+"([^"]*)"\s*', re.IGNORECASE)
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


def _patch(scim_user, data):
    operations = data.get('Operations')
    if not isinstance(operations, list) or not operations:
        raise ScimError(400, 'Operations must be a non-empty list', 'invalidSyntax')
    for operation in operations:
        op = operation.get('op') if isinstance(operation, dict) else None
        if not isinstance(op, str) or op.lower() not in ('add', 'replace', 'remove'):
            raise ScimError(400, 'Each operation needs an op of add, replace or remove', 'invalidSyntax')
        path, value = operation.get('path'), operation.get('value')
        if path is None:
            if op.lower() == 'remove' or not isinstance(value, dict):
                raise ScimError(400, 'An operation without a path needs an object value', 'noTarget')
            changes = value.items()
        elif isinstance(path, str):
            changes = [(path, None if op.lower() == 'remove' else value)]
        else:
            raise ScimError(400, 'path must be a string', 'invalidPath')
        for attribute, change in changes:
            _set(scim_user, attribute, change)


def _int_arg(name, default):
    try:
        return int(flask.request.args.get(name, default))
    except ValueError:
        raise ScimError(400, f'{name} must be an integer', 'invalidValue') from None


@blueprint.route('/Users', methods=['GET'])
def users():
    query = models.ScimUser.query.join(models.User).order_by(models.ScimUser.id)
    if '*' not in (domains := _domains()):
        query = query.filter(models.User.domain_name.in_(domains) if domains else sqlalchemy.false())
    if filter_value := flask.request.args.get('filter'):
        match = FILTER.fullmatch(filter_value)
        if not match:
            raise ScimError(400, 'Only userName eq and externalId eq filters are supported', 'invalidFilter')
        attribute, value = match.groups()
        if attribute.lower() == 'username':
            query = query.filter(models.User._email == value.lower() if utils.is_valid_email(value) else sqlalchemy.false())
        else:
            query = query.filter(models.ScimUser.external_id == value)
    start = max(_int_arg('startIndex', 1), 1)
    count = min(max(_int_arg('count', MAX_RESULTS), 0), MAX_RESULTS)
    page = query.offset(start - 1).limit(count).all() if count else []
    return _response({
        'schemas': [LIST],
        'totalResults': query.count(),
        'startIndex': start,
        'itemsPerPage': len(page),
        'Resources': [_resource(scim_user) for scim_user in page],
    })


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
        _patch(scim_user, _json(PATCH))
        db.session.commit()
    return _response(_resource(scim_user))


def _attribute(name, type_='string', **properties):
    return {
        'name': name, 'type': type_, 'multiValued': False, 'required': False, 'caseExact': False,
        'mutability': 'readWrite', 'returned': 'default', 'uniqueness': 'none', **properties,
    }


@blueprint.route('/Schemas', methods=['GET'])
@blueprint.route('/Schemas/<schema_id>', methods=['GET'])
def schemas(schema_id=None):
    schema = {
        'schemas': ['urn:ietf:params:scim:schemas:core:2.0:Schema'],
        'id': USER, 'name': 'User', 'description': 'Mailbox',
        'attributes': [
            _attribute('userName', required=True, mutability='immutable', uniqueness='server'),
            _attribute('displayName'),
            _attribute('name', 'complex', subAttributes=[_attribute('formatted')]),
            _attribute('emails', 'complex', multiValued=True, subAttributes=[_attribute('value'), _attribute('primary', 'boolean')]),
            _attribute('active', 'boolean'),
            _attribute('password', mutability='writeOnly', returned='never'),
        ],
        'meta': {'resourceType': 'Schema', 'location': flask.url_for('.schemas', schema_id=USER, _external=True)},
    }
    if schema_id is not None:
        if schema_id != USER:
            raise ScimError(404, f'Schema {schema_id} not found')
        return _response(schema)
    return _response({'schemas': [LIST], 'totalResults': 1, 'startIndex': 1, 'itemsPerPage': 1, 'Resources': [schema]})


@blueprint.route('/ResourceTypes', methods=['GET'])
@blueprint.route('/ResourceTypes/<type_id>', methods=['GET'])
def resource_types(type_id=None):
    resource_type = {
        'schemas': ['urn:ietf:params:scim:schemas:core:2.0:ResourceType'],
        'id': 'User', 'name': 'User', 'endpoint': '/Users', 'schema': USER,
        'meta': {'resourceType': 'ResourceType', 'location': flask.url_for('.resource_types', type_id='User', _external=True)},
    }
    if type_id is not None:
        if type_id != 'User':
            raise ScimError(404, f'Resource type {type_id} not found')
        return _response(resource_type)
    return _response({'schemas': [LIST], 'totalResults': 1, 'startIndex': 1, 'itemsPerPage': 1, 'Resources': [resource_type]})


@blueprint.route('/ServiceProviderConfig', methods=['GET'])
def service_provider_config():
    return _response({
        'schemas': ['urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig'],
        'patch': {'supported': True},
        'bulk': {'supported': False, 'maxOperations': 0, 'maxPayloadSize': 0},
        # Only userName eq and externalId eq, which is not filter support as RFC 7644 defines it.
        'filter': {'supported': False, 'maxResults': MAX_RESULTS},
        'changePassword': {'supported': False},
        'sort': {'supported': False},
        'etag': {'supported': False},
        'authenticationSchemes': [{'type': 'oauthbearertoken', 'name': 'Bearer token', 'description': 'SCIM_TOKEN'}],
        'meta': {'resourceType': 'ServiceProviderConfig'},
    })
