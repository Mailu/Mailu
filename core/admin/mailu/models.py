""" Mailu config storage model
"""

import os
import json
import base64
import hashlib
import secrets
import secrets
import unicodedata

from datetime import date, datetime, timedelta, timezone
from email.mime import text, multipart
from itertools import chain

import flask_sqlalchemy
import sqlalchemy
import passlib.context
import passlib.hash
import passlib.registry
import logging
import os
import smtplib
import idna
import dns.resolver
import dns.exception

from flask import current_app as app
from sqlalchemy.ext import declarative
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.inspection import inspect
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.orm import validates
from werkzeug.utils import cached_property

from mailu import dkim, utils


def snappymail_storage_localpart(localpart):
    """Return the localpart SnappyMail uses as its storage directory name."""
    return ''.join(
        '-' if char in '|\\?*<":>+[]/&' or unicodedata.category(char).startswith('C') else char
        for char in localpart.lower()
    )


# silence AttributeError: module 'bcrypt' has no attribute '__about__'
logging.getLogger('passlib').setLevel(logging.ERROR)


@sqlalchemy.event.listens_for(sqlalchemy.engine.Engine, 'handle_error')
def _pg8000_integrity_errors(context):
    """ pg8000 reports only unique violations as IntegrityError; foreign key,
    not-null and check violations arrive as ProgrammingError. Report every
    integrity constraint violation (SQLSTATE class 23) as IntegrityError, as
    the other drivers do, so that callers can handle them.
    """
    if context.dialect is None or context.dialect.driver != 'pg8000':
        return None
    if isinstance(context.sqlalchemy_exception, sqlalchemy.exc.IntegrityError):
        return None
    original = context.original_exception
    details = original.args[0] if original.args else None
    if isinstance(details, dict) and str(details.get('C', '')).startswith('23'):
        return sqlalchemy.exc.IntegrityError(
            context.statement, context.parameters, original,
            connection_invalidated=context.is_disconnect,
        )
    return None


db = flask_sqlalchemy.SQLAlchemy(engine_options={"pool_pre_ping": True})

def _new_dovecot_uid():
    # Keep virtual mailbox IDs away from the low system-account range.
    return 100000 + secrets.randbelow(2_000_000_000 - 100000)


class IdnaDomain(db.TypeDecorator):
    """ Stores a Unicode string in it's IDNA representation (ASCII only)
    """

    impl = db.String(80)
    cache_ok = True
    python_type = str

    def process_bind_param(self, value, dialect):
        """ encode unicode domain name to punycode """
        return idna.encode(value.lower()).decode('ascii')

    def process_result_value(self, value, dialect):
        """ decode punycode domain name to unicode """
        return idna.decode(value)

class IdnaEmail(db.TypeDecorator):
    """ Stores a Unicode string in it's IDNA representation (ASCII only)
    """

    impl = db.String(255)
    cache_ok = True
    python_type = str

    def process_bind_param(self, value, dialect):
        """ encode unicode domain part of email address to punycode """
        if not '@' in value:
            raise ValueError('invalid email address (no "@")')
        localpart, domain_name = value.lower().rsplit('@', 1)
        if '@' in localpart:
            raise ValueError('email local part must not contain "@"')
        return f'{localpart}@{idna.encode(domain_name).decode("ascii")}'

    def process_result_value(self, value, dialect):
        """ decode punycode domain part of email to unicode """
        localpart, domain_name = value.rsplit('@', 1)
        return f'{localpart}@{idna.decode(domain_name)}'

class CommaSeparatedList(db.TypeDecorator):
    """ Stores a list as a comma-separated string, compatible with Postfix.
    """

    impl = db.Text
    cache_ok = True
    python_type = list

    def process_bind_param(self, value, dialect):
        """ join list of items to comma separated string """
        if not isinstance(value, (list, tuple, set)):
            raise TypeError('Must be a list of strings')
        for item in value:
            if ',' in item:
                raise ValueError('list item must not contain ","')
        return ','.join(sorted(set(value)))

    def process_result_value(self, value, dialect):
        """ split comma separated string to list """
        return list(filter(bool, (item.strip() for item in value.split(',')))) if value else []

class JSONEncoded(db.TypeDecorator):
    """ Represents an immutable structure as a json-encoded string.
    """

    impl = db.String(255)
    cache_ok = True
    python_type = str

    def process_bind_param(self, value, dialect):
        """ encode data as json """
        return json.dumps(value) if value else None

    def process_result_value(self, value, dialect):
        """ decode json to data """
        return json.loads(value) if value else None

class JSONEncodedText(JSONEncoded):
    """ A json-encoded value without a length limit.
    """

    impl = db.Text
    cache_ok = True

class Base(db.Model):
    """ Base class for all models
    """

    __abstract__ = True

    metadata = sqlalchemy.schema.MetaData(
        naming_convention={
            'fk': '%(table_name)s_%(column_0_name)s_fkey',
            'pk': '%(table_name)s_pkey'
        }
    )

    created_at = db.Column(db.Date, nullable=False, default=date.today)
    updated_at = db.Column(db.Date, nullable=True, onupdate=date.today)
    comment = db.Column(db.String(255), nullable=True, default='')

    def __str__(self):
        pkey = self.__table__.primary_key.columns.values()[0].name
        if pkey == 'email':
            # ugly hack for email declared attr. _email is not always up2date
            return str(f'{self.localpart}@{self.domain_name}')
        return str(getattr(self, pkey))

    def __repr__(self):
        return f'<{self.__class__.__name__} {str(self)!r}>'

    def __eq__(self, other):
        if isinstance(other, self.__class__):
            pkey = self.__table__.primary_key.columns.values()[0].name
            this = getattr(self, pkey, None)
            other = getattr(other, pkey, None)
            return this is not None and other is not None and str(this) == str(other)
        else:
            return NotImplemented

    # we need hashable instances here for sqlalchemy to update collections
    # in collections.bulk_replace, but auto-incrementing don't always have
    # a valid primary key, in this case we use the object's id
    __hashed = None
    def __hash__(self):
        if self.__hashed is None:
            primary = getattr(self, self.__table__.primary_key.columns.values()[0].name)
            self.__hashed = id(self) if primary is None else hash(primary)
        return self.__hashed

    def dont_change_updated_at(self):
        """ Mark updated_at as modified, but keep the old date when updating the model"""
        flag_modified(self, 'updated_at')


class Config(Base):
    """ In-database configuration values
    """

    name = db.Column(db.String(255), primary_key=True, nullable=False)
    # Some values grow with the number of mailboxes, such as the quarantine
    # summary state, so they must not be limited to 255 characters.
    value = db.Column(JSONEncodedText)


def _get_managers():
    return managers


class Domain(Base):
    """ A DNS domain that has mail addresses associated to it.
    """

    __tablename__ = 'domain'

    name = db.Column(IdnaDomain, primary_key=True, nullable=False)
    managers = db.relationship('User', secondary=_get_managers,
        backref=db.backref('manager_of'), lazy='dynamic')
    max_users = db.Column(db.Integer, nullable=False, default=-1)
    max_aliases = db.Column(db.Integer, nullable=False, default=-1)
    # Maximum quota assigned to each mailbox in the domain (0 = unlimited).
    max_quota_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    # Best-effort aggregate limit across all mailboxes in the domain (0 = unlimited).
    max_domain_quota_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    signup_enabled = db.Column(db.Boolean, nullable=False, default=False)
    # Anonymous Email Service integration: enable domain to accept API-generated aliases
    anonmail_enabled = db.Column(db.Boolean, nullable=False, default=False)

    dkim_keys = db.relationship('DkimKey', back_populates='domain', cascade='all, delete-orphan', order_by='DkimKey.selector')

    # WebAuthn passkey policy
    passkey_require_enrollment = db.Column(db.Boolean, nullable=False, default=False)
    passkey_enforce_aaguid = db.Column(db.Boolean, nullable=False, default=False)
    passkey_aaguid_mode = db.Column(db.String(8), nullable=False, default='allow')
    passkey_aaguids = db.Column(db.Text, nullable=False, default='')
    passkey_require_uv = db.Column(db.Boolean, nullable=False, default=True)
    passkey_backup_eligible_policy = db.Column(db.String(8), nullable=False, default='optional')
    passkey_backup_state_policy = db.Column(db.String(8), nullable=False, default='optional')
    passkey_require_sign_count_increase = db.Column(db.Boolean, nullable=False, default=False)
    passkey_attestation_policy = db.Column(db.String(8), nullable=False, default='optional')
    passkey_device_bound = db.Column(db.Boolean, nullable=False, default=False)
    passkey_resident_key = db.Column(db.String(16), nullable=False, default='preferred')

    def _import_legacy_dkim_key(self):
        """Import the historical filesystem key once, preserving its old selector."""
        path = app.config['DKIM_PATH'].format(domain=self.name, selector=app.config['DKIM_SELECTOR'])
        backup_path = f'{path}.bak'
        if os.path.exists(backup_path):
            return
        try:
            with open(path, 'rb') as key_file:
                key = key_file.read()
        except OSError:
            return

        selector = app.config['DKIM_SELECTOR']
        if not any(existing.selector == selector for existing in self.dkim_keys):
            self.dkim_keys.append(DkimKey(private_key=key, algorithm='rsa', active=not any(k.active for k in self.dkim_keys),
                selector=selector))
        db.session.commit()
        os.replace(path, backup_path)

    @cached_property
    def dns_mx(self):
        """ return MX record for domain """
        hostname = app.config['HOSTNAME']
        return f'{idna.encode(self.name.lower()).decode('ascii')}. 600 IN MX 10 {idna.encode(hostname.lower()).decode('ascii')}.'

    @cached_property
    def dns_spf(self):
        """ return SPF record for domain """
        hostname = app.config['HOSTNAME']
        return f'{idna.encode(self.name.lower()).decode('ascii')}. 600 IN TXT "v=spf1 mx a:{idna.encode(hostname.lower()).decode('ascii')} ~all"'

    @property
    def dns_dkim(self):
        """ return DKIM record for domain """
        if self.dkim_keys:
            return '\n'.join(key.dns_record(self.name) for key in self.dkim_keys)

    @cached_property
    def dns_dmarc(self):
        """ return DMARC record for domain """
        if self.dkim_key:
            domain = app.config['DOMAIN']
            rua = app.config['DMARC_RUA']
            rua = f' rua=mailto:{rua}@{idna.encode(domain.lower()).decode('ascii')};' if rua else ''
            ruf = app.config['DMARC_RUF']
            ruf = f' ruf=mailto:{ruf}@{idna.encode(domain.lower()).decode('ascii')};' if ruf else ''
            return f'_dmarc.{idna.encode(self.name.lower()).decode('ascii')}. 600 IN TXT "v=DMARC1; p=reject;{rua}{ruf} adkim=s; aspf=s"'

    @cached_property
    def dns_dmarc_report_needed(self):
        """ return true if DMARC report record is needed """
        return self.name != app.config['DOMAIN']

    @cached_property
    def dns_dmarc_report(self):
        """ return DMARC report record for mailu server """
        if self.dkim_key:
            domain = app.config['DOMAIN']
            return f'{idna.encode(self.name.lower()).decode('ascii')}._report._dmarc.{idna.encode(domain.lower()).decode('ascii')}. 600 IN TXT "v=DMARC1;"'

    @cached_property
    def dns_autoconfig(self):
        """Return legacy autoconfig aliases and WebDAV discovery records."""
        hostname = app.config['HOSTNAME']
        webdav_records = []
        if app.config['WEBDAV'] == 'radicale':
            if app.config['TLS_FLAVOR'] == 'notls':
                webdav_protocols = (('carddav', 80), ('caldav', 80))
            else:
                webdav_protocols = (('carddavs', 443), ('caldavs', 443))
            ports = {int(port.strip()) for port in app.config['PORTS'].split(',')}
            domain = idna.encode(self.name.lower()).decode("ascii")
            target = idna.encode(hostname.lower()).decode("ascii")
            for proto, port in webdav_protocols:
                srv_target = f'10 1 {port} {target}.' if port in ports else '0 0 0 .'
                webdav_records.append(
                    f'_{proto}._tcp.{domain}. 600 IN SRV {srv_target}'
                )
                webdav_records.append(
                    f'_{proto}._tcp.{domain}. 600 IN TXT "path=/webdav/"'
                )

        return webdav_records + [
            f'autoconfig.{idna.encode(self.name.lower()).decode("ascii")}. 600 IN CNAME {idna.encode(hostname.lower()).decode("ascii")}.',
            f'autodiscover.{idna.encode(self.name.lower()).decode("ascii")}. 600 IN CNAME {idna.encode(hostname.lower()).decode("ascii")}.'
        ]

    @cached_property
    def dns_tlsa(self):
        """ return TLSA record for domain when using letsencrypt """
        hostname = app.config['HOSTNAME']
        if app.config['TLS_FLAVOR'] in ('letsencrypt', 'mail-letsencrypt'):
            return [
                # current ISRG Root X1 (RSA 4096, O = Internet Security Research Group, CN = ISRG Root X1) @20210902
                f'_25._tcp.{idna.encode(hostname.lower()).decode('ascii')}. 86400 IN TLSA 2 1 1 0b9fa5a59eed715c26c1020c711b4f6ec42d58b0015e14337a39dad301c5afc3',
                # current ISRG Root X2 (ECDSA P-384, O = Internet Security Research Group, CN = ISRG Root X2) @20240311
                f'_25._tcp.{idna.encode(hostname.lower()).decode('ascii')}. 86400 IN TLSA 2 1 1 762195c225586ee6c0237456e2107dc54f1efc21f61a792ebd515913cce68332',
                # future ISRG Root YE (ECDSA P-384, O = Internet Security Research Group, CN = ISRG Root YE) @20260925
                f'_25._tcp.{idna.encode(hostname.lower()).decode('ascii')}. 86400 IN TLSA 2 1 1 b0292ae545978e0fbb98abbd94c861605e5b18bb32ed523f50d5b7b5c71d47bc',
                # future ISRG Root YR (RSA 4096, O = Internet Security Research Group, CN = ISRG Root XY) @20260925
                f'_25._tcp.{idna.encode(hostname.lower()).decode('ascii')}. 86400 IN TLSA 2 1 1 7e4e8838a8add6295de7ae3b047d3aba3488ab95db0a0aa56d897a00d8618bcf',
            ]
        return []

    @property
    def dkim_key(self):
        """ return private DKIM key """
        key = next((key for key in self.dkim_keys if key.active), None)
        return key.private_key if key else None

    @dkim_key.setter
    def dkim_key(self, value):
        """ set private DKIM key """
        if value is None:
            return
        key = next((key for key in self.dkim_keys if key.active), None)
        if key:
            key.private_key = value
        else:
            self.dkim_keys.append(DkimKey.create(self, value, 'rsa', active=True))

    @property
    def dkim_publickey(self):
        """ return public part of DKIM key """
        key = next((key for key in self.dkim_keys if key.active), None)
        if key:
            return key.public

    def generate_dkim_key(self, algorithm='rsa', active=True):
        """Generate a DKIM key, optionally leaving it staged for rotation."""
        key = DkimKey.create(self, dkim.gen_ed25519_key() if algorithm == 'ed25519' else dkim.gen_key(), algorithm, active)
        self.dkim_keys.append(key)
        return key

    def has_email(self, localpart, safe=True):
        """Check whether an address is used or reserved in this domain."""
        localpart = localpart.lower()
        for email in chain(self.users, self.aliases):
            if email.localpart.lower() == localpart:
                return True
        if not safe:
            return False

        storage_localpart = snappymail_storage_localpart(localpart)
        if any(
            snappymail_storage_localpart(user.localpart) == storage_localpart
            for user in self.users
        ):
            return True

        delimiters = os.environ.get('RECIPIENT_DELIMITER', '')
        if not delimiters:
            return False

        def base_localpart(value):
            return next(
                (value[:index] for index, char in enumerate(value) if char in delimiters),
                None,
            )

        requested_base = base_localpart(localpart)
        for user in self.users:
            existing = user.localpart.lower()
            existing_base = base_localpart(existing)
            if ((requested_base is not None and requested_base == existing)
                    or existing_base == localpart):
                return True
        return False

    def check_mx(self):
        """ checks if MX record for domain points to mailu host """
        try:
            hostnames = set(app.config['HOSTNAMES'].split(','))
            return any(
                rset.exchange.to_text().rstrip('.') in hostnames
                for rset in dns.resolver.resolve(self.name, 'MX')
            )
        except dns.exception.DNSException:
            return False


class Alternative(Base):
    """ Alternative name for a served domain.
        The name "domain alias" was avoided to prevent some confusion.
    """

    __tablename__ = 'alternative'

    name = db.Column(IdnaDomain, primary_key=True, nullable=False)
    domain_name = db.Column(IdnaDomain, db.ForeignKey(Domain.name))
    domain = db.relationship(Domain,
        backref=db.backref('alternatives', cascade='all, delete-orphan'))

    @property
    def dns_dkim(self):
        """ return DKIM record for domain """
        if self.domain.dkim_keys:
            return '\n'.join(key.dns_record(self.name) for key in self.domain.dkim_keys)

    @cached_property
    def dns_dmarc(self):
        """ return DMARC record for domain """
        if self.domain.dkim_key:
            domain = app.config['DOMAIN']
            rua = app.config['DMARC_RUA']
            rua = f' rua=mailto:{rua}@{idna.encode(domain.lower()).decode('ascii')};' if rua else ''
            ruf = app.config['DMARC_RUF']
            ruf = f' ruf=mailto:{ruf}@{idna.encode(domain.lower()).decode('ascii')};' if ruf else ''
            return f'_dmarc.{idna.encode(self.name.lower()).decode('ascii')}. 600 IN TXT "v=DMARC1; p=reject;{rua}{ruf} adkim=s; aspf=s"'

    @cached_property
    def dns_dmarc_report_needed(self):
        """ return true if DMARC report record is needed """
        return self.name != app.config['DOMAIN']

    @cached_property
    def dns_dmarc_report(self):
        """ return DMARC report record for mailu server """
        if self.domain.dkim_key:
            domain = app.config['DOMAIN']
            return f'{idna.encode(self.name.lower()).decode('ascii')}._report._dmarc.{idna.encode(domain.lower()).decode('ascii')}. 600 IN TXT "v=DMARC1;"'

    @cached_property
    def dns_mx(self):
        """ return MX record for domain """
        hostname = app.config['HOSTNAME']
        return f'{idna.encode(self.name.lower()).decode('ascii')}. 600 IN MX 10 {idna.encode(hostname.lower()).decode('ascii')}.'

    @cached_property
    def dns_spf(self):
        """ return SPF record for domain """
        hostname = app.config['HOSTNAME']
        return f'{idna.encode(self.name.lower()).decode('ascii')}. 600 IN TXT "v=spf1 mx a:{idna.encode(hostname.lower()).decode('ascii')} ~all"'

    def check_mx(self):
        """ checks if MX record for domain points to mailu host """
        try:
            hostnames = set(app.config['HOSTNAMES'].split(','))
            return any(
                rset.exchange.to_text().rstrip('.') in hostnames
                for rset in dns.resolver.resolve(self.name, 'MX')
            )
        except dns.exception.DNSException:
            return False


class DkimKey(Base):
    """A database-backed signing key, retained while staged or retired."""

    __tablename__ = 'dkim_key'

    id = db.Column(db.Integer, primary_key=True)
    domain_name = db.Column(IdnaDomain, db.ForeignKey('domain.name', ondelete='CASCADE'), nullable=False, index=True)
    selector = db.Column(db.String(32), nullable=False)
    algorithm = db.Column(db.String(16), nullable=False, default='rsa')
    private_key = db.Column(db.LargeBinary, nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=False)
    retired = db.Column(db.Boolean, nullable=False, default=False)
    domain = db.relationship('Domain', back_populates='dkim_keys')
    __table_args__ = (db.UniqueConstraint('domain_name', 'selector'),)

    @classmethod
    def create(cls, domain, private_key, algorithm, active=False):
        return cls(domain_name=domain.name, private_key=private_key, algorithm=algorithm,
            active=active, selector=dkim.selector(private_key, algorithm))

    @property
    def public(self):
        return dkim.public_key(self.private_key, self.algorithm)

    def dns_record(self, domain_name):
        name = idna.encode(domain_name.lower()).decode('ascii')
        record = f'{self.selector}._domainkey.{name}. 600 IN TXT'
        txt = f'v=DKIM1; k={self.algorithm}; p={self.public}'
        chunks = [f'"{txt[pos:pos + 250]}"' for pos in range(0, len(txt), 250)]
        return f'{record} {" ".join(chunks)}'


class Relay(Base):
    """ Relayed mail domain.
    The domain is either relayed publicly or through a specified SMTP host.
    """

    __tablename__ = 'relay'

    name = db.Column(IdnaDomain, primary_key=True, nullable=False)
    smtp = db.Column(db.String(80), nullable=True)


class MailAddress(db.Model):
    """ One row per address, so a user and an alias cannot share it. """

    __tablename__ = 'mail_address'

    email = db.Column(IdnaEmail, primary_key=True, nullable=False)
    address_type = db.Column(db.String(5), nullable=False)

    __table_args__ = (
        db.UniqueConstraint('email', 'address_type', name='mail_address_email_type_key'),
        db.CheckConstraint("address_type IN ('user', 'alias')", name='mail_address_type_check'),
    )


class AddressConflict(sqlalchemy.exc.IntegrityError):
    """ Raised when a user and an alias would share one address. """


def _address_columns(address_type):
    """ The column and constraints tying a User or Alias row to MailAddress. """
    column = db.Column(db.String(5), nullable=False, default=address_type, server_default=address_type)
    constraints = (
        db.CheckConstraint(f"address_type = '{address_type}'", name=f'{address_type}_address_type_check'),
        db.ForeignKeyConstraint(
            ['email', 'address_type'],
            ['mail_address.email', 'mail_address.address_type'],
            name=f'{address_type}_mail_address_fkey',
        ),
    )
    return column, constraints


class Email(object):
    """ Abstraction for an email address (localpart and domain).
    """

    localpart = db.Column(db.String(80), nullable=False)

    @declarative.declared_attr
    def domain_name(cls):
        """ the domain part of the email address """
        return db.Column(IdnaDomain, db.ForeignKey(Domain.name),
            nullable=False, default=IdnaDomain)

    # This field is redundant with both localpart and domain name.
    # It is however very useful for quick lookups without joining tables,
    # especially when the mail server is reading the database.
    @declarative.declared_attr
    def _email(cls):
        """ the complete email address (localpart@domain) """

        def updater(ctx):
            key = f'{cls.__tablename__}_email'
            if key in ctx.current_parameters:
                return ctx.current_parameters[key]
            return '{localpart}@{domain_name}'.format_map(ctx.current_parameters)

        return db.Column('email', IdnaEmail, primary_key=True, nullable=False, onupdate=updater)

    # We need to keep email, localpart and domain_name in sync.
    # But IMHO using email as primary key was not a good idea in the first place.
    @hybrid_property
    def email(self):
        """ getter for email - gets _email """
        return self._email

    @email.setter
    def email(self, value):
        """ setter for email - sets _email, localpart and domain_name at once """
        self._email = value.lower()
        self.localpart, self.domain_name = self._email.rsplit('@', 1)

    @staticmethod
    def _update_localpart(target, value, *_):
        # email local parts are case-insensitive: keep them lowercased so the
        # localpart stays in sync with the (lowercased) email primary key (#2695)
        value = value.lower() if value else value
        if not utils.is_valid_localpart(value):
            raise ValueError('invalid email local part')
        if target.domain_name:
            target._email = f'{value}@{target.domain_name}'
        return value

    @staticmethod
    def _update_domain_name(target, value, *_):
        if target.localpart:
            target._email = f'{target.localpart}@{value}'

    @classmethod
    def __declare_last__(cls):
        # gets called after mappings are completed
        sqlalchemy.event.listen(cls.localpart, 'set', cls._update_localpart, propagate=True, retval=True)
        sqlalchemy.event.listen(cls.domain_name, 'set', cls._update_domain_name, propagate=True)

    def sendmail(self, subject, body, *, html_body=None):
        """ send an email to the address """
        try:
            f_addr = f'{app.config["POSTMASTER"]}@{idna.encode(app.config["DOMAIN"]).decode("ascii")}'
            with smtplib.LMTP(host=app.config['FRONT_ADDRESS'], port=2525) as lmtp:
                to_address = f'{self.localpart}@{idna.encode(self.domain_name).decode("ascii")}'
                if html_body is None:
                    msg = text.MIMEText(body, 'plain', 'utf-8')
                else:
                    msg = multipart.MIMEMultipart('alternative')
                    msg.attach(text.MIMEText(body, 'plain', 'utf-8'))
                    msg.attach(text.MIMEText(html_body, 'html', 'utf-8'))
                msg['Subject'] = subject
                msg['From'] = f_addr
                msg['To'] = to_address
                lmtp.sendmail(f_addr, [to_address], msg.as_string())
            return True
        except (smtplib.SMTPException, OSError):
            app.logger.exception("Message delivery failed for %s", self.email)
            return False

    @classmethod
    def resolve_domain(cls, email):
        """ resolves domain alternative to real domain """
        localpart, domain_name = email.rsplit('@', 1) if '@' in email else (None, email)
        if alternative := db.session.get(Alternative, domain_name):
            domain_name = alternative.domain_name
        return (localpart, domain_name)

    @staticmethod
    def _append_detail(address, detail):
        """ insert a recipient-delimiter detail into an address localpart """
        if not detail or '@' not in address:
            return address
        localpart, domain_name = address.rsplit('@', 1)
        return f'{localpart}{detail}@{domain_name}'

    @classmethod
    def resolve_destination(cls, localpart, domain_name, ignore_forward_keep=False,
                            include_forwarding=True):
        """ return destination for email address localpart@domain_name """

        localpart_stripped = None
        stripped_alias = None

        if delims := os.environ.get('RECIPIENT_DELIMITER'):
            try:
                pos = next(i for i, c in enumerate(localpart) if c in delims)
            except StopIteration:
                pass
            else:
                localpart_stripped = localpart[:pos]

        # is localpart@domain_name or localpart_stripped@domain_name an user?
        user = db.session.get(User, f'{localpart}@{domain_name}')
        if not user and localpart_stripped:
            user = db.session.get(User, f'{localpart_stripped}@{domain_name}')

        if user:
            email = f'{localpart}@{domain_name}'

            if not user.forward_enabled or not include_forwarding:
                return [email]

            destination = user.forward_destination
            if user.forward_keep or ignore_forward_keep:
                destination.append(email)
            return destination

        # is localpart, domain_name or localpart_stripped@domain_name an alias?
        if pure_alias := Alias.resolve(localpart, domain_name):
            if not pure_alias.wildcard:
                return pure_alias.destination

        if stripped_alias := Alias.resolve(localpart_stripped, domain_name):
            if stripped_alias.wildcard:
                return stripped_alias.destination
            # Re-attach the recipient delimiter detail (e.g. '+tag') that was
            # stripped for the lookup, so it is not lost for the recipient. This
            # mirrors postfix' propagate_unmatched_extensions for explicit aliases.
            detail = localpart[len(localpart_stripped):]
            return [cls._append_detail(dst, detail) for dst in stripped_alias.destination]

        if pure_alias:
            return pure_alias.destination

        return None

    @classmethod
    def resolve_mailboxes(cls, address, seen=None):
        """Resolve an address through aliases and forwards to local mailboxes."""
        if not isinstance(address, str) or address.count('@') != 1:
            return []
        localpart, domain_name = cls.resolve_domain(address.strip().lower())
        if not localpart or not db.session.get(Domain, domain_name):
            return []

        address = f'{localpart}@{domain_name}'.lower()
        seen = set() if seen is None else seen
        if address in seen:
            return []
        seen.add(address)

        destinations = cls.resolve_destination(localpart, domain_name)
        if destinations is None:
            return []

        mailboxes = {}
        if address in {destination.strip().lower() for destination in destinations
                       if isinstance(destination, str)}:
            mailbox = User.get(address)
            if not mailbox and (delimiters := os.environ.get('RECIPIENT_DELIMITER')):
                stripped = next((index for index, char in enumerate(localpart)
                                 if char in delimiters), None)
                if stripped is not None:
                    mailbox = User.get(f'{localpart[:stripped]}@{domain_name}')
            if mailbox:
                mailboxes[mailbox.email.lower()] = mailbox
        for destination in destinations:
            if not isinstance(destination, str) or destination.count('@') != 1:
                continue
            for resolved in cls.resolve_mailboxes(destination, seen):
                mailboxes[resolved.email.lower()] = resolved
        return list(mailboxes.values())


class User(Base, Email):
    """ A user is an email address that has a password to access a mailbox.
    """

    __tablename__ = 'user'
    ADDRESS_TYPE = 'user'
    address_type, _constraints = _address_columns(ADDRESS_TYPE)
    __table_args__ = (db.Index('ix_user_domain_name', 'domain_name'), *_constraints)
    _ctx = None
    _credential_cache = {}

    domain = db.relationship(Domain,
        backref=db.backref('users', cascade='all, delete-orphan'))
    password = db.Column(db.String(255), nullable=False)
    quota_bytes = db.Column(db.BigInteger, nullable=False, default=10**9)
    quota_bytes_used = db.Column(db.BigInteger, nullable=False, default=0)
    # Stable Unix identity used by Dovecot for per-mailbox filesystem isolation.
    dovecot_uid = db.Column(db.Integer, unique=True, nullable=False, default=_new_dovecot_uid)
    global_admin = db.Column(db.Boolean, nullable=False, default=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True)

    # Features
    enable_imap = db.Column(db.Boolean, nullable=False, default=True)
    enable_pop = db.Column(db.Boolean, nullable=False, default=True)
    allow_spoofing = db.Column(db.Boolean, nullable=False, default=False)

    # Filters
    forward_enabled = db.Column(db.Boolean, nullable=False, default=False)
    forward_destination = db.Column(CommaSeparatedList, nullable=True, default=list)
    forward_keep = db.Column(db.Boolean, nullable=False, default=True)
    reply_enabled = db.Column(db.Boolean, nullable=False, default=False)
    reply_subject = db.Column(db.String(255), nullable=True, default=None)
    reply_body = db.Column(db.Text, nullable=True, default=None)
    reply_body_html = db.Column(db.Text, nullable=True)
    reply_startdate = db.Column(db.Date, nullable=False,
        default=date(1900, 1, 1))
    reply_enddate = db.Column(db.Date, nullable=False,
        default=date(2999, 12, 31))

    # Settings
    webmail_preference = db.Column(db.String(32), nullable=True)
    displayed_name = db.Column(db.String(160), nullable=False, default='')
    spam_enabled = db.Column(db.Boolean, nullable=False, default=True)
    spam_mark_as_read = db.Column(db.Boolean, nullable=False, default=True)
    spam_threshold = db.Column(db.Integer, nullable=False, default=lambda:int(app.config.get("DEFAULT_SPAM_THRESHOLD", 80)))
    change_pw_next_login = db.Column(db.Boolean, nullable=False, default=False)
    passkey_enroll_next_login = db.Column(db.Boolean, nullable=False, default=False)
    gpg_key = db.Column(db.Text, nullable=True)

    passkeys = db.relationship('Passkey', back_populates='user', cascade='all, delete-orphan')

    # Flask-login attributes
    is_authenticated = True
    is_anonymous = False

    @property
    def is_active(self):
        return self.enabled

    def get_id(self):
        """ return users email address """
        return self.email

    @property
    def destination(self):
        """ returns comma separated string of destinations """
        if self.forward_enabled:
            result = list(self.forward_destination)
            if self.forward_keep:
                result.append(self.email)
            return ','.join(result)
        else:
            return self.email

    @validates('reply_body')
    def _plain_reply_changed(self, key, value):
        # Existing API/CLI clients write plain text; discard stale formatting.
        if value != self.reply_body:
            self.reply_body_html = None
        return value

    @validates('reply_body_html')
    def _formatted_reply_changed(self, key, value):
        if not value:
            return None
        from mailu.announcements import sanitize
        html, plain = sanitize(value)
        self.reply_body = plain
        return html

    @property
    def reply_mime(self):
        if not self.reply_body_html:
            return None
        # Stable MIME preserves Sieve vacation duplicate suppression across requests.
        boundary = 'mailu-vacation-' + hashlib.sha256(((self.reply_body or '') + '\0' + self.reply_body_html).encode()).hexdigest()[:32]
        message = multipart.MIMEMultipart('alternative', boundary=boundary)
        message.attach(text.MIMEText(self.reply_body or '', 'plain', 'utf-8'))
        message.attach(text.MIMEText(self.reply_body_html, 'html', 'utf-8'))
        return message.as_string()

    @property
    def reply_active(self):
        """ returns status of autoreply function """
        now = date.today()
        return (
            self.reply_enabled and
            self.reply_startdate <= now and
            self.reply_enddate >= now
        )

    @property
    def sender_limiter(self):
        return utils.limiter.get_limiter(
            app.config["MESSAGE_RATELIMIT"], "sender", self.email
        )

    @classmethod
    def get_password_context(cls):
        """ create password context for hashing and verification
        """
        if cls._ctx:
            return cls._ctx

        # compile schemes
        # - skip scrypt (throws a warning if the native wheels aren't found)
        # - skip plaintext schemes (will be misidentified)
        schemes = [
            scheme for scheme in passlib.registry.list_crypt_handlers()
            if not (scheme == 'scrypt' or scheme.endswith('plaintext'))
        ]
        # Lazy bcrypt initialization can invalidate the first bcrypt_sha256
        # operation on Python 3.14.
        passlib.hash.bcrypt_sha256.get_backend()
        cls._ctx = passlib.context.CryptContext(
            schemes=schemes,
            default='bcrypt_sha256',
            bcrypt_sha256__rounds=app.config['CREDENTIAL_ROUNDS'],
            deprecated='auto'
        )
        return cls._ctx

    def check_password(self, password):
        """ verifies password against stored hash
            and updates hash if outdated
        """
        if password == '':
            return False
        cache_result = self._credential_cache.get(self.get_id())
        current_salt = self.password.split('$')[3] if len(self.password.split('$')) == 5 else None
        if cache_result and current_salt:
            cache_salt, cache_hash = cache_result
            if cache_salt == current_salt:
                return passlib.hash.pbkdf2_sha256.verify(password, cache_hash)
            else:
                # the cache is local per gunicorn; the password has changed
                # so the local cache can be invalidated
                del self._credential_cache[self.get_id()]
        reference = self.password
        # strip {scheme} if that's something mailu has added
        # passlib will identify *crypt based hashes just fine
        # on its own
        if reference.startswith(('{PBKDF2}', '{BLF-CRYPT}', '{SHA512-CRYPT}', '{SHA256-CRYPT}', '{MD5-CRYPT}', '{CRYPT}')):
            reference = reference.split('}', 1)[1]

        result, new_hash = User.get_password_context().verify_and_update(password, reference)
        if new_hash:
            self.password = new_hash
            db.session.add(self)
            db.session.commit()

        if result:
            """The credential cache uses a low number of rounds to be fast.
While it's not meant to be persisted to cold-storage, no additional measures
are taken to ensure it isn't (mlock(), encrypted swap, ...) on the basis that
we have little control over GC and string interning anyways.

 An attacker that can dump the process' memory is likely to find credentials
in clear-text regardless of the presence of the cache.
            """
            self._credential_cache[self.get_id()] = (self.password.split('$')[3], passlib.hash.pbkdf2_sha256.using(rounds=1).hash(password))
        return result

    def set_password(self, password, raw=False, keep_sessions=None):
        """ Set password for user and destroy all web sessions except those in keep_sessions
            @password: plain text password to encrypt (or, if raw is True: the hash itself)
            @keep_sessions: True if all the sessions should be preserved, otherwise a
set() containing the sessions to keep
        """
        self.password = password if raw else User.get_password_context().hash(password)
        if sqlalchemy.inspect(self).persistent:
            from mailu.oauth2 import force_user_reauthentication
            force_user_reauthentication(self, 'password changed')
        if keep_sessions is not True and self.email is not None:
            utils.MailuSessionExtension.prune_sessions(uid=self.email, keep=keep_sessions)

    def get_managed_domains(self):
        """ return list of domains this user can manage """
        if self.global_admin:
            return Domain.query.all()
        else:
            return self.manager_of

    def get_managed_emails(self, include_aliases=True):
        """ returns list of email addresses this user can manage """
        emails = []
        for domain in self.get_managed_domains():
            emails.extend(domain.users)
            if include_aliases:
                emails.extend(domain.aliases)
        return emails

    def send_welcome(self):
        """ send welcome email to user """
        if app.config['WELCOME']:
            self.sendmail(app.config['WELCOME_SUBJECT'], app.config['WELCOME_BODY'])

    @classmethod
    def get(cls, email):
        """ find user object for email address """
        return db.session.get(cls, email)

    @classmethod
    def get_active(cls, email):
        """Load a user only while the account is enabled for web sessions."""
        user = cls.get(email)
        return user if user and user.enabled else None

    @classmethod
    def login(cls, email, password):
        """ login user when enabled and password is valid """
        user = db.session.get(cls, email)
        return user if (
            user and user.enabled
            and not app.config.get('PASSKEY_REQUIRED', False)
            and not user.passkeys
            and user.check_password(password)
        ) else None


@sqlalchemy.event.listens_for(User.enabled, 'set', active_history=True)
def _end_sessions_when_disabled(user, value, oldvalue, _initiator):
    """ Revoke web sessions and OAuth grants so re-enabling does not revive them. """
    if oldvalue is True and value is False and sqlalchemy.inspect(user).persistent:
        from mailu.oauth2 import force_user_reauthentication
        force_user_reauthentication(user, 'account disabled')
        utils.MailuSessionExtension.prune_sessions(uid=user.email)


class WkdKey(Base):
    """Pre-filtered OpenPGP key material published for a WKD hash."""

    __tablename__ = 'wkd_key'
    key_hash = db.Column(db.String(32), primary_key=True, nullable=False)
    domain_name = db.Column(IdnaDomain, primary_key=True, nullable=False)
    user_email = db.Column(IdnaEmail, db.ForeignKey(User.email, ondelete='CASCADE'), primary_key=True, nullable=False)
    fingerprint = db.Column(db.String(64), primary_key=True, nullable=False)
    key_data = db.Column(db.LargeBinary, nullable=False)
    user = db.relationship(User)


def wkd_hash(localpart):
    digest = hashlib.sha1(localpart.lower().encode('utf-8')).digest()
    standard = base64.b32encode(digest).decode('ascii').lower().rstrip('=')
    return standard.translate(str.maketrans(
        'abcdefghijklmnopqrstuvwxyz234567', 'ybndrfg8ejkmcpqxot1uwisza345h769'))


class Passkey(Base):
    __tablename__ = 'passkey'

    credential_id = db.Column(db.LargeBinary(1023).with_variant(sqlalchemy.VARBINARY(1023), 'mysql', 'mariadb'), primary_key=True)
    user_email = db.Column(db.String(255), db.ForeignKey('user.email', ondelete='CASCADE'), nullable=False, index=True)
    public_key = db.Column(db.LargeBinary, nullable=False)
    sign_count = db.Column(db.BigInteger, nullable=False, default=0)
    aaguid = db.Column(db.String(36), nullable=False)
    device_bound = db.Column(db.Boolean, nullable=True, default=None)
    user_verified = db.Column(db.Boolean, nullable=True)
    user_present = db.Column(db.Boolean, nullable=True)
    backup_eligible = db.Column(db.Boolean, nullable=True)
    attestation_format = db.Column(db.String(32), nullable=True)
    credential_device_type = db.Column(db.String(16), nullable=True)
    backed_up = db.Column(db.Boolean, nullable=True)
    last_used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    name = db.Column(db.String(255), nullable=False, default='')
    user = db.relationship('User', back_populates='passkeys')


class AccountSetupToken(Base):
    """A short-lived, single-use grant to set an account password or passkey."""

    __tablename__ = 'passkey_enrollment'

    token_hash = db.Column(db.String(64), primary_key=True)
    user_email = db.Column(db.String(255), db.ForeignKey('user.email', ondelete='CASCADE'), nullable=False, index=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    user = db.relationship('User')


# Keep the old Python name for integrations while the existing database table
# is still named passkey_enrollment.
PasskeyEnrollment = AccountSetupToken


class Alias(Base, Email):
    """ An alias is an email address that redirects to some destination.
    """

    __tablename__ = 'alias'
    ADDRESS_TYPE = 'alias'
    address_type, _constraints = _address_columns(ADDRESS_TYPE)
    __table_args__ = _constraints

    domain = db.relationship(Domain,
        backref=db.backref('aliases', cascade='all, delete-orphan'))
    wildcard = db.Column(db.Boolean, nullable=False, default=False)
    destination = db.Column(CommaSeparatedList, nullable=False, default=list)

    # Anonymous Email Service metadata
    hostname = db.Column(db.String(255), nullable=True)
    owner_email = db.Column(db.String(255), db.ForeignKey('user.email'), nullable=True)
    owner = db.relationship('User', backref=db.backref('owned_aliases', cascade='all, delete-orphan'))
    disabled = db.Column(db.Boolean, nullable=False, default=False)

    @classmethod
    def resolve(cls, localpart, domain_name):
        """ find aliases matching email address localpart@domain_name """

        # An alias is active if it is not explicitly disabled AND its owner
        # (if any) is enabled. These two flags are independent: disabling the
        # owner suspends delivery without touching alias.disabled, so
        # re-enabling the owner restores delivery automatically.
        owner_enabled = sqlalchemy.or_(
            cls.owner_email == None,
            sqlalchemy.exists().where(
                sqlalchemy.and_(
                    User.email == cls.owner_email,
                    User.enabled == True
                )
            )
        )

        alias_preserve_case = cls.query.filter(
                sqlalchemy.and_(cls.domain_name == domain_name, cls.disabled == False, owner_enabled,
                    sqlalchemy.or_(
                        sqlalchemy.and_(
                            cls.wildcard == False,
                            cls.localpart == localpart
                        ), sqlalchemy.and_(
                            cls.wildcard == True,
                            sqlalchemy.bindparam('l', localpart).like(cls.localpart)
                        )
                    )
                )
            ).order_by(cls.wildcard, sqlalchemy.func.char_length(cls.localpart).desc()).first()

        localpart_lower = localpart.lower() if localpart else None
        alias_lower_case = cls.query.filter(
                sqlalchemy.and_(cls.domain_name == domain_name, cls.disabled == False, owner_enabled,
                    sqlalchemy.or_(
                        sqlalchemy.and_(
                            cls.wildcard == False,
                            sqlalchemy.func.lower(cls.localpart) == localpart_lower
                        ), sqlalchemy.and_(
                            cls.wildcard == True,
                            sqlalchemy.bindparam('l', localpart_lower).like(
                                sqlalchemy.func.lower(cls.localpart))
                        )
                    )
                )
            ).order_by(cls.wildcard, sqlalchemy.func.char_length(
                sqlalchemy.func.lower(cls.localpart)).desc()).first()

        if alias_preserve_case and alias_lower_case:
            return alias_lower_case if alias_preserve_case.wildcard else alias_preserve_case

        if alias_preserve_case and not alias_lower_case:
            return alias_preserve_case

        if alias_lower_case and not alias_preserve_case:
            return alias_lower_case

        return None


# end of Alias class helpers


def _claim_mail_address(_mapper, connection, target):
    if not target.email:
        # the domain may only be set through the relationship at this point
        target.email = f'{target.localpart}@{target.domain_name or target.domain.name}'
    target.address_type = target.ADDRESS_TYPE
    try:
        connection.execute(MailAddress.__table__.insert().values(
            email=target.email, address_type=target.ADDRESS_TYPE))
    except sqlalchemy.exc.IntegrityError as exc:
        raise AddressConflict(exc.statement, exc.params, exc.orig) from exc


def _release_mail_address(_mapper, connection, target):
    connection.execute(MailAddress.__table__.delete().where(
        MailAddress.email == target.email,
        MailAddress.address_type == target.ADDRESS_TYPE,
    ))


for _model in (User, Alias):
    sqlalchemy.event.listen(_model, 'before_insert', _claim_mail_address)
    sqlalchemy.event.listen(_model, 'after_delete', _release_mail_address)


def wkd_addresses_for_user(user, uid_emails):
    """Authorize only addresses present in the uploaded key's UIDs."""
    # Load domain alternatives once, including those used by alias destinations.
    alternatives = dict(db.session.query(Alternative.name, Alternative.domain_name).all())

    def canonical(address):
        localpart, domain_name = address.lower().rsplit('@', 1)
        domain_name = idna.decode(idna.encode(domain_name))
        return f'{localpart}@{alternatives.get(domain_name, domain_name)}'

    target = canonical(user.email)
    candidates = {address: canonical(address) for address in uid_emails}
    addresses = {address for address, destination in candidates.items() if destination == target}
    alias_addresses = set(candidates.values()) - {target}
    if not alias_addresses:
        return addresses

    # A mailbox takes precedence over an alias with the same address.
    mailboxes = {email for email, in db.session.query(User._email).filter(
        User._email.in_(alias_addresses)).all()}
    aliases = Alias.query.filter(
        Alias._email.in_(alias_addresses - mailboxes),
        Alias.wildcard.is_(False), Alias.disabled.is_(False),
        sqlalchemy.or_(Alias.owner_email.is_(None), sqlalchemy.exists().where(
            sqlalchemy.and_(User.email == Alias.owner_email, User.enabled.is_(True)))),
    ).all()
    authorized_aliases = {
        canonical(alias.email) for alias in aliases
        if any(canonical(destination) == target for destination in alias.destination)
    }
    addresses.update(address for address, destination in candidates.items()
        if destination in authorized_aliases)
    return addresses


def update_wkd_keys(user, uid_keys):
    """Replace this user's publications with already-authorized binary exports."""
    WkdKey.query.filter_by(user_email=user.email).delete(synchronize_session=False)
    for uid_email, fingerprint, key_data in uid_keys:
        localpart, domain_name = uid_email.rsplit('@', 1)
        db.session.add(WkdKey(
            key_hash=wkd_hash(localpart),
            domain_name=domain_name,
            user_email=user.email,
            fingerprint=fingerprint,
            key_data=key_data,
        ))


class Token(Base):
    """ A token is an application password for a given user.
    """

    __tablename__ = 'token'

    id = db.Column(db.Integer, primary_key=True)
    user_email = db.Column(db.String(255), db.ForeignKey(User.email),
        nullable=False)
    user = db.relationship(User,
        backref=db.backref('tokens', cascade='all, delete-orphan'))
    password = db.Column(db.String(255), nullable=False)
    ip = db.Column(CommaSeparatedList, nullable=True, default=list)

    def check_password(self, password):
        """ verifies password against stored hash
            and updates hash if outdated
        """
        if self.password.startswith("$5$"):
            if passlib.hash.sha256_crypt.verify(password, self.password):
                self.set_password(password)
                db.session.add(self)
                db.session.commit()
                return True
            return False
        return passlib.hash.pbkdf2_sha256.verify(password, self.password)

    def set_password(self, password):
        """ sets password using pbkdf2_sha256 (1 round) """
        # tokens have 128bits of entropy, they are not bruteforceable
        self.password = passlib.hash.pbkdf2_sha256.using(rounds=1).hash(password)

    def __repr__(self):
        return f'<Token #{self.id}: {self.comment or self.ip or self.password}>'


class OAuth2AuthorizationCode(Base):
    """One-time, PKCE-bound authorization code for a native mail client."""

    __tablename__ = 'oauth2_authorization_code'

    code_hash = db.Column(db.String(64), primary_key=True)
    user_email = db.Column(db.String(255), db.ForeignKey(User.email, ondelete='CASCADE'), nullable=False, index=True)
    user = db.relationship(User, backref=db.backref('oauth2_authorization_codes', cascade='all, delete-orphan'))
    client_id = db.Column(db.String(80), nullable=False)
    redirect_uri = db.Column(db.String(2048), nullable=False)
    scope = db.Column(db.String(255), nullable=False)
    code_challenge = db.Column(db.String(128), nullable=False)
    expires_at = db.Column(db.Integer, nullable=False, index=True)


class OAuth2Grant(Base):
    """Revocable OAuth access and refresh tokens for one authorized client."""

    __tablename__ = 'oauth2_grant'

    id = db.Column(db.Integer, primary_key=True)
    user_email = db.Column(db.String(255), db.ForeignKey(User.email, ondelete='CASCADE'), nullable=False, index=True)
    user = db.relationship(User, backref=db.backref('oauth2_grants', cascade='all, delete-orphan'))
    grant_id = db.Column(
        db.String(22), nullable=False, unique=True,
        default=lambda: secrets.token_urlsafe(16),
    )
    client_id = db.Column(db.String(80), nullable=False)
    token_generation = db.Column(db.Integer, nullable=False, default=0)
    scope = db.Column(db.String(255), nullable=False)
    access_expires_at = db.Column(db.Integer, nullable=False, index=True)
    refresh_expires_at = db.Column(db.Integer, nullable=True, index=True)
    client_name = db.Column(db.String(120), nullable=False, default='Mail app')
    last_refresh_at = db.Column(db.Integer, nullable=True)

    @property
    def access_expiration(self):
        return datetime.fromtimestamp(self.access_expires_at, timezone.utc)

    @property
    def last_refresh(self):
        return datetime.fromtimestamp(self.last_refresh_at, timezone.utc) if self.last_refresh_at else None

    @property
    def last_token_rotation(self):
        if self.last_refresh_at:
            return datetime.fromtimestamp(self.last_refresh_at, timezone.utc)
        return self.access_expiration - timedelta(
            seconds=app.config['OAUTH2_ACCESS_TOKEN_TTL'],
        )


class Fetch(Base):
    """ A fetched account is a remote POP/IMAP account fetched into a local
    account.
    """

    __tablename__ = 'fetch'

    id = db.Column(db.Integer, primary_key=True)
    user_email = db.Column(db.String(255), db.ForeignKey(User.email),
        nullable=False)
    user = db.relationship(User,
        backref=db.backref('fetches', cascade='all, delete-orphan'))
    protocol = db.Column(db.Enum('imap', 'pop3', name='enum_protocol'), nullable=False)
    host = db.Column(db.String(255), nullable=False)
    port = db.Column(db.Integer, nullable=False)
    tls = db.Column(db.Boolean, nullable=False, default=False)
    username = db.Column(db.String(255), nullable=False)
    password = db.Column(db.String(255), nullable=False)
    keep = db.Column(db.Boolean, nullable=False, default=False)
    scan = db.Column(db.Boolean, nullable=False, default=False)
    invisible = db.Column(db.Boolean, nullable=False, default=False)
    folders = db.Column(CommaSeparatedList, nullable=True, default=list)
    last_check = db.Column(db.DateTime, nullable=True)
    error = db.Column(db.String(1023), nullable=True)

    def __repr__(self):
        return (
            f'<Fetch #{self.id}: {self.protocol}{"s" if self.tls else ""}:'
            f'//{self.username}@{self.host}:{self.port}>'
        )


# Many-to-many association table for domain managers
managers = db.Table('manager', Base.metadata,
    db.Column('domain_name', IdnaDomain, db.ForeignKey(Domain.name)),
    db.Column('user_email', IdnaEmail, db.ForeignKey(User.email))
)


class DomainAccess(Base):
    """Per-user access grant to use Anonymous Email Service API for a domain"""

    __tablename__ = 'domain_access'
    __table_args__ = (
        db.UniqueConstraint('domain_name', 'user_email', name='uq_domain_access_user'),
    )

    id = db.Column(db.Integer, primary_key=True)
    domain_name = db.Column(IdnaDomain, db.ForeignKey(Domain.name), nullable=False)
    domain = db.relationship(Domain, backref=db.backref('domain_accesses', cascade='all, delete-orphan'))
    user_email = db.Column(IdnaEmail, db.ForeignKey(User.email), nullable=True)
    user = db.relationship(User, backref=db.backref('domain_accesses', cascade='all, delete-orphan'), foreign_keys=[user_email])

    def __repr__(self):
        return f'<DomainAccess {self.domain_name} for {self.user_email}>'


def has_domain_access(domain_name, user=None):
    """Return True if the given user has access to domain_name.
    Administrators implicitly have access to all domains.
    """
    if user is not None and getattr(user, 'global_admin', False):
        return True
    
    if user is not None:
        domain = db.session.get(Domain, domain_name)
        if domain and domain.managers.filter_by(email=user.email).first():
            return True

    if user is None:
        return False

    query = DomainAccess.query.filter(
        DomainAccess.domain_name == domain_name,
        DomainAccess.user_email == user.email
    )
    return db.session.query(query.exists()).scalar()


class MailuConfig:
    """ Class which joins whole Mailu config for dumping
        and loading
    """

    class MailuCollection:
        """ Provides dict- and list-like access to instances
            of a sqlalchemy model
        """

        def __init__(self, model : db.Model):
            self.model = model

        def __repr__(self):
            return f'<{self.model.__name__}-Collection>'

        @cached_property
        def _items(self):
            return {
                inspect(item).identity: item
                for item in self.model.query.all()
            }

        def __len__(self):
            return len(self._items)

        def __iter__(self):
            return iter(self._items.values())

        def __getitem__(self, key):
            return self._items[key]

        def __setitem__(self, key, item):
            if not isinstance(item, self.model):
                raise TypeError(f'expected {self.model.name}')
            if key != inspect(item).identity:
                raise ValueError(f'item identity != key {key!r}')
            self._items[key] = item

        def __delitem__(self, key):
            del self._items[key]

        def append(self, item, update=False):
            """ list-like append """
            if not isinstance(item, self.model):
                raise TypeError(f'expected {self.model.name}')
            key = inspect(item).identity
            if key in self._items:
                if not update:
                    raise ValueError(f'item {key!r} already present in collection')
            self._items[key] = item

        def extend(self, items, update=False):
            """ list-like extend """
            add = {}
            for item in items:
                if not isinstance(item, self.model):
                    raise TypeError(f'expected {self.model.name}')
                key = inspect(item).identity
                if not update and key in self._items:
                    raise ValueError(f'item {key!r} already present in collection')
                add[key] = item
            self._items.update(add)

        def pop(self, *args):
            """ list-like (no args) and dict-like (1 or 2 args) pop """
            if args:
                if len(args) > 2:
                    raise TypeError(f'pop expected at most 2 arguments, got {len(args)}')
                return self._items.pop(*args)
            else:
                return self._items.popitem()[1]

        def popitem(self):
            """ dict-like popitem """
            return self._items.popitem()

        def remove(self, item):
            """ list-like remove """
            if not isinstance(item, self.model):
                raise TypeError(f'expected {self.model.name}')
            key = inspect(item).identity
            if not key in self._items:
                raise ValueError(f'item {key!r} not found in collection')
            del self._items[key]

        def clear(self):
            """ dict-like clear """
            while True:
                try:
                    self.pop()
                except IndexError:
                    break

        def update(self, items):
            """ dict-like update """
            for key, item in items:
                if not isinstance(item, self.model):
                    raise TypeError(f'expected {self.model.name}')
                if key != inspect(item).identity:
                    raise ValueError(f'item identity != key {key!r}')
            self._items.update(items)

        def setdefault(self, key, item=None):
            """ dict-like setdefault """
            if key in self._items:
                return self._items[key]
            if item is None:
                return None
            if not isinstance(item, self.model):
                raise TypeError(f'expected {self.model.name}')
            if key != inspect(item).identity:
                raise ValueError(f'item identity != key {key!r}')
            self._items[key] = item
            return item

    def __init__(self):

        # section-name -> attr
        self._sections = {}
        for name, collection in vars(type(self)).items():
            if isinstance(collection, self.MailuCollection):
                # Keep cached database rows local to this config export/import.
                # Sharing these class-level collections leaks one app context's
                # rows into later config operations.
                section = self.MailuCollection(collection.model)
                setattr(self, name, section)
                self._sections[name] = section

        # known models
        self._models = tuple(section.model for section in self._sections.values())

        # model -> attr
        self._sections.update({
            section.model: section for section in self._sections.values()
        })

    def _get_model(self, section):
        if section is None:
            return None
        model = self._sections.get(section)
        if model is None:
            raise ValueError(f'Invalid section: {section!r}')
        if isinstance(model, self.MailuCollection):
            return model.model
        return model

    def _add(self, items, section, update):

        model = self._get_model(section)
        if isinstance(items, self._models):
            items = [items]
        elif not hasattr(items, '__iter__'):
            raise ValueError(f'{items!r} is not iterable')

        for item in items:
            if model is not None and not isinstance(item, model):
                what = item.__class__.__name__.capitalize()
                raise ValueError(f'{what} can not be added to section {section!r}')
            self._sections[type(item)].append(item, update=update)

    def add(self, items, section=None):
        """ add item to config """
        self._add(items, section, update=False)

    def update(self, items, section=None):
        """ add or replace item in config """
        self._add(items, section, update=True)

    def remove(self, items, section=None):
        """ remove item from config """
        model = self._get_model(section)
        if isinstance(items, self._models):
            items = [items]
        elif not hasattr(items, '__iter__'):
            raise ValueError(f'{items!r} is not iterable')

        for item in items:
            if isinstance(item, str):
                if section is None:
                    raise ValueError(f'Cannot remove key {item!r} without section')
                del self._sections[model][item]
            elif model is not None and not isinstance(item, model):
                what = item.__class__.__name__.capitalize()
                raise ValueError(f'{what} can not be removed from section {section!r}')
            self._sections[type(item)].remove(item,)

    def clear(self, models=None):
        """ remove complete configuration """
        # Delete via the ORM (load + session.delete) instead of a bulk
        # query(model).delete(). Bulk deletes neither honour FK ordering nor
        # trigger ORM cascades / many-to-many (manager) secondary cleanup, so on
        # a FK-enforcing backend (e.g. PostgreSQL) "DELETE FROM domain" fails
        # while users/aliases/managers still reference it (#2715). Loading the
        # rows lets the unit-of-work emit deletes in dependency order and
        # cascade to dependent rows. The explicit flush keeps the tables
        # physically empty before the new configuration is loaded.
        for model in self._models:
            if models is None or model in models:
                for item in model.query.all():
                    db.session.delete(item)
        db.session.flush()

    def check(self):
        """Check the imported configuration for invalid domain references."""
        with db.session.no_autoflush:
            domain_names = {domain.name for domain in self.domain}
            for collection in (self.user, self.alias):
                for item in collection:
                    if item.domain_name not in domain_names:
                        raise ValueError(
                            f'{item.__class__.__name__} {item.email!r} refers to '
                            f'missing domain {item.domain_name!r}'
                        )

        dup = set()
        for fqdn in chain(
            db.session.query(Domain.name),
            db.session.query(Alternative.name),
            db.session.query(Relay.name)
        ):
            if fqdn in dup:
                raise ValueError(f'Duplicate domain name: {fqdn}')
            dup.add(fqdn)

    domain = MailuCollection(Domain)
    user = MailuCollection(User)
    alias = MailuCollection(Alias)
    relay = MailuCollection(Relay)
    config = MailuCollection(Config)
