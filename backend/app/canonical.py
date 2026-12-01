"""Canonical JSON for validated OpsLedger values and their SHA-256 digests."""

from hashlib import sha256
import json


MAX_SAFE_INTEGER = (1 << 53) - 1


def _validate(value):
    if value is None or type(value) is bool:
        return
    if type(value) is int and -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER:
        return
    if type(value) is str:
        # Reject lone surrogates so different runtimes hash only Unicode scalar text.
        value.encode("utf-8")
        return
    if type(value) is list:
        for item in value:
            _validate(item)
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("Canonical JSON keys must be strings.")
            _validate(key)
            _validate(item)
        return
    raise ValueError("Unsupported canonical JSON value.")


def canonical_json(value) -> bytes:
    """Encode in Unicode code point key order with compact ASCII JSON escapes."""
    try:
        _validate(value)
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    except (UnicodeEncodeError, RecursionError):
        raise ValueError("Canonical JSON requires scalar text and finite nesting.") from None


def canonical_sha256(value) -> str:
    return sha256(canonical_json(value)).hexdigest()
