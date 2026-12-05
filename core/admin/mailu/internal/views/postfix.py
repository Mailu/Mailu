from mailu import models, utils
from mailu.internal import internal
from flask import current_app as app

import flask
import idna
import re
import sqlalchemy.exc
import srslib

SRS_HASH_LENGTH = 4


def _has_full_srs_hash(address):
    """Reject shortened SRS hashes before srslib validates them.

    srslib checks a hash using the length supplied in the address. Requiring
    Mailu's configured output length prevents an attacker from trying shorter
    prefixes of a valid recipient hash.
    """
    if address.count('@') != 1:
        return False
    localpart = address.rsplit('@', 1)[0]
    if (localpart[:4].upper() not in ('SRS0', 'SRS1')
            or len(localpart) < 6
            or localpart[4] not in '-=+'):
        return False
    hash_value, separator, _ = localpart[5:].partition('=')
    return bool(separator and len(hash_value) == SRS_HASH_LENGTH)


def _unsupported_address(address, require_mailbox=False):
    """ Return True for a lookup key Mailu cannot resolve: an address with
    more than one ``@`` or a quoted local part. Binding such a key in
    ``resolve_destination`` lets ``IdnaEmail.process_bind_param`` raise (the
    local part still contains an ``@``), which SQLAlchemy surfaces as a
    ``StatementError`` and 500s the endpoint. Postfix then treats the lookup as
    a temporary failure and retries — tripping the sender rate limit (#3252).
    The resolve-path endpoints must answer 404 instead. """
    if ((require_mailbox and address.count('@') != 1)
            or address.count('@') > 1 or address.startswith('"')):
        return True
    domain = address.rsplit('@', 1)[-1]
    try:
        idna.encode(domain.lower())
    except idna.IDNAError:
        return True
    return False

@internal.route("/postfix/dane/<domain_name>")
def postfix_dane_map(domain_name):
    return flask.jsonify('dane-only') if utils.has_dane_record(domain_name) else flask.abort(404)

@internal.route("/postfix/domain/<domain_name>")
def postfix_mailbox_domain(domain_name):
    if _unsupported_address(domain_name) or re.match(r'^\[.*\]$', domain_name):
        return flask.abort(404)
    domain = models.Domain.query.with_entities(models.Domain.name).filter_by(name=domain_name).first()
    if domain:
        return flask.jsonify(domain[0])
    alternative = models.Alternative.query.with_entities(models.Alternative.domain_name).filter_by(name=domain_name).first()
    return flask.jsonify(alternative[0]) if alternative else flask.abort(404)


@internal.route("/postfix/domain-quota", methods=["POST"])
def postfix_domain_quota():
    """Best-effort quota policy check called by Postfix for inbound RCPTs."""
    data = flask.request.get_json(silent=True)
    if not isinstance(data, dict):
        return flask.jsonify({'error': 'Expected a JSON object'}), 400
    recipient = data.get('recipient')
    size = data.get('size', 0)
    if not isinstance(recipient, str) or recipient.count('@') != 1:
        return flask.jsonify({'error': 'Invalid recipient'}), 400
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return flask.jsonify({'error': 'Invalid message size'}), 400

    from mailu.domain_quota import check_domain_quota
    return flask.jsonify(check_domain_quota(recipient, size))


@internal.route("/postfix/mailbox/<path:email>")
def postfix_mailbox_map(email):
    if _unsupported_address(email, require_mailbox=True):
        return flask.abort(404)
    try:
        user = models.User.query.with_entities(models.User.email).filter_by(_email=email).first()
    except sqlalchemy.exc.StatementError:
        user = None
    return flask.jsonify(user[0]) if user else flask.abort(404)


@internal.route("/postfix/alias/<path:alias>")
def postfix_alias_map(alias):
    if _unsupported_address(alias):
        return flask.abort(404)
    localpart, domain_name = models.Email.resolve_domain(alias)
    if localpart is None:
        return flask.jsonify(domain_name)
    if destinations := models.Email.resolve_destination(localpart, domain_name):
        return flask.jsonify(",".join(idna_encode(destinations)))
    return flask.abort(404)

@internal.route("/postfix/transport/<path:email>")
def postfix_transport(email):
    if _unsupported_address(email) or email == '*' or re.match(r'(^|.*@)\[.*\]$', email):
        return flask.abort(404)
    _, domain_name = models.Email.resolve_domain(email)
    relay = models.Relay.query.with_entities(models.Relay.name, models.Relay.smtp).filter_by(name=domain_name).first()
    if not relay:
        flask.abort(404)
    relay_name, relay_smtp = relay
    target = relay_smtp.lower()
    port = None
    use_lmtp = False
    use_mx = False
    # strip prefixes mx: and lmtp:
    if target.startswith('mx:'):
        target = target[3:]
        use_mx = True
    elif target.startswith('lmtp:'):
        target = target[5:]
        use_lmtp = True
    # split host:port or [host]:port
    if target.startswith('['):
        if use_mx or ']' not in target:
            # invalid target (mx: and [] or missing ])
            flask.abort(400)
        host, rest = target[1:].split(']', 1)
        if rest.startswith(':'):
            port = rest[1:]
        elif rest:
            # invalid target (rest should be :port)
            flask.abort(400)
    else:
        if target.count(':') > 1:
            # invalid target (unbracketed IPv6 address, must be [host]:port)
            flask.abort(400)
        if ':' in target:
            host, port = target.rsplit(':', 1)
        else:
            host = target
    # default for empty host part is mx:domain
    if not host:
        if not use_lmtp:
            host = relay_name.lower()
            use_mx = True
        else:
            # lmtp: needs a host part
            flask.abort(400)
    # detect ipv6 address or encode host
    if ':' in host:
        host = f'ipv6:{host}'
    else:
        try:
            host = idna.encode(host).decode('ascii')
        except idna.IDNAError:
            # invalid host (fqdn not encodable)
            flask.abort(400)
    # validate port
    if port is not None:
        try:
            port = int(port, 10)
        except ValueError:
            # invalid port (should be numeric)
            flask.abort(400)
    # create transport
    transport = 'lmtp' if use_lmtp else 'smtp'
    # use [] when not using MX lookups or host is an ipv6 address
    if host.startswith('ipv6:') or (not use_lmtp and not use_mx):
        host = f'[{host}]'
    # create port suffix
    port = '' if port is None else f':{port}'
    return flask.jsonify(f'{transport}:{host}{port}')


@internal.route("/postfix/recipient/map/<path:recipient>")
def postfix_recipient_map(recipient):
    """ Rewrite the envelope recipient if it is a valid SRS address.

    This is meant for bounces to go back to the original sender.
    """
    srs = srslib.SRS(flask.current_app.srs_key, hash_length=SRS_HASH_LENGTH)
    if _has_full_srs_hash(recipient) and srslib.SRS.is_srs_address(recipient):
        try:
            return flask.jsonify(srs.reverse(recipient))
        except srslib.Error as error:
            return flask.abort(404)
    return flask.abort(404)


@internal.route("/postfix/sender/map/<path:sender>")
def postfix_sender_map(sender):
    """ Rewrite the envelope sender in case the mail was not emitted by us.

    This is for bounces to come back the reverse path properly.
    """
    srs = srslib.SRS(flask.current_app.srs_key, hash_length=SRS_HASH_LENGTH)
    domain = flask.current_app.config["DOMAIN"]
    try:
        localpart, domain_name = models.Email.resolve_domain(sender)
    except Exception as error:
        return flask.abort(404)
    if models.Domain.query.with_entities(models.Domain.name).filter_by(name=domain_name).first():
        return flask.abort(404)
    return flask.jsonify(srs.forward(sender, domain))


@internal.route("/postfix/sender/login/<path:sender>")
def postfix_sender_login(sender):
    if _unsupported_address(sender):
        return flask.abort(404)
    wildcard_senders = [s for s in flask.current_app.config.get('WILDCARD_SENDERS', '').lower().replace(' ', '').split(',') if s]
    localpart, domain_name = models.Email.resolve_domain(sender)
    if localpart is None:
        return flask.jsonify(",".join(wildcard_senders)) if wildcard_senders else flask.abort(404)
    localpart = localpart[:next((i for i, ch in enumerate(localpart) if ch in flask.current_app.config.get('RECIPIENT_DELIMITER')), None)]
    destinations = set(models.Email.resolve_destination(
        localpart, domain_name, ignore_forward_keep=True, include_forwarding=False
    ) or [])
    destinations.update(wildcard_senders)
    # allow_spoofing lets a user authenticate as other senders, but only within
    # their own domain — scoping the lookup to the sender's domain prevents a
    # domain manager from granting themselves cross-domain spoofing (#2686).
    destinations.update(i[0] for i in models.User.query.filter_by(allow_spoofing=True, domain_name=domain_name).with_entities(models.User.email).all())
    if destinations:
        return flask.jsonify(",".join(idna_encode(destinations)))
    return flask.abort(404)

@internal.route("/postfix/sender/rate/<path:sender>")
def postfix_sender_rate(sender):
    """ Rate limit outbound emails per sender login
    """
    if sender in flask.current_app.config['MESSAGE_RATELIMIT_EXEMPTION']:
        flask.abort(404)
    if _unsupported_address(sender, require_mailbox=True):
        return flask.abort(404)
    user = models.User.query.with_entities(models.User.email).filter_by(_email=sender).first()
    if not user:
        flask.abort(404)
    limiter = utils.limiter.get_limiter(flask.current_app.config['MESSAGE_RATELIMIT'], 'sender', user[0])
    return flask.abort(404) if limiter.hit() else flask.jsonify("450 4.2.1 You are sending too many emails too fast.")

# idna encode domain part of each address in list of addresses
def idna_encode(addresses):
    return [
        f"{localpart}@{idna.encode(domain).decode('ascii')}"
        for (localpart, domain) in
        (address.rsplit("@", 1) for address in addresses)
    ]
