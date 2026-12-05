"""Strict JSON request bodies (api-contract.md §1)."""

import json
import math
import re

MAX_BODY = 65536
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")


class BodyError(ValueError):
    """An invalid body: (status, code, message)."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _no_duplicates(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise BodyError(400, "invalid_request", "The body has a duplicate key.")
        seen[key] = value
    return seen


def _no_constant(name):
    raise BodyError(400, "invalid_request", f"The body contains {name}, which is not allowed.")


def _finite_float(text):
    value = float(text)
    if math.isinf(value) or math.isnan(value):
        raise BodyError(400, "invalid_request", "The body contains a number that is not finite.")
    return value


def parse(raw, content_type):
    """One JSON object from raw bytes, or BodyError."""
    if len(raw) > MAX_BODY:
        raise BodyError(413, "body_too_large", "The body is larger than 64 KiB.")
    media = (content_type or "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        raise BodyError(415, "unsupported_media_type", "Send application/json.")
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant,
                          parse_float=_finite_float)
    except BodyError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise BodyError(400, "invalid_request", "The body is not valid JSON.") from None
    if not isinstance(data, dict):
        raise BodyError(400, "invalid_request", "The body must be one JSON object.")
    return data


def only_keys(data, required, optional=()):
    """Refuse missing or unknown keys."""
    missing = [k for k in required if k not in data]
    unknown = [k for k in data if k not in required and k not in optional]
    if missing or unknown:
        # Unknown keys are untrusted input and may themselves contain secrets.
        raise BodyError(400, "invalid_request", "The body has missing or unknown keys.")


def request_id(data):
    value = data.get("request_id")
    if not isinstance(value, str) or not REQUEST_ID_RE.fullmatch(value):
        raise BodyError(400, "invalid_request",
                        "request_id must be 16-64 characters of A-Z, a-z, 0-9, _ or -.")
    return value


def revision(data):
    """expected_revision: a JSON integer >= 1; bool, float and str are refused."""
    value = data.get("expected_revision")
    if type(value) is not int or value < 1:
        raise BodyError(400, "invalid_request", "expected_revision must be an integer of at least 1.")
    return value
