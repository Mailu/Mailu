Passkey management now shows each credential's public key algorithm. The
``PQC_SAFE`` setting offers all supported ML-DSA algorithms, P-521, P-384, and
RSA keys of at least 3072 bits for passkey registration. It uses HMAC-SHA-512
tokens derived from the existing OAuth signing key and permits TLS 1.3 with
hybrid ML-KEM key exchange. Disabling it adds classical passkey and TLS
fallbacks for compatibility.
