"""Recognize Workboard-hosted OAuth credentials at non-OAuth boundaries.

Only authorization/consent endpoints may return these opaque protocol
values. This is format-based defense in depth, not a universal secret scanner.
"""
import re
import secrets

BOARD_CREDENTIAL = re.compile(r"(?i)(?:awb_|aws_|awp_|awo_|awc_|awq_)[A-Za-z0-9_-]{20,}")
OAUTH_SECRET = re.compile(r"(?i)(?:awo_|awc_|awq_)[A-Za-z0-9_-]{20,}")
# A generated credential payload can otherwise contain an embedded reserved
# marker by chance and be irreversibly redacted/rejected by another boundary.
# Keep the marker detectors strict; prevent collisions at issuance instead.
_RESERVED_PAYLOAD_MARKER = re.compile(r"(?i)(?:awb_|aws_|awp_|awo_|awc_|awq_)")
_PAYLOAD_ATTEMPTS = 32


def random_credential_payload():
    """Draw a 43-character opaque payload from 32 CSPRNG bytes.

    Rejection sampling is uniform over the allowed random payloads. Prefixes
    are added only by the typed issuer, never inferred from arbitrary text.
    An exhausted random source fails closed without disclosing any draw.
    """
    for _ in range(_PAYLOAD_ATTEMPTS):
        value = secrets.token_urlsafe(32)
        if not _RESERVED_PAYLOAD_MARKER.search(value):
            return value
    raise RuntimeError("Could not generate an opaque credential")


def contains_oauth_secret(value):
    if isinstance(value,str):
        return bool(OAUTH_SECRET.search(value))
    if isinstance(value,dict):
        return any(contains_oauth_secret(k) or contains_oauth_secret(v) for k,v in value.items())
    if isinstance(value,(list,tuple)):
        return any(contains_oauth_secret(v) for v in value)
    return False


def scrub_oauth(value):
    if isinstance(value,str):
        return OAUTH_SECRET.sub("[REDACTED]",value)
    if isinstance(value,dict):
        return {k:scrub_oauth(v) for k,v in value.items() if not contains_oauth_secret(k)}
    if isinstance(value,(list,tuple)):
        return [scrub_oauth(v) for v in value]
    return value
