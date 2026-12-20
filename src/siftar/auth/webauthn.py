"""Passkeys (WebAuthn), the small part Siftar needs.

Registration asks for no attestation ("none"), so the browser hands over the
new credential's public key directly (``getPublicKey()``, as DER
SubjectPublicKeyInfo). Every check that matters is done here: the challenge
we issued, the page's origin, the relying-party id hash, user presence and
user verification (the passkey's own PIN, fingerprint or face check), and on
sign-in the signature and the signature counter.

Signatures are checked with the ``cryptography`` package. Supported keys:
ES256 (-7), EdDSA (-8) and RS256 (-257), which covers the passkeys made by
current phones, computers and security keys.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import struct
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

ES256, EDDSA, RS256 = -7, -8, -257
ALGORITHMS = (ES256, EDDSA, RS256)

FLAG_UP = 0x01  # user present
FLAG_UV = 0x04  # user verified
FLAG_AT = 0x40  # attested credential data follows


class PasskeyRefused(ValueError):
    """A passkey response failed a check. ``code`` says which, for the page."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def b64url_decode(value: object) -> bytes:
    if not isinstance(value, str) or len(value) > 16384:
        raise PasskeyRefused("bad_encoding")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError):
        raise PasskeyRefused("bad_encoding") from None


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def rp_id_for(origin: str) -> str:
    """The relying-party id for a page address: its host name."""
    host = urlsplit(origin).hostname
    if not host:
        raise PasskeyRefused("bad_origin")
    return host


def passkeys_possible(origin: str) -> bool:
    """Browsers allow passkeys only on https, or on http://localhost, and never
    for a bare IP address."""
    parts = urlsplit(origin)
    host = parts.hostname or ""
    if not host or host.replace(".", "").isdigit() or ":" in host:
        return False
    return parts.scheme == "https" or host == "localhost" or host.endswith(".localhost")


@dataclass(frozen=True)
class AuthData:
    rp_id_hash: bytes
    flags: int
    sign_count: int
    credential_id: bytes | None


def parse_auth_data(data: bytes) -> AuthData:
    if len(data) < 37:
        raise PasskeyRefused("bad_authenticator_data")
    rp_hash, flags, count = data[:32], data[32], struct.unpack(">I", data[33:37])[0]
    cred_id = None
    if flags & FLAG_AT:
        if len(data) < 55:
            raise PasskeyRefused("bad_authenticator_data")
        (n,) = struct.unpack(">H", data[53:55])
        cred_id = data[55 : 55 + n]
        if len(cred_id) != n:
            raise PasskeyRefused("bad_authenticator_data")
    return AuthData(rp_hash, flags, count, cred_id)


def _check_client_data(raw: bytes, kind: str, challenge: bytes, origin: str) -> None:
    try:
        cd = json.loads(raw)
    except ValueError:
        raise PasskeyRefused("bad_client_data") from None
    if not isinstance(cd, dict) or cd.get("type") != kind:
        raise PasskeyRefused("bad_client_data")
    got = cd.get("challenge")
    if not isinstance(got, str) or not hmac.compare_digest(b64url_decode(got), challenge):
        raise PasskeyRefused("wrong_challenge")
    if cd.get("origin") != origin:
        raise PasskeyRefused("wrong_origin")
    if cd.get("crossOrigin") is True:
        raise PasskeyRefused("wrong_origin")


def _check_auth_data(ad: AuthData, origin: str) -> None:
    want = hashlib.sha256(rp_id_for(origin).encode()).digest()
    if not hmac.compare_digest(ad.rp_id_hash, want):
        raise PasskeyRefused("wrong_site")
    if not ad.flags & FLAG_UP:
        raise PasskeyRefused("not_present")
    if not ad.flags & FLAG_UV:
        raise PasskeyRefused("not_verified")


def _load_key(spki: bytes, alg: int) -> object:
    try:
        key = serialization.load_der_public_key(spki)
    except ValueError:
        raise PasskeyRefused("bad_key") from None
    if alg == ES256 and isinstance(key, ec.EllipticCurvePublicKey):
        if isinstance(key.curve, ec.SECP256R1):
            return key
    elif alg == EDDSA and isinstance(key, ed25519.Ed25519PublicKey):
        return key
    elif alg == RS256 and isinstance(key, rsa.RSAPublicKey):
        if key.key_size >= 2048:
            return key
    raise PasskeyRefused("unsupported_key")


@dataclass(frozen=True)
class NewPasskey:
    credential_id: bytes
    public_key: bytes  # DER SubjectPublicKeyInfo
    alg: int
    sign_count: int


def verify_registration(
    *,
    challenge: bytes,
    origin: str,
    credential_id: bytes,
    client_data: bytes,
    authenticator_data: bytes,
    public_key: bytes,
    alg: int,
) -> NewPasskey:
    _check_client_data(client_data, "webauthn.create", challenge, origin)
    ad = parse_auth_data(authenticator_data)
    _check_auth_data(ad, origin)
    if ad.credential_id is None or not hmac.compare_digest(ad.credential_id, credential_id):
        raise PasskeyRefused("bad_authenticator_data")
    if not 16 <= len(credential_id) <= 1023:
        raise PasskeyRefused("bad_authenticator_data")
    if alg not in ALGORITHMS:
        raise PasskeyRefused("unsupported_key")
    # Known limit: the key is the browser's getPublicKey() answer, not decoded
    # from the COSE key in the authenticator data. With attestation "none"
    # nothing vouches for either, and only the signed-in owner, after typing
    # the password again, can reach this.
    _load_key(public_key, alg)
    return NewPasskey(credential_id, public_key, alg, ad.sign_count)


def verify_assertion(
    *,
    challenge: bytes,
    origin: str,
    client_data: bytes,
    authenticator_data: bytes,
    signature: bytes,
    public_key: bytes,
    alg: int,
    stored_count: int,
) -> int:
    """Check a sign-in with a passkey. Returns the new signature counter."""
    _check_client_data(client_data, "webauthn.get", challenge, origin)
    ad = parse_auth_data(authenticator_data)
    _check_auth_data(ad, origin)
    signed = authenticator_data + hashlib.sha256(client_data).digest()
    key = _load_key(public_key, alg)
    try:
        if alg == ES256:
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))  # type: ignore[union-attr]
        elif alg == EDDSA:
            key.verify(signature, signed)  # type: ignore[union-attr]
        else:
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr]
    except InvalidSignature:
        raise PasskeyRefused("bad_signature") from None
    # A counter that goes backwards means the passkey may have been copied.
    # Passkeys that don't count report 0 every time, which is fine.
    if (ad.sign_count or stored_count) and ad.sign_count <= stored_count:
        raise PasskeyRefused("counter_went_back")
    return ad.sign_count
