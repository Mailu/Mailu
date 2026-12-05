OAuth access and refresh tokens now use HMAC-SHA-512 with the existing signing key and v1 token prefix. Existing tokens are invalidated and clients must authorize again; no additional signing key is stored.

When ``PQC_SAFE`` is disabled, passkey registration accepts EdDSA keys including
Ed25519 and Ed448.
