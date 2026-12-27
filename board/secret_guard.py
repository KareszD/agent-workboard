"""Recognize Workboard-hosted OAuth credentials at non-OAuth boundaries.

Only authorization/consent endpoints may return these opaque protocol
values. This is format-based defense in depth, not a universal secret scanner.
"""
import re

BOARD_CREDENTIAL = re.compile(r"(?i)(?:awb_|aws_|awp_|awo_|awc_|awq_)[A-Za-z0-9_-]{20,}")
OAUTH_SECRET = re.compile(r"(?i)(?:awo_|awc_|awq_)[A-Za-z0-9_-]{20,}")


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
