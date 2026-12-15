from mailu import models, sso_policy, utils
from flask import current_app as app
from socrate import system

import urllib
import ipaddress
import sqlalchemy.exc

SUPPORTED_AUTH_METHODS = ["none", "plain"]


STATUSES = {
    "authentication": ("Authentication credentials invalid", {
        "imap": "AUTHENTICATIONFAILED",
        "smtp": "535 5.7.8",
        "submission": "535 5.7.8",
        "lmtp": "535 5.7.8",
        "pop3": "-ERR Authentication failed",
        "sieve": "AuthFailed"
    }),
    "encryption": ("Must issue a STARTTLS command first", {
        "imap": "PRIVACYREQUIRED",
        "smtp": "530 5.7.0",
        "submission": "530 5.7.0",
        "lmtp": "530 5.7.0",
        "pop3": "-ERR Authentication canceled.",
        "sieve": "ENCRYPT-NEEDED"
    }),
    "ratelimit": ("Temporary authentication failure (rate-limit)", {
        "imap": "LIMIT",
        "smtp": "451 4.3.2",
        "submission": "451 4.3.2",
        "lmtp": "451 4.3.2",
        "pop3": "-ERR [LOGIN-DELAY] Retry later",
        "sieve": "AuthFailed"
    }),
    "temporary": ("Temporary authentication failure", {
        "imap": "UNAVAILABLE",
        "smtp": "454 4.7.0",
        "submission": "454 4.7.0",
        "lmtp": "454 4.7.0",
        "pop3": "-ERR [SYS/TEMP] Temporary authentication failure",
        "sieve": "AuthFailed"
    }),
}

WEBMAIL_PORTS = ['14190', '10143', '10025']

def check_credentials(user, password, ip, protocol=None, auth_port=None, source_port=None, raw_user=None):
    if not user or not user.enabled or (protocol == "imap" and not user.enable_imap and not auth_port in WEBMAIL_PORTS) or (protocol == "pop3" and not user.enable_pop):
        app.logger.info(f'Login attempt for: {user or raw_user!r}/{protocol}/{auth_port} from: {ip}/{source_port}: failed: account disabled')
        return False
    # webmails
    if auth_port in WEBMAIL_PORTS and password.startswith('token-'):
        if utils.verify_temp_token(user.get_id(), password):
            app.logger.debug(f'Login attempt for: {user}/{protocol}/{auth_port} from: {ip}/{source_port}: success: webmail-token')
            return True
    if utils.is_app_token(password):
        for token in user.tokens:
            if token.check_password(password):
                if not sso_policy.allowed(user, token.auth_method):
                    app.logger.info(f'Login attempt for: {user}/{protocol}/{auth_port} from: {ip}/{source_port}: failed: token-{token.id} was not created after a single sign-on: {token.comment or ""!r}')
                    return False
                if not token.ip or utils.is_ip_in_subnet(ip, token.ip):
                    app.logger.info(f'Login attempt for: {user}/{protocol}/{auth_port} from: {ip}/{source_port}: success: token-{token.id}: {token.comment or ""!r}')
                    return True
                else:
                    app.logger.info(f'Login attempt for: {user}/{protocol}/{auth_port} from: {ip}/{source_port}: failed: badip: token-{token.id}: {token.comment or ""!r}')
                    return False # we can return directly here since the token is valid
        # an app-token-shaped secret that matched no token is a failure; do not fall
        # through to the (expensive, rate-limit-exempt) password check
        return False
    if sso_policy.required(user):
        app.logger.info(f'Login attempt for: {user}/{protocol}/{auth_port} from: {ip}/{source_port}: failed: single sign-on is required')
        return False
    if user.check_password(password):
        if app.config['AUTH_REQUIRE_TOKENS'] and not protocol in ['web', 'sso']:
            app.logger.info(f'Login attempt for: {user}/{protocol}/{auth_port} from: {ip}/{source_port}: failed: password ok, but a token is required')
            return False
        else:
            app.logger.info(f'Login attempt for: {user}/{protocol}/{auth_port} from: {ip}/{source_port}: success: password')
            sso_policy.password_used(user, protocol)
            return True
    app.logger.info(f'Login attempt for: {user}/{protocol}/{auth_port} from: {ip}/{source_port}: failed: badauth: {utils.truncated_pw_hash(password)}')
    return False

def handle_authentication(headers):
    """ Handle an HTTP nginx authentication request
    See: http://nginx.org/en/docs/mail/ngx_mail_auth_http_module.html#protocol
    """
    method = headers["Auth-Method"].lower()
    protocol = headers["Auth-Protocol"].lower()
    # Incoming mail, no authentication
    if method in ['', 'none'] and protocol in ['smtp', 'lmtp']:
        server, port = get_server(protocol, False)
        if app.config["INBOUND_TLS_ENFORCE"] and protocol == 'smtp':
            if "Auth-SSL" in headers and headers["Auth-SSL"] == "on":
                return {
                    "Auth-Status": "OK",
                    "Auth-Server": server,
                    "Auth-Port": port
                }
            else:
                status, code = get_status(protocol, "encryption")
                return {
                    "Auth-Status": status,
                    "Auth-Error-Code" : code,
                    "Auth-Wait": 0
                }
        else:
            return {
                "Auth-Status": "OK",
                "Auth-Server": server,
                "Auth-Port": port
            }
    # Authenticated user
    elif method in ['plain', 'login']:
        is_valid_user = False
        user_email = 'invalid'
        password = 'invalid'
        try:
            user_email = urllib.parse.unquote(headers["Auth-User"])
            password = urllib.parse.unquote(headers["Auth-Pass"])
            ip = urllib.parse.unquote(headers["Client-Ip"])
        except:
            app.logger.warning(f'Received undecodable user/password from front: {headers.get("Auth-User", "")!r}')
        else:
            try:
                user = models.db.session.get(models.User, user_email) if '@' in user_email else None
                is_valid_user = user is not None
                ip = urllib.parse.unquote(headers["Client-Ip"])
                if check_credentials(user, password, ip, protocol, headers["Auth-Port"], headers['Client-Port'], user_email):
                    server, port = get_server(headers["Auth-Protocol"], True)
                    return {
                        "Auth-Status": "OK",
                        "Auth-Server": server,
                        "Auth-User": user_email,
                        "Auth-User-Exists": is_valid_user,
                        "Auth-Port": port
                    }
            except sqlalchemy.exc.OperationalError as exc:
                app.logger.warning(f'Temporary authentication failure for {user_email!r}: {exc}')
                try:
                    models.db.session.remove()
                except sqlalchemy.exc.SQLAlchemyError:
                    app.logger.exception('Failed to reset the database session after an authentication error')
                status, code = get_status(protocol, "temporary")
                return {
                    "Auth-Status": status,
                    "Auth-Error-Code": code,
                    "Auth-User": user_email,
                    "Auth-Wait": 0
                }
            except sqlalchemy.exc.StatementError as exc:
                exc = str(exc).split('\n', 1)[0]
                app.logger.warning(f'Invalid user {user_email!r}: {exc}')
        status, code = get_status(protocol, "authentication")
        return {
            "Auth-Status": status,
            "Auth-Error-Code": code,
            "Auth-User": user_email,
            "Auth-User-Exists": is_valid_user,
            "Auth-Wait": 0
        }
    # Unexpected
    raise Exception(f"SHOULD NOT HAPPEN {protocol} {method}")


def get_status(protocol, status):
    """ Return the proper error code depending on the protocol
    """
    status, codes = STATUSES[status]
    return status, codes[protocol]

def get_server(protocol, authenticated=False):
    if protocol == 'imap':
        hostname, port = app.config['IMAP_ADDRESS'], 143
    elif protocol == 'pop3':
        hostname, port = app.config['IMAP_ADDRESS'], 110
    elif protocol == 'smtp':
        if authenticated:
            hostname, port = app.config['SMTP_ADDRESS'], 10025
        else:
            hostname, port = app.config['SMTP_ADDRESS'], 25
    elif protocol == 'submission':
        # Dovecot on the IMAP service owns the mailbox storage and handles
        # BURL/URLAUTH before relaying the message to Postfix.
        hostname, port = app.config['IMAP_ADDRESS'], 2587
    elif protocol == 'lmtp':
        hostname, port = app.config['IMAP_ADDRESS'], 2525
    elif protocol == 'sieve':
        hostname, port = app.config['IMAP_ADDRESS'], 4190
    try:
        # test if hostname is already resolved to an ip address
        ipaddress.ip_address(hostname)
    except:
        # hostname is not an ip address - so we need to resolve it
        hostname = system.resolve_hostname(hostname)
    return hostname, port
