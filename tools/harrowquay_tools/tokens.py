"""Signed tokens for the lab: caller identities and approvals.

In production, a caller proves who it is with a JWT-SVID issued by SPIRE and signed with
the trust domain's keys, and the human task service signs approvals with a key held in
OpenBao. Both are JSON Web Tokens checked against public keys. The lab signs the same
claims with HMAC-SHA256 (the JWT "HS256" algorithm) so that it needs no key infrastructure;
the claims and the checks the gateway makes on them are the same.

Keys rotate (Chapter 19). Every token names its key in the JWT header's `kid`, and a verifier holds
a keyring: the current key first, then the keys it still accepts. Signing always uses the first key.
Rotation is: add the new key at the front of every verifier's keyring, switch signers to it, wait
out the longest token lifetime, then drop the old key. A token signed with a dropped key is refused.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime


class TokenError(Exception):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


Keyring = "bytes | list[bytes] | tuple[bytes, ...]"


def kid(key: bytes) -> str:
    """A key's identifier: the first 16 hex digits of its SHA-256. It names the key, never reveals it."""
    return hashlib.sha256(key).hexdigest()[:16]


def _ring(keys) -> list[bytes]:
    return [keys] if isinstance(keys, bytes) else list(keys)


def sign(claims: dict, key) -> str:
    """Sign with `key`, or with the first key of a keyring."""
    key = _ring(key)[0]
    header = _b64(json.dumps({"alg": "HS256", "kid": kid(key), "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    mac = hmac.new(key, f"{header}.{body}".encode(), hashlib.sha256).digest()
    return f"{header}.{body}.{_b64(mac)}"


def verify(token: str, key, audience: str, now: datetime) -> dict:
    """Return the claims if the token is well formed, signed by a key on the keyring, for this
    audience and unexpired."""
    try:
        header, body, mac = token.split(".")
        head = json.loads(_unb64(header))
        if head.get("alg") != "HS256":
            raise TokenError("unsupported signing algorithm")
        ring = {kid(k): k for k in _ring(key)}
        if head.get("kid") not in ring:
            raise TokenError(f"signed with a key that is not accepted (kid {head.get('kid')})")
        key = ring[head["kid"]]
        expected = hmac.new(key, f"{header}.{body}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(mac)):
            raise TokenError("bad signature")
        claims = json.loads(_unb64(body))
    except TokenError:
        raise
    except Exception as e:  # malformed base64, JSON or structure
        raise TokenError("malformed token") from e
    if claims.get("aud") != audience:
        raise TokenError(f"token is for {claims.get('aud')!r}, not {audience!r}")
    if "exp" not in claims or now.timestamp() >= claims["exp"]:
        raise TokenError("token has expired")
    return claims
