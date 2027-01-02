""" Mailu admin app utilities
"""

import dns.resolver
import dns.exception
import dns.flags
import dns.rdtypes
import dns.rdatatype
import dns.rdataclass
import idna
import validators

from email_validator import EmailNotValidError
from email_validator import validate_email

import hmac
import secrets
import string
import time
from threading import Lock
from tld import get_tld
from tld import exceptions as tld_exceptions

from multiprocessing import Value
from mailu import limiter
from flask import current_app as app

import flask
import flask_login
import flask_migrate
import flask_babel
import ipaddress
from ipaddress import IPv4Address, IPv6Address

import redis
from wonderwords import RandomWord

from datetime import datetime, timedelta
from flask.json.tag import TaggedJSONSerializer
from flask.sessions import SessionMixin, SessionInterface
from itsdangerous.encoding import want_bytes
from werkzeug.datastructures import Accept, CallbackDict, LanguageAccept
from werkzeug.middleware.proxy_fix import ProxyFix

# Login configuration
login = flask_login.LoginManager()
login.login_view = "sso.login"

@login.unauthorized_handler
def handle_needs_login():
    """ redirect unauthorized requests to login page """
    from mailu import signin
    signin.remember(flask.request.full_path.rstrip('?'))
    return flask.redirect(flask.url_for('sso.login'))

# DNS stub configured to do DNSSEC enabled queries
resolver = dns.resolver.Resolver()
resolver.use_edns(0, dns.flags.DO, 1232)
resolver.flags = dns.flags.AD | dns.flags.RD

DEMO_ACCOUNT_EMAIL = 'admin@test.mailu.io'
DEMO_ACCOUNT_NOTICE = (
    'Password changes and passkey creation are disabled for this user on the '
    'demo server. You can create other users to try these features.'
)


def is_demo_account(user):
    return user.email == DEMO_ACCOUNT_EMAIL


def is_valid_localpart(localpart):
    """Validate a local-part that can be used safely in mailbox paths."""
    if not isinstance(localpart, str) or not localpart:
        return False
    # The local-part is a component of Dovecot's mailbox home path. Allowing a
    # slash here can make distinct email addresses resolve to the same path.
    if '/' in localpart:
        return False
    try:
        if any(len(candidate.encode('utf-8')) > 64
               for candidate in (localpart, localpart.lower())):
            return False
    except UnicodeEncodeError:
        return False
    try:
        validate_email(
            f'{localpart}@example.com',
            allow_smtputf8=True,
            check_deliverability=False,
            strict=True,
        )
    except EmailNotValidError:
        return False
    return True


def is_valid_email(email):
    """Validate a mailbox while preserving Mailu's existing domain policy."""
    if not isinstance(email, str) or email.count('@') != 1:
        return False
    localpart, domain = email.rsplit('@', 1)
    try:
        idna.encode(domain.lower())
    except idna.IDNAError:
        return False
    return is_valid_localpart(localpart) and bool(validators.domain(domain))


def normalize_domain_name(domain_name):
    """Return the canonical Unicode spelling of a DNS domain name."""
    if not isinstance(domain_name, str):
        raise ValueError('invalid domain name')
    domain_name = domain_name.lower().rstrip('.')
    if not domain_name:
        raise ValueError('invalid domain name')
    try:
        return idna.decode(idna.encode(domain_name))
    except idna.IDNAError as error:
        raise ValueError('invalid domain name') from error


def domain_name_variants(domain_name):
    """Include a trailing-dot spelling for records created before normalization."""
    canonical_name = normalize_domain_name(domain_name)
    return canonical_name, f'{canonical_name}.'

def has_dane_record(domain, timeout=10):
    try:
        result = resolver.resolve(f'_25._tcp.{domain}', dns.rdatatype.TLSA,dns.rdataclass.IN, lifetime=timeout)
        if result.response.flags & dns.flags.AD:
            for record in result:
                if isinstance(record, dns.rdtypes.ANY.TLSA.TLSA):
                    if record.usage in [2,3] and record.selector in [0,1] and record.mtype in [0,1,2]:
                        return True
    except dns.resolver.NoNameservers:
        # If the DNSSEC data is invalid and the DNS resolver is DNSSEC enabled
        # we will receive this non-specific exception. The safe behaviour is to
        # accept to defer the email.
        app.logger.warning(f'Unable to lookup the TLSA record for {domain}. Is the DNSSEC zone okay on https://dnsviz.net/d/{domain}/dnssec/?')
        return app.config['DEFER_ON_TLS_ERROR']
    except dns.exception.Timeout:
        app.logger.warning(f'Timeout while resolving the TLSA record for {domain} ({timeout}s).')
    except (dns.resolver.NXDOMAIN, dns.name.EmptyLabel):
        pass # this is expected, not TLSA record is fine
    except Exception as e:
        app.logger.info(f'Error while looking up the TLSA record for {domain} {e}')
        pass

# Rate limiter
limiter = limiter.LimitWraperFactory()

def normalize_ip(ip) -> IPv4Address | IPv6Address:
    # Dual-stack listeners see IPv4 clients as IPv4-mapped IPv6 addresses (::ffff:a.b.c.d)
    addr = ipaddress.ip_address(ip)
    if addr.version == 6 and addr.ipv4_mapped:
        return addr.ipv4_mapped
    return addr

def extract_network_from_ip(ip):
    n = ipaddress.ip_network(str(normalize_ip(ip)))
    if n.version == 4:
        return str(n.supernet(prefixlen_diff=(32-app.config["AUTH_RATELIMIT_IP_V4_MASK"])).network_address)
    else:
        return str(n.supernet(prefixlen_diff=(128-app.config["AUTH_RATELIMIT_IP_V6_MASK"])).network_address)

def is_exempt_from_ratelimits(ip):
    ip = normalize_ip(ip)
    return any(ip in cidr for cidr in app.config['AUTH_RATELIMIT_EXEMPTION'])

def is_ip_in_subnet(ip, subnets=[]):
    if isinstance(subnets, str):
        subnets = [subnets]
    ip = normalize_ip(ip)
    try:
        return any(ip in cidr for cidr in [ipaddress.ip_network(subnet, strict=False) for subnet in subnets])
    except:
        app.logger.debug(f'Unable to parse {subnets!r}, assuming {ip!r} is not in the set')
        return False

# Application translation
babel = flask_babel.Babel()

def _browser_locale():
    """Resolve each language range before comparing client preferences."""
    translations = app.config.translations
    languages = []
    for language, quality in flask.request.accept_languages:
        parts = language.lower().replace('_', '-').split('-')
        if parts[0] == 'zh':
            if len(parts) == 1 and quality == 0:
                # Reject both scripts for a blanket Chinese exclusion.
                languages.append(('zh_Hant', 0))
            # An explicit script takes precedence over the region.
            script = parts[1] if len(parts) > 1 and len(parts[1]) == 4 else None
            region_index = 2 if script else 1
            region = parts[region_index] if len(parts) > region_index else None
            traditional = script == 'hant' or (script != 'hans' and region in ('tw', 'hk', 'mo'))
            language = 'zh_Hant' if traditional else 'zh'
        elif language != '*':
            language = LanguageAccept([(language, 1)]).best_match(translations) or language
        languages.append((language, quality))

    accepted = Accept(languages)
    # Preserve header order for equal weights; wildcard matches retain server order.
    candidates = dict.fromkeys(language for language, _ in accepted if language in translations)
    candidates.update(dict.fromkeys(translations))
    # Ranges have already been resolved. Avoid a second primary-language fallback
    # that could select a different Chinese script or revive a q=0 exclusion.
    return accepted.best_match(candidates) or app.config['BABEL_DEFAULT_LOCALE']


def get_locale_name(locale=None):
    """Return the native language name, distinguishing the Chinese scripts."""
    language = str(locale or get_locale())
    if language == 'zh':
        return '简体中文'
    if language == 'zh_Hant':
        return '繁體中文'
    return app.config.translations[language].get_language_name().title()


def get_locale():
    """ selects locale for translation """
    if not app.config['SESSION_COOKIE_NAME'] in flask.request.cookies:
        return _browser_locale()
    language = flask.session.get('language')
    if language == 'zh_Hant_TW':
        language = flask.session['language'] = 'zh_Hant'
    if not language in app.config.translations:
        language = _browser_locale()
        flask.session['language'] = language
    return language


# Proxy fixer
class PrefixMiddleware(object):
    """ fix proxy headers """
    def __init__(self):
        self.app = None

    def __call__(self, environ, start_response):
        return self.app(environ, start_response)

    def init_app(self, app):
        self.app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
        app.wsgi_app = self

proxy = PrefixMiddleware()


# Data migrate
migrate = flask_migrate.Migrate()

# session store (inspired by https://github.com/mbr/flask-kvsession)
class RedisStore:
    """ Stores session data in a redis db. """

    def __init__(self, redisstore):
        self.redis = redisstore

    def get(self, key):
        """ load item from store. """
        value = self.redis.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def put(self, key, value, ttl=None):
        """ save item to store. """
        if ttl:
            self.redis.setex(key, int(ttl), value)
        else:
            self.redis.set(key, value)

    def put_if_exists(self, key, value, ttl=None):
        """ Update an item only if it has not been deleted. """
        options = {'ex': int(ttl)} if ttl else {}
        return self.redis.set(key, value, xx=True, **options)

    def delete(self, key):
        """ delete item from store. """
        self.redis.delete(key)

    def list(self, prefix=None):
        """ return list of keys starting with prefix """
        if prefix:
            prefix += b'*'
        return list(self.redis.scan_iter(match=prefix))

class DictStore:
    """ Stores session data in a python dict. """

    def __init__(self):
        self.dict = {}
        self.lock = Lock()

    @staticmethod
    def _key(key):
        """ Keys are bytes, as Redis returns them. """
        return key.encode() if isinstance(key, str) else key

    def get(self, key):
        """ load item from store. """
        return self.dict[self._key(key)]

    def put(self, key, value, ttl=None):
        """ save item to store. """
        self.dict[self._key(key)] = value

    def delete(self, key):
        """ delete item from store. """
        key = self._key(key)
        with self.lock:
            self.dict.pop(key, None)

    def put_if_exists(self, key, value, ttl=None):
        """ Update an item only if it has not been deleted. """
        key = self._key(key)
        with self.lock:
            if key not in self.dict:
                return False
            self.dict[key] = value
            return True

    def list(self, prefix=None):
        """ return list of keys starting with prefix """
        if prefix is None:
            return list(self.dict.keys())
        return [key for key in self.dict if key.startswith(prefix)]

class MailuSession(CallbackDict, SessionMixin):
    """ Custom flask session storage. """

    # default modified to false
    modified = False

    def __init__(self, key=None, app=None):

        self.app = app or flask.current_app

        initial = None

        key = want_bytes(key)
        if parsed := self.app.session_config.parse_key(key, self.app):
            try:
                initial = self.app.session_config.session_serializer.loads(
                    self.app.session_store.get(key)
                )
            except (KeyError, ValueError, TypeError, RecursionError):
                # The session was not found or its JSON data is invalid.
                # => start new session
                pass
            else:
                if isinstance(initial, dict):
                    (self._uid, self._sid, self._created) = parsed
                    self._key = key
                else:
                    initial = None

        if initial is None:
            # start new session
            self.new = True
            self._uid = None
            self._sid = None
            self._created = self.app.session_config.gen_created()
            self._key = None

        def _on_update(obj):
            obj.modified = True

        CallbackDict.__init__(self, initial, _on_update)

    @property
    def saved(self):
        """ this reflects if the session was saved. """
        return self._key is not None

    @property
    def sid(self):
        """ this reflects the session's id. """
        if self._sid is None or self._uid is None or self._created is None:
            return None
        return b''.join([self._uid, self._sid, self._created])

    def destroy(self):
        """ destroy session for security reasons. """
        self.delete()

        self._uid = None
        self._sid = None
        self._created = None

        self.clear()

        self.modified = True
        self.new = False

    def regenerate(self):
        """ generate new id for session to avoid `session fixation`. """
        self.delete(clear_token=False)
        self._sid = None
        self.modified = True

    def delete(self, clear_token=True):
        """ Delete stored session. """
        if self.saved:
            if clear_token and 'webmail_token' in self:
                self.app.session_store.delete(self['webmail_token'])
            self.app.session_store.delete(self._key)
            self._key = None

    def save(self):
        """ Save session to store. """
        set_cookie = False
        # Session keys are scoped to the authenticated identity. A browser can
        # carry a saved anonymous session through login, so refresh the UID
        # prefix whenever Flask-Login changes _user_id.
        uid = self.app.session_config.gen_uid(self.get('_user_id', ''))
        if self._uid != uid:
            if self._uid is not None:
                self.delete(clear_token=False)
                self._sid = None
            self._uid = uid

        # destroy() clears the creation time; a destroyed session that is
        # written to again (for example by a flash message) is a new session.
        if self._created is None:
            self._created = self.app.session_config.gen_created()

        # create new session id for new or regenerated sessions and force setting the cookie
        if self._sid is None:
            self._sid = self.app.session_config.gen_sid()
            set_cookie = True
            if 'webmail_token' in self:
                self.app.session_store.put(self['webmail_token'],
                        self.sid,
                        self.app.config['PERMANENT_SESSION_LIFETIME'],
                )

        # get new session key
        key = self.sid

        # delete old session if key has changed
        if key != self._key:
            self.delete()

        # A concurrent revocation may have deleted this key since it was
        # loaded. Do not recreate it when this response finishes.
        value = self.app.session_config.session_serializer.dumps(dict(self))
        if key == self._key:
            if not self.app.session_store.put_if_exists(
                key, value, app.config['SESSION_TIMEOUT']
            ):
                return False
        else:
            self.app.session_store.put(key, value, app.config['SESSION_TIMEOUT'])

        self._key = key

        self.new = False
        self.modified = False

        return set_cookie

class MailuSessionConfig:
    """ Stores sessions crypto config """

    # default size of session key parts
    uid_bits = 64 # default if SESSION_KEY_BITS is not set in config
    sid_bits = 128 # for now. must be multiple of 8!
    time_bits = 32 # for now. must be multiple of 8!

    def __init__(self, app=None):

        if app is None:
            app = flask.current_app

        bits = app.config.get('SESSION_KEY_BITS', self.uid_bits)
        if not 64 <= bits <= 256:
            raise ValueError('SESSION_KEY_BITS must be between 64 and 256!')

        uid_bytes = bits//8 + (bits%8>0)
        sid_bytes = self.sid_bits//8

        key = want_bytes(app.secret_key)

        self.session_serializer = TaggedJSONSerializer()

        self._hmac    = hmac.new(hmac.digest(key, b'SESSION_UID_HASH', digest='sha256'), digestmod='sha256')
        self._uid_len = uid_bytes
        self._uid_b64 = len(self._encode(bytes(uid_bytes)))
        self._sid_len = sid_bytes
        self._sid_b64 = len(self._encode(bytes(sid_bytes)))
        self._key_min = self._uid_b64 + self._sid_b64
        self._key_max = self._key_min + len(self._encode(bytes(self.time_bits//8)))

    def gen_sid(self):
        """ Generate random session id. """
        return self._encode(secrets.token_bytes(self._sid_len))

    def gen_uid(self, uid):
        """ Generate hashed user id part of session key. """
        _hmac = self._hmac.copy()
        _hmac.update(want_bytes(uid))
        return self._encode(_hmac.digest()[:self._uid_len])

    def gen_created(self, now=None):
        """ Generate base64 representation of creation time. """
        return self._encode(int(now or time.time()).to_bytes(8, byteorder='big').lstrip(b'\0'))

    def parse_key(self, key, app=None, now=None):
        """ Split key into sid, uid and creation time. """

        if app is None:
            app = flask.current_app

        if not (isinstance(key, bytes) and self._key_min <= len(key) <= self._key_max):
            return None

        uid = key[:self._uid_b64]
        sid = key[self._uid_b64:self._key_min]
        crt = key[self._key_min:]

        # validate if parts are decodeable
        created = self._decode(crt)
        if created is None or self._decode(uid) is None or self._decode(sid) is None:
            return None

        # validate creation time
        if now is None:
            now = int(time.time())
        created = int.from_bytes(created, byteorder='big')
        if not created <= now <= created + app.config['PERMANENT_SESSION_LIFETIME']:
            return None

        return (uid, sid, crt)

    def _encode(self, value):
        return secrets.base64.urlsafe_b64encode(value).rstrip(b'=')

    def _decode(self, value):
        try:
            return secrets.base64.urlsafe_b64decode(value + b'='*(4-len(value)%4))
        except secrets.binascii.Error:
            return None

class MailuSessionInterface(SessionInterface):
    """ Custom flask session interface. """

    def open_session(self, app, request):
        """ Load or create session. """
        return MailuSession(request.cookies.get(app.config['SESSION_COOKIE_NAME'], None), app)

    def save_session(self, app, session, response):
        """ Save modified session. """

        # If the session is modified to be empty, remove the cookie.
        # If the session is empty, return without setting the cookie.
        if not session:
            if session.modified:
                session.delete()
                response.delete_cookie(
                    app.config['SESSION_COOKIE_NAME'],
                    domain=self.get_cookie_domain(app),
                    path=self.get_cookie_path(app),
                )
            return

        # Add a "Vary: Cookie" header if the session was accessed
        if session.accessed:
            response.vary.add('Cookie')

        # save session and update cookie if necessary
        if session.save():
            response.set_cookie(
                app.config['SESSION_COOKIE_NAME'],
                session.sid.decode('ascii'),
                expires=datetime.now()+timedelta(seconds=app.config['PERMANENT_SESSION_LIFETIME']),
                httponly=self.get_cookie_httponly(app),
                domain=self.get_cookie_domain(app),
                path=self.get_cookie_path(app),
                secure=self.get_cookie_secure(app),
                samesite=self.get_cookie_samesite(app)
            )

class MailuSessionExtension:
    """ Server side session handling """

    @staticmethod
    def cleanup_sessions(app=None):
        """ Remove invalid or expired sessions. """

        app = app or flask.current_app
        now = int(time.time())

        count = 0
        for key in app.session_store.list():
            if key.startswith(b'token-'):
                if sessid := app.session_store.get(key):
                    if not app.session_config.parse_key(sessid, app, now=now):
                        app.session_store.delete(sessid)
                        app.session_store.delete(key)
                        count += 1
                else:
                    app.session_store.delete(key)
                    count += 1
            elif not app.session_config.parse_key(key, app, now=now):
                app.session_store.delete(key)
                count += 1

        return count

    @staticmethod
    def prune_sessions(uid=None, keep=None, app=None):
        """ Remove sessions
            uid: remove all sessions (NONE) or sessions belonging to a specific user
            keep: keep listed sessions
        """

        keep = keep or set()
        app = app or flask.current_app

        prefix = None if uid is None else app.session_config.gen_uid(uid)
        keys = app.session_store.list(prefix)

        count = 0
        for key in dict.fromkeys(keys):
            if key not in keep and not key.startswith(b'token-'):
                app.session_store.delete(key)
                count += 1

        return count

    def init_app(self, app):
        """ Replace session management of application. """

        redis_session = False

        if app.config.get('MEMORY_SESSIONS'):
            # in-memory session store for use in development
            app.session_store = DictStore()

        else:
            # redis-based session store for use in production
            redis_session = True
            app.session_store = RedisStore(
                redis.StrictRedis().from_url(app.config['SESSION_STORAGE_URL'])
            )

        app.session_config = MailuSessionConfig(app)
        app.session_interface = MailuSessionInterface()
        if redis_session:
            # clean expired sessions once on first use in case lifetime was changed
            with app.app_context():
                with cleaned.get_lock():
                    if not cleaned.value:
                        cleaned.value = True
                        app.logger.info('cleaning session store')
                        MailuSessionExtension.cleanup_sessions(app)

cleaned = Value('i', False)
session = MailuSessionExtension()

# this is used by the webmail to authenticate IMAP/SMTP
def verify_temp_token(email, token):
    try:
        if token.startswith('token-'):
            if sessid := app.session_store.get(token):
                session = MailuSession(sessid, app)
                if session.get('_user_id', '') == email:
                    return True
    except:
        pass

def gen_temp_token(email, session):
    token = session.get('webmail_token', 'token-'+secrets.token_urlsafe())
    session['webmail_token'] = token
    app.session_store.put(token,
            session.sid,
            app.config['PERMANENT_SESSION_LIFETIME'],
    )
    return token

def isBadOrPwned(form):
    try:
        if len(form.pw.data) < 8:
            return "This password is too short."
        breaches = int(form.pwned.data)
    except ValueError:
        breaches = -1
    if breaches > 0:
        return f"This password appears in {breaches} data breaches! It is not unique; please change it."
    return None

def formatCSVField(field):
    if not field.data:
        field.data = ''
        return
    if isinstance(field.data,str):
        data = field.data.replace(" ","").split(",")
    else:
        data = field.data
    field.data = ", ".join(data)

# All tokens are 32 characters hex lowercase
def is_app_token(candidate):
    if len(candidate) == 32 and all(c in string.hexdigits[:-6] for c in candidate):
        return True
    return False

def truncated_pw_hash(pw):
    return hmac.new(app.truncated_pw_key, bytearray(pw, 'utf-8'), 'sha256').hexdigest()[:6]



def generate_anonymous_alias_localpart(hostname=None):
    """Generate a localpart for an anonymous alias.

    Pattern:
    - With hostname: hostname_prefix.randomword (e.g., groupon.banana)
    - Without hostname: random_token

    Args:
        hostname: Optional website hostname (e.g., 'www.groupon.com', 'https://example.com/path')

    Returns:
        The localpart string (without @domain)
    """

    hostname_prefix = None
    if hostname:
        host_with_scheme = hostname if '://' in hostname else f'http://{hostname}'
        try:
            obj = get_tld(host_with_scheme, as_object=True, fix_protocol=True)
            if obj is not None:
                hostname_prefix = obj.domain
        except (tld_exceptions.TldDomainNotFound, tld_exceptions.TldBadUrl):
            hostname_prefix = None
    
    if hostname_prefix:
        hostname_prefix = ''.join(c for c in hostname_prefix.lower() if c.isalnum())

        # Try to get a random word for hostname-based aliases
        random_part = None
        try:
            rw = RandomWord()
            candidate = rw.word(
                word_min_length=5,
                word_max_length=10,
                regex=r"[A-Za-z]+",
            )
            if candidate and isinstance(candidate, str):
                w = candidate.strip().lower()
                if w.isalpha():
                    random_part = w
        except Exception:
            pass

        if random_part is None:
            random_part = ''.join(secrets.choice(string.ascii_lowercase) for _ in range(10))

        return f"{hostname_prefix}.{random_part}"

    # No hostname: return short random token
    return secrets.token_urlsafe(12)


def check_credentials_for_api(user, password, ip):
    """Check credentials for API authentication using app tokens only.
    
    This function validates that the provided password is an app token for the user.
    Direct password authentication is NOT supported for API access - users must use tokens.
    
    Args:
        user: The User model object
        password: The app token to verify
        ip: The IP address of the client
        
    Returns:
        True if the token is valid, False otherwise
    """
    if not user or not user.enabled:
        return False
    
    # Only allow app tokens, not passwords
    if is_app_token(password):
        for token in user.tokens:
            if token.check_password(password):
                if not token.ip or is_ip_in_subnet(ip, token.ip):
                    return True
                else:
                    return False  # Token is valid but IP is restricted
    
    return False
