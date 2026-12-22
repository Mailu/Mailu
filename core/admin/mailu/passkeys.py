"""WebAuthn configuration and registration helpers."""

from dataclasses import dataclass
import hashlib
import re
import uuid

import cbor2
from flask import current_app, request
from flask_babel import lazy_gettext as _
from webauthn import generate_registration_options, verify_registration_response
from webauthn.helpers import (
    base64url_to_bytes, parse_authentication_credential_json,
    parse_registration_credential_json, parse_authenticator_data,
    parse_attestation_object,
)
from webauthn.helpers.cose import COSEAlgorithmIdentifier, COSEKey, COSEKTY
from webauthn.helpers.structs import (
    AttestationConveyancePreference, AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor, ResidentKeyRequirement, UserVerificationRequirement,
)
PASSWORD_NUDGE_MARKER = 'data-flash-id="password-passkey-nudge"'


@dataclass
class PasskeyRegistration:
    credential: object
    verification: object
    flags: object
    attestation_format: str


class PasskeyRegistrationError(Exception):
    def __init__(self, message, status=400, reason='verification_failed'):
        super().__init__(message)
        self.status = status
        self.reason = reason


def registration_options(user):
    """Build registration options from the user's domain policy."""
    domain = user.domain
    return generate_registration_options(
        rp_id=rp_id(),
        rp_name=current_app.config['SITENAME'],
        user_id=hashlib.sha256(user.email.encode()).digest(),
        user_name=user.email,
        user_display_name=user.displayed_name or user.email,
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=key.credential_id) for key in user.passkeys
        ],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement(domain.passkey_resident_key),
            user_verification=(
                UserVerificationRequirement.REQUIRED if domain.passkey_require_uv
                else UserVerificationRequirement.PREFERRED
            ),
        ),
        attestation=(
            AttestationConveyancePreference.DIRECT
            if domain.passkey_attestation_policy == 'require'
            else AttestationConveyancePreference.NONE
        ),
        **registration_algorithm_options(),
    )


def registration_algorithm_options():
    """Use py_webauthn defaults unless PQC_SAFE restricts passkey algorithms."""
    if not current_app.config.get('PQC_SAFE', False):
        return {}
    return {'supported_pub_key_algs': [
        COSEAlgorithmIdentifier.ECDSA_SHA_384,
        COSEAlgorithmIdentifier.ML_DSA_87,
        COSEAlgorithmIdentifier.ML_DSA_65,
        COSEAlgorithmIdentifier.ML_DSA_44,
        COSEAlgorithmIdentifier.ECDSA_SHA_512,
        COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256,
    ]}


def rsa_key_size(public_key):
    """Return the modulus size in bits for an RSA COSE public key."""
    try:
        cose_key = cbor2.loads(public_key)
        if (not isinstance(cose_key, dict)
                or cose_key.get(COSEKey.KTY) != COSEKTY.RSA
                or cose_key.get(COSEKey.ALG) != COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256):
            return None
        modulus = cose_key.get(COSEKey.N)
        return int.from_bytes(modulus, 'big').bit_length() if isinstance(modulus, bytes) else 0
    except (cbor2.CBORDecodeError, TypeError, ValueError):
        return 0


def credential_algorithm(public_key):
    """Return a readable algorithm name for an encoded COSE credential key."""
    try:
        cose_key = cbor2.loads(public_key)
        if not isinstance(cose_key, dict):
            return 'Unknown'
        algorithm = cose_key[3]
    except (cbor2.CBORDecodeError, KeyError, TypeError, ValueError):
        return 'Unknown'

    names = {
        -7: 'ECDSA P-256 (ES256)',
        -35: 'ECDSA P-384 (ES384)',
        -36: 'ECDSA P-521 (ES512)',
        -257: 'RSA (RS256)',
        -48: 'ML-DSA-44',
        -49: 'ML-DSA-65',
        -50: 'ML-DSA-87',
    }
    if algorithm == -8:
        return {6: 'EdDSA (Ed25519)', 7: 'EdDSA (Ed448)'}.get(
            cose_key.get(-1), 'EdDSA',
        )
    return names.get(algorithm, f'Unknown ({algorithm})')


def pqc_safe_credential_allowed(public_key):
    """Check whether an encoded COSE key meets the PQC_SAFE algorithm policy."""
    algorithm = credential_algorithm(public_key)
    return algorithm in {
        'ECDSA P-384 (ES384)', 'ECDSA P-521 (ES512)',
        'ML-DSA-44', 'ML-DSA-65', 'ML-DSA-87',
    } or (algorithm == 'RSA (RS256)' and (rsa_key_size(public_key) or 0) >= 3072)


def register_credential(user, payload, challenge):
    """Verify and stage a credential using the domain's passkey policy.

    Callers control the authorization for the user and commit the database
    transaction after applying any flow-specific account changes.
    """
    domain = user.domain
    try:
        verification = verify_registration_response(
            credential=payload,
            expected_challenge=base64url_to_bytes(challenge),
            expected_rp_id=rp_id(),
            expected_origin=origin(),
            require_user_verification=domain.passkey_require_uv,
            **registration_algorithm_options(),
        )
    except Exception as exc:
        raise PasskeyRegistrationError('Passkey registration could not be verified.') from exc

    if (current_app.config.get('PQC_SAFE', False)
            and not pqc_safe_credential_allowed(verification.credential_public_key)):
        raise PasskeyRegistrationError(
            str(_('The passkey algorithm is not allowed by the PQC_SAFE policy.')),
            reason='algorithm_policy',
        )

    attestation_format = enum_value(verification.fmt)
    flags = authenticator_flags(payload, registration=True)
    if not aaguid_allowed(domain, verification.aaguid):
        raise PasskeyRegistrationError(
            str(_('This authenticator is blocked by the domain AAGUID policy. Ask the domain '
                 'administrator to allow its AAGUID.')), reason='aaguid_policy',
        )
    if domain.passkey_device_bound and (
        enum_value(verification.credential_device_type) != 'single_device'
        or verification.credential_backed_up
    ):
        raise PasskeyRegistrationError(
            str(_('This domain only allows device-bound passkeys, but this authenticator is synced, '
                 'backed up, or reports a multi-device credential.')), reason='device_bound_policy',
        )
    backup_errors = authenticator_flag_policy_errors(domain, flags)
    if backup_errors:
        raise PasskeyRegistrationError(
            str(_('This passkey does not meet the domain backup policy: %(reasons)s.') % {
                'reasons': '; '.join(backup_errors),
            }), reason='backup_policy',
        )
    if not attestation_allowed(domain, attestation_format):
        if domain.passkey_attestation_policy == 'require':
            detail = _('the domain requires an attestation statement, but this authenticator provided none')
        else:
            detail = _('the domain denies attestation statements, but this authenticator provided one')
        raise PasskeyRegistrationError(
            str(_('Attestation policy rejected this passkey: %(detail)s.') % {'detail': detail}),
            reason='attestation_policy',
        )

    from . import models
    credential_id = verification.credential_id
    if models.db.session.get(models.Passkey, credential_id):
        raise PasskeyRegistrationError(
            'This passkey is already registered.', status=409, reason='duplicate_credential',
        )

    credential = models.Passkey(
        user=user,
        credential_id=credential_id,
        public_key=verification.credential_public_key,
        sign_count=verification.sign_count,
        aaguid=verification.aaguid,
        device_bound=(
            enum_value(verification.credential_device_type) == 'single_device'
            and not verification.credential_backed_up
        ),
        user_verified=verification.user_verified,
        user_present=flags.up,
        credential_device_type=enum_value(verification.credential_device_type),
        backup_eligible=flags.be,
        backed_up=verification.credential_backed_up,
        attestation_format=attestation_format,
        name=str(payload.get('name') or 'Passkey')[:255],
    )
    models.db.session.add(credential)
    user.passkey_enroll_next_login = False
    return PasskeyRegistration(credential, verification, flags, attestation_format)


def rp_id():
    return current_app.config.get('PASSKEY_RP_ID') or current_app.config['HOSTNAME']


def origin():
    return request.url_root.rstrip('/')


def aaguids(value):
    values = set()
    for item in re.split(r'[\r\n,]+', value or ''):
        item = item.strip()
        if item:
            try:
                values.add(str(uuid.UUID(item)))
            except ValueError:
                values.add('invalid:' + item.lower())
    return values


def normalize_aaguids(value):
    """Validate and normalize a comma or newline separated AAGUID list."""
    if value is not None and not isinstance(value, str):
        raise ValueError('AAGUID list must be text')
    normalized = []
    for item in re.split(r'[\r\n,]+', value or ''):
        item = item.strip()
        if item:
            normalized.append(str(uuid.UUID(item)))
    return '\n'.join(dict.fromkeys(normalized))


def aaguid_allowed(domain, aaguid):
    if not domain.passkey_enforce_aaguid:
        return True
    try:
        aaguid = str(uuid.UUID(aaguid or ''))
    except ValueError:
        return False
    listed = aaguids(domain.passkey_aaguids)
    if domain.passkey_aaguid_mode == 'block':
        return aaguid not in listed
    return not listed or aaguid in listed


def enum_value(value):
    """Accept both enum instances and the string values emitted by webauthn."""
    return getattr(value, 'value', value)


def authenticator_flags(credential, registration=False):
    """Return verified authenticator flags from a browser credential payload."""
    if registration:
        parsed = parse_registration_credential_json(credential)
        auth_data = parse_attestation_object(parsed.response.attestation_object).auth_data
    else:
        parsed = parse_authentication_credential_json(credential)
        auth_data = parse_authenticator_data(parsed.response.authenticator_data)
    return auth_data.flags


def authenticator_flags_allowed(domain, flags):
    return not authenticator_flag_policy_errors(domain, flags)


def authenticator_flag_policy_errors(domain, flags):
    """Describe backup flag policy failures for a verified authenticator."""
    errors = []
    eligibility = domain.passkey_backup_eligible_policy
    backup_state = domain.passkey_backup_state_policy
    if eligibility == 'require' and not flags.be:
        errors.append(str(_('the domain requires a backup-eligible passkey, but this passkey is not backup-eligible')))
    elif eligibility == 'deny' and flags.be:
        errors.append(str(_('the domain denies backup-eligible passkeys, but this passkey is backup-eligible')))
    if backup_state == 'require' and not flags.bs:
        errors.append(str(_('the domain requires a currently backed-up passkey, but this passkey is not backed up')))
    elif backup_state == 'deny' and flags.bs:
        errors.append(str(_('the domain denies currently backed-up passkeys, but this passkey is backed up')))
    return errors


def attestation_allowed(domain, attestation_format):
    policy = domain.passkey_attestation_policy
    has_statement = attestation_format != 'none'
    return not (policy == 'require' and not has_statement or policy == 'deny' and has_statement)


def sign_count_allowed(domain, current_count, new_count):
    return not domain.passkey_require_sign_count_increase or new_count > current_count


def clear_password_passkey_nudge(session):
    """Discard a password-authentication nudge before completing passkey auth."""
    flashes = session.get('_flashes', [])
    remaining = [
        (category, message)
        for category, message in flashes
        if PASSWORD_NUDGE_MARKER not in str(message)
    ]
    if len(remaining) != len(flashes):
        if remaining:
            session['_flashes'] = remaining
        else:
            session.pop('_flashes', None)
