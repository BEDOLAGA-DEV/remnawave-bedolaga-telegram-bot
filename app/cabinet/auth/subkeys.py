"""Per-purpose keys derived from CABINET_JWT_SECRET.

The secret signs cabinet JWTs directly. Every other MAC (media download links,
email unsubscribe links) uses its own HKDF-SHA256 subkey (RFC 5869), so a value
signed for one purpose never verifies for another.
"""

import hashlib
import hmac

from app.config import settings


HKDF_SALT = b'bedolaga-cabinet-subkeys-v1'
_KEY_LENGTH = 32  # one SHA-256 block


def derive_subkey(purpose: str, *, secret: str | None = None) -> bytes:
    """HKDF-SHA256 subkey of the cabinet secret for ``purpose``."""
    if not purpose:
        raise ValueError('purpose must be a non-empty string')
    ikm = (secret if secret is not None else settings.get_cabinet_jwt_secret() or '').encode()
    prk = hmac.new(HKDF_SALT, ikm, hashlib.sha256).digest()
    return hmac.new(prk, purpose.encode() + b'\x01', hashlib.sha256).digest()[:_KEY_LENGTH]
