"""The one structured API error (api-contract.md §2)."""

import json


class ApiError(Exception):
    def __init__(self, status, code, message, fields=None, current_revision=None, headers=()):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.fields, self.current_revision, self.headers = fields, current_revision, tuple(headers)

    def body(self):
        error = {"code": self.code, "message": self.message}
        if self.fields:
            error["fields"] = self.fields
        if self.current_revision is not None:
            error["current_revision"] = self.current_revision
        return encode({"error": error})


def encode(payload):
    """Deterministic JSON bytes for every response (stored replays reuse them)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
