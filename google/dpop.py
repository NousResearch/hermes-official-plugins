"""RFC 9449 ES256 DPoP proof generation, verification, clock-skew parsing, and Google OIDC checks.

Pure helper module with zero private Hermes core imports and lazy ``cryptography`` imports so
provider discovery stays fast and works in minimal environments.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from email.utils import parsedate_to_datetime
from typing import Any, Mapping
from urllib.parse import urlsplit

from hermes_cli.auth_constants import AuthError

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_ID_TOKEN_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})
PER_USER_QUOTA_SCOPE = "https://www.googleapis.com/auth/generative-language.peruserquota"
_P256_COORD_BYTES = 32
_ID_TOKEN_CLOCK_SKEW_SECONDS = 60


def _google_err(message: str, code: str, *, relogin: bool = False) -> AuthError:
    return AuthError(f"google: {message}", provider="google", code=code, relogin_required=relogin)


def b64url_encode(data: bytes) -> str:
    """Base64url-encode *data* without trailing ``=`` padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """Decode unpadded base64url *text*."""
    raw = str(text or "").strip()
    pad = "=" * ((4 - len(raw) % 4) % 4)
    return base64.urlsafe_b64decode((raw + pad).encode("ascii"))


def _b64url_json(obj: Mapping[str, Any]) -> str:
    return b64url_encode(json.dumps(obj, separators=(",", ":"), sort_keys=False).encode("utf-8"))


def canonical_htu(url: str) -> str:
    """Return *url* stripped of any query string and fragment per RFC 9449 §4.2."""
    parts = urlsplit(str(url or "").strip())
    if not parts.scheme or not parts.netloc:
        raise ValueError(f"Invalid htu URL: {url!r}")
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def generate_dpop_keypair() -> dict[str, str]:
    """Generate a fresh P-256 EC keypair and return its private JWK dict."""
    from cryptography.hazmat.primitives.asymmetric import ec

    private_key = ec.generate_private_key(ec.SECP256R1())
    priv_nums = private_key.private_numbers()
    pub_nums = priv_nums.public_numbers
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": b64url_encode(pub_nums.x.to_bytes(_P256_COORD_BYTES, "big")),
        "y": b64url_encode(pub_nums.y.to_bytes(_P256_COORD_BYTES, "big")),
        "d": b64url_encode(priv_nums.private_value.to_bytes(_P256_COORD_BYTES, "big")),
    }


def public_jwk(jwk_dict: Mapping[str, Any]) -> dict[str, str]:
    """Extract strictly the public EC JWK fields (``kty``, ``crv``, ``x``, ``y`` — never ``d``)."""
    kty = str(jwk_dict.get("kty") or "")
    crv = str(jwk_dict.get("crv") or "")
    x = str(jwk_dict.get("x") or "")
    y = str(jwk_dict.get("y") or "")
    if kty != "EC" or crv != "P-256" or not x or not y:
        raise ValueError("DPoP JWK must be an EC P-256 key with kty, crv, x, and y.")
    return {"kty": "EC", "crv": "P-256", "x": x, "y": y}


def jwk_thumbprint(jwk_dict: Mapping[str, Any]) -> str:
    """Compute RFC 7638 SHA-256 JWK thumbprint over the canonical public EC members."""
    pub = public_jwk(jwk_dict)
    canonical = json.dumps(
        {"crv": pub["crv"], "kty": pub["kty"], "x": pub["x"], "y": pub["y"]},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return b64url_encode(hashlib.sha256(canonical).digest())


def load_private_key(private_jwk: Mapping[str, Any]) -> Any:
    """Reconstruct a ``cryptography`` P-256 private key from a private JWK dict."""
    from cryptography.hazmat.primitives.asymmetric import ec

    pub = public_jwk(private_jwk)
    d_raw = str(private_jwk.get("d") or "")
    if not d_raw:
        raise ValueError("DPoP private JWK is missing private scalar 'd'.")
    x_int = int.from_bytes(b64url_decode(pub["x"]), "big")
    y_int = int.from_bytes(b64url_decode(pub["y"]), "big")
    d_int = int.from_bytes(b64url_decode(d_raw), "big")
    pub_numbers = ec.EllipticCurvePublicNumbers(x_int, y_int, ec.SECP256R1())
    return ec.EllipticCurvePrivateNumbers(d_int, pub_numbers).private_key()


def load_public_key(jwk_dict: Mapping[str, Any]) -> Any:
    """Reconstruct a ``cryptography`` P-256 public key from a JWK dict."""
    from cryptography.hazmat.primitives.asymmetric import ec

    pub = public_jwk(jwk_dict)
    x_int = int.from_bytes(b64url_decode(pub["x"]), "big")
    y_int = int.from_bytes(b64url_decode(pub["y"]), "big")
    return ec.EllipticCurvePublicNumbers(x_int, y_int, ec.SECP256R1()).public_key()


def der_to_p1363(der_signature: bytes, *, coord_bytes: int = _P256_COORD_BYTES) -> bytes:
    """Convert an ASN.1 DER ECDSA signature to fixed-width IEEE P1363 ``R || S`` bytes."""
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    r, s = decode_dss_signature(der_signature)
    return r.to_bytes(coord_bytes, "big") + s.to_bytes(coord_bytes, "big")


def p1363_to_der(raw_signature: bytes, *, coord_bytes: int = _P256_COORD_BYTES) -> bytes:
    """Convert a fixed-width IEEE P1363 ``R || S`` ECDSA signature back to ASN.1 DER."""
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    expected_len = coord_bytes * 2
    if len(raw_signature) != expected_len:
        raise ValueError(f"Expected {expected_len}-byte IEEE P1363 signature, got {len(raw_signature)} bytes.")
    r = int.from_bytes(raw_signature[:coord_bytes], "big")
    s = int.from_bytes(raw_signature[coord_bytes:], "big")
    return encode_dss_signature(r, s)


def code_exchange_jti(authorization_code: str) -> str:
    """Google DPoP code-exchange ``jti``: ``base64url(SHA256(authorization_code))``."""
    if not authorization_code:
        raise ValueError("Authorization code must be non-empty.")
    return b64url_encode(hashlib.sha256(authorization_code.encode("utf-8")).digest())


def _sign_dpop_jwt(private_jwk: Mapping[str, Any], claims: Mapping[str, Any]) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    header = {
        "typ": "dpop+jwt",
        "alg": "ES256",
        "jwk": public_jwk(private_jwk),
    }
    signing_input = f"{_b64url_json(header)}.{_b64url_json(claims)}".encode("ascii")
    private_key = load_private_key(private_jwk)
    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    raw_sig = der_to_p1363(der_sig)
    return f"{signing_input.decode('ascii')}.{b64url_encode(raw_sig)}"


def build_code_exchange_proof(
    private_jwk: Mapping[str, Any],
    *,
    code: str,
    token_url: str = GOOGLE_TOKEN_URL,
    iat: int | None = None,
    nonce: str | None = None,
) -> str:
    """Build an ES256 DPoP JWT proof for Google ``authorization_code`` exchange."""
    claims: dict[str, Any] = {
        "jti": code_exchange_jti(code),
        "htm": "POST",
        "htu": canonical_htu(token_url),
        "iat": int(time.time()) if iat is None else int(iat),
    }
    if nonce:
        claims["nonce"] = str(nonce)
    return _sign_dpop_jwt(private_jwk, claims)


def build_refresh_proof(
    private_jwk: Mapping[str, Any],
    *,
    token_url: str = GOOGLE_TOKEN_URL,
    nonce: str | None = None,
    iat: int | None = None,
    jti: str | None = None,
) -> str:
    """Build an ES256 DPoP JWT proof for Google ``refresh_token`` exchange."""
    claims: dict[str, Any] = {
        "jti": jti or b64url_encode(secrets.token_bytes(24)),
        "htm": "POST",
        "htu": canonical_htu(token_url),
        "iat": int(time.time()) if iat is None else int(iat),
    }
    if nonce:
        claims["nonce"] = str(nonce)
    return _sign_dpop_jwt(private_jwk, claims)


def verify_dpop_proof(
    proof: str,
    *,
    expected_htm: str | None = None,
    expected_htu: str | None = None,
    expected_jti: str | None = None,
    expected_nonce: str | None = None,
    expected_public_jwk: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify an ES256 DPoP JWT proof's structure, P1363 signature, and optional claim constraints."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    parts = str(proof or "").split(".")
    if len(parts) != 3:
        raise ValueError("DPoP proof must have exactly 3 compact JWS segments.")
    header = json.loads(b64url_decode(parts[0]).decode("utf-8"))
    claims = json.loads(b64url_decode(parts[1]).decode("utf-8"))
    raw_sig = b64url_decode(parts[2])

    if header.get("typ") != "dpop+jwt":
        raise ValueError(f"Unexpected DPoP typ: {header.get('typ')!r}")
    if header.get("alg") != "ES256":
        raise ValueError(f"Unexpected DPoP alg: {header.get('alg')!r}")
    hdr_jwk = header.get("jwk")
    if not isinstance(hdr_jwk, dict) or set(hdr_jwk.keys()) != {"kty", "crv", "x", "y"}:
        raise ValueError("DPoP header jwk must contain only kty, crv, x, and y.")
    if expected_public_jwk is not None and public_jwk(expected_public_jwk) != hdr_jwk:
        raise ValueError("DPoP header jwk does not match expected public key.")
    if len(raw_sig) != _P256_COORD_BYTES * 2:
        raise ValueError(f"ES256 signature must be 64-byte IEEE P1363, got {len(raw_sig)} bytes.")

    der_sig = p1363_to_der(raw_sig)
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    load_public_key(hdr_jwk).verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))

    if expected_htm is not None and claims.get("htm") != expected_htm:
        raise ValueError(f"DPoP htm mismatch: expected {expected_htm!r}, got {claims.get('htm')!r}")
    if expected_htu is not None and claims.get("htu") != canonical_htu(expected_htu):
        raise ValueError(f"DPoP htu mismatch: expected {expected_htu!r}, got {claims.get('htu')!r}")
    if expected_jti is not None and claims.get("jti") != expected_jti:
        raise ValueError("DPoP jti mismatch.")
    if expected_nonce is not None and claims.get("nonce") != expected_nonce:
        raise ValueError("DPoP nonce mismatch.")
    return header, claims


def parse_server_date_offset(date_header: str | None, *, now: float | None = None) -> int | None:
    """Return ``server_unix_seconds - local_unix_seconds`` from an HTTP ``Date`` header, or ``None``."""
    raw = str(date_header or "").strip()
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    local_now = time.time() if now is None else float(now)
    return round(dt.timestamp() - local_now)


def validate_granted_scopes(
    scope_value: str | None,
    *,
    required_scope: str = PER_USER_QUOTA_SCOPE,
) -> tuple[str, ...]:
    """Validate that the granted OAuth ``scope`` string contains the required per-user quota scope."""
    granted = tuple(token for token in str(scope_value or "").split() if token)
    if required_scope not in granted:
        raise _google_err(
            "Google AI Ultra quota access was not granted during sign-in. "
            "Sign in again and approve the requested permissions so Hermes can use your Google AI Ultra plan.",
            "google_scope_not_granted",
            relogin=True,
        )
    return granted


def validate_id_token_claims(
    id_token: str | None,
    *,
    expected_client_id: str,
    expected_nonce: str | None = None,
    now: float | None = None,
    clock_skew_seconds: int = _ID_TOKEN_CLOCK_SKEW_SECONDS,
) -> dict[str, Any]:
    """Validate Google OIDC ``id_token`` claims (``iss``, ``aud``, ``exp``, ``nonce``, ``sub``).

    Never includes the raw ``id_token`` string in raised errors.
    """
    token = str(id_token or "").strip()
    parts = token.split(".")
    if len(parts) != 3:
        raise _google_err("Google sign-in returned a malformed ID token.", "google_id_token_invalid", relogin=True)
    try:
        claims = json.loads(b64url_decode(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _google_err("Google sign-in returned an unreadable ID token.", "google_id_token_invalid",
                          relogin=True) from exc
    if not isinstance(claims, dict):
        raise _google_err("Google sign-in returned an invalid ID token payload.", "google_id_token_invalid",
                          relogin=True)

    issuer = str(claims.get("iss") or "").strip()
    if issuer not in GOOGLE_ID_TOKEN_ISSUERS:
        raise _google_err("Google ID token issuer is not trusted.", "google_id_token_issuer_invalid", relogin=True)

    aud = claims.get("aud")
    if isinstance(aud, str):
        aud_ok = hmac.compare_digest(aud, expected_client_id)
    elif isinstance(aud, list):
        azp = str(claims.get("azp") or "")
        aud_ok = expected_client_id in aud and (len(aud) == 1 or hmac.compare_digest(azp, expected_client_id))
    else:
        aud_ok = False
    if not aud_ok:
        raise _google_err("Google ID token audience does not match this OAuth client.",
                          "google_id_token_audience_mismatch", relogin=True)

    exp_raw = claims.get("exp")
    if isinstance(exp_raw, bool) or not isinstance(exp_raw, (int, float)):
        raise _google_err("Google ID token is missing a valid expiration claim.", "google_id_token_invalid",
                          relogin=True)
    current_time = time.time() if now is None else float(now)
    if float(exp_raw) <= current_time - float(clock_skew_seconds):
        raise _google_err("Google ID token has expired. Sign in again.", "google_id_token_expired", relogin=True)

    if expected_nonce:
        token_nonce = str(claims.get("nonce") or "")
        if not token_nonce or not hmac.compare_digest(token_nonce, expected_nonce):
            raise _google_err("Google ID token nonce mismatch — aborting sign-in.",
                              "google_id_token_nonce_mismatch", relogin=True)

    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise _google_err("Google ID token is missing a subject identifier (sub).", "google_id_token_invalid",
                          relogin=True)

    email = str(claims.get("email") or "").strip()
    name = str(claims.get("name") or "").strip()
    return {
        "sub": sub,
        "email": email,
        "name": name,
        "iss": issuer,
        "aud": expected_client_id,
        "exp": int(exp_raw),
        "email_verified": bool(claims.get("email_verified", False)),
    }
