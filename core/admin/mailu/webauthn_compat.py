"""Compatibility support for COSE algorithms missing from py_webauthn."""

from importlib import import_module

from cryptography.hazmat.primitives.asymmetric.ec import ECDSA
from cryptography.hazmat.primitives.hashes import SHA384


ES384_COSE_ALGORITHM = -35


def enable_es384_support():
    """Teach py_webauthn's signature helper to verify ES384 credentials."""
    verifier = import_module('webauthn.helpers.verify_signature')
    original_get_ec2_sig_alg = verifier.get_ec2_sig_alg
    if getattr(original_get_ec2_sig_alg, '_mailu_es384', False):
        return

    def get_ec2_sig_alg(algorithm):
        if algorithm == ES384_COSE_ALGORITHM:
            return ECDSA(SHA384())
        return original_get_ec2_sig_alg(algorithm)

    get_ec2_sig_alg._mailu_es384 = True
    verifier.get_ec2_sig_alg = get_ec2_sig_alg
