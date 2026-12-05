"""Telegram Bot API sender (sendMessage) over the public-network policy.

Outcome kinds:
- sent:     HTTP 200 with ok=true, an integer result.message_id and
            result.chat.id equal to the bound chat ID;
- not_sent: the request provably never left (address/connection/TLS setup);
- refused:  a definite provider refusal (codes only; description text is
            inspected for the code and then discarded);
- unknown:  anything after possible transmission without a valid answer
            (timeout, reset, invalid response, 5xx, unexpected status).
The token is only ever placed in the request path; no exception, log or
stored value contains it.
"""

import json
from dataclasses import dataclass

from . import netpolicy

HOST = "api.telegram.org"
BUDGET = 30.0
MAX_RESPONSE = 64 * 1024


@dataclass
class Outcome:
    kind: str                  # sent | not_sent | refused | unknown
    code: str
    retry_after: int = 0


class TelegramSender:
    def __init__(self, policy, clock=None):
        self.policy, self.clock = policy, clock

    def send(self, token, chat_id, text):
        deadline = netpolicy.Deadline(BUDGET, self.clock) if self.clock else netpolicy.Deadline(BUDGET)
        body = json.dumps({"chat_id": chat_id, "text": text, "disable_web_page_preview": True}).encode()
        try:
            status, _headers, raw = self.policy.request(
                "POST", HOST, 443, True, f"/bot{token}/sendMessage", deadline, body=body,
                headers=[("Content-Type", "application/json")], max_body=MAX_RESPONSE)
        except netpolicy.NetFailure as failure:
            if not failure.transmitted:
                return Outcome("not_sent", "timeout" if failure.code == "timeout" else "network")
            return Outcome("unknown", "timeout" if failure.code == "timeout" else "network")
        return interpret(status, raw, chat_id)


def interpret(status, raw, chat_id):
    try:
        data = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError, RecursionError):
        data = None
    if status == 200:
        result = data.get("result") if isinstance(data, dict) else None
        chat = result.get("chat") if isinstance(result, dict) else None
        if (isinstance(data, dict) and data.get("ok") is True and isinstance(result, dict)
                and type(result.get("message_id")) is int and result["message_id"] > 0 and isinstance(chat, dict)
                and type(chat.get("id")) is int and str(chat["id"]) == chat_id):
            return Outcome("sent", "ok")
        return Outcome("unknown", "invalid_response")
    if status >= 500:
        return Outcome("unknown", "provider_error")
    if (not isinstance(data, dict) or data.get("ok") is not False
            or type(data.get("error_code")) is not int or data["error_code"] != status):
        return Outcome("unknown", "invalid_response")
    if status == 429:
        params = data.get("parameters") if isinstance(data, dict) else None
        retry = params.get("retry_after") if isinstance(params, dict) else None
        return Outcome("refused", "rate_limited", retry if type(retry) is int and 1 <= retry <= 3600 else 30)
    if status in (401, 404):
        return Outcome("refused", "unauthorized")
    if status == 403:
        return Outcome("refused", "forbidden")
    if status == 400:
        description = data.get("description", "") if isinstance(data, dict) else ""
        found = isinstance(description, str) and "chat not found" in description.lower()
        return Outcome("refused", "chat_not_found" if found else "bad_request")
    return Outcome("unknown", "invalid_response")
