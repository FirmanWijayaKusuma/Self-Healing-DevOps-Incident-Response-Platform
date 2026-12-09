"""Builds the incident context sent to the LLM: an allowlist of fields, each redacted and bounded.

Nothing else from the event leaves the worker. In particular `rawPayload` is never sent as a whole:
only `alertname`, an error type and a bounded log excerpt are picked out of it, and every string
(also title and service name) passes through `redact()`, which removes credentials, tokens, keys,
e-mail addresses and other personal data before the request is built.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from agent_worker.models import IncidentCreatedPayload

MAX_SHORT_TEXT = 120     # source, serviceName
MAX_TITLE = 300
MAX_LABEL = 200          # alertname, errorType
MAX_LOG_LINES = 40
MAX_LOG_CHARS = 2_000

REDACTED = "[REDACTED]"

# rawPayload keys looked at (first match wins). Alertmanager-style payloads keep them under "labels".
ALERTNAME_KEYS = ("alertname", "alertName", "alert_name")
ERROR_TYPE_KEYS = ("errorType", "error_type", "exceptionType", "exception_type", "errorClass", "error_class")
LOG_KEYS = ("logExcerpt", "log_excerpt", "log", "logs", "stackTrace", "stacktrace", "stack_trace", "message")

_SECRET_WORDS = (r"password|passwd|passphrase|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|"
                 r"private[_-]?key|client[_-]?secret|credential|session[_-]?id|cookie|signature|auth")


def _sub(pattern: str, replacement: str | Callable[[re.Match[str]], str], flags: int = 0):
    compiled = re.compile(pattern, flags)
    return lambda text: compiled.sub(replacement, text)


# Order matters: multi-line and structured secrets first, then key/value pairs, then free-standing values.
_RULES: tuple[Callable[[str], str], ...] = (
    # PEM private keys / certificates
    _sub(r"-----BEGIN [A-Z ]*-----.*?(?:-----END [A-Z ]*-----|\Z)", REDACTED, re.DOTALL),
    # user:password@ in URLs and connection strings
    _sub(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@:]*:[^\s/@]*@", r"\1" + REDACTED + "@"),
    # Authorization headers and bare bearer/basic credentials
    _sub(r"(?i)\b((?:proxy-)?authorization\s*[:=]\s*)(?:(?:bearer|basic|token|digest)\s+)?[^\s,;]+",
         r"\1" + REDACTED),
    _sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", r"\1 " + REDACTED),
    # JSON Web Tokens
    _sub(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*", REDACTED),
    # Well-known key formats: AWS, Google, OpenAI-style/LiteLLM, GitHub, GitLab, Slack, Stripe
    _sub(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", REDACTED),
    _sub(r"\bAIza[0-9A-Za-z_-]{30,}", REDACTED),
    _sub(r"\b(?:sk|pk|rk)[-_](?:live[-_]|test[-_]|proj[-_])?[A-Za-z0-9_-]{12,}", REDACTED),
    _sub(r"\bgh[pousr]_[A-Za-z0-9]{20,}", REDACTED),
    _sub(r"\bglpat-[A-Za-z0-9_-]{16,}", REDACTED),
    _sub(r"\bxox[abposr]-[A-Za-z0-9-]{10,}", REDACTED),
    # key=value / key: value / "key": "value" where the key names a secret
    _sub(r"(?i)([\w.-]*(?:" + _SECRET_WORDS + r")[\w.-]*[\"']?\s*[:=]\s*)(?!\[REDACTED\])(\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)",
         r"\1" + REDACTED),
    # Personal data
    _sub(r"(?i)\b[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b", "[EMAIL]"),
    _sub(r"\b\d{4}(?:[ -]\d{4}){3}\b", "[NUMBER]"),                  # card numbers written in groups
    _sub(r"(?<![\w.])\d{12,}(?![\w.])", "[NUMBER]"),                 # card, national ID, account numbers
    _sub(r"(?<![\w+])\+\d{1,3}(?:[ .-]?\(?\d{1,4}\)?){2,5}\d(?!\w)", "[PHONE]"),
    _sub(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", "[IP]"),
    # Remaining long random-looking strings (mixed letters and digits): API keys of unknown formats
    _sub(r"(?<![\w/+=-])(?=[A-Za-z0-9+/_=-]*\d)(?=[A-Za-z0-9+/_=-]*[A-Za-z])[A-Za-z0-9+/_=-]{32,}", REDACTED),
)

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def redact(text: str) -> str:
    """Removes credentials and personal data from free text."""
    for rule in _RULES:
        text = rule(text)
    return text


def _clean(value: str, limit: int) -> str:
    text = _CONTROL_CHARS.sub(" ", redact(value)).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _first_string(raw: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for container in (raw, raw.get("labels"), raw.get("annotations"), raw.get("error")):
        if not isinstance(container, Mapping):
            continue
        for key in keys:
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


def _error_type(raw: Mapping[str, Any]) -> str | None:
    found = _first_string(raw, ERROR_TYPE_KEYS)
    if found is None and isinstance(raw.get("error"), Mapping):
        found = _first_string(raw["error"], ("type", "class", "name"))
    return found


def _log_excerpt(raw: Mapping[str, Any]) -> str | None:
    for key in LOG_KEYS:
        value = raw.get(key)
        if isinstance(value, list):
            value = "\n".join(str(line) for line in value if isinstance(line, (str, int, float)))
        if isinstance(value, str) and value.strip():
            # Redact the whole excerpt before cutting it, so a secret cannot be split across the cut.
            lines = redact(value).splitlines()[:MAX_LOG_LINES]
            text = "\n".join(_CONTROL_CHARS.sub(" ", line).rstrip() for line in lines).strip()
            return text if len(text) <= MAX_LOG_CHARS else text[: MAX_LOG_CHARS - 1] + "…"
    return None


def incident_context(payload: IncidentCreatedPayload) -> dict[str, str]:
    """The only incident data an LLM receives. Keys absent from the event are omitted."""
    raw = payload.raw_payload
    context = {
        "source": _clean(payload.source, MAX_SHORT_TEXT),
        "serviceName": _clean(payload.service_name, MAX_SHORT_TEXT),
        "severity": payload.severity.value,
        "title": _clean(payload.title, MAX_TITLE),
    }
    if (alertname := _first_string(raw, ALERTNAME_KEYS)) is not None:
        context["alertname"] = _clean(alertname, MAX_LABEL)
    if (error_type := _error_type(raw)) is not None:
        context["errorType"] = _clean(error_type, MAX_LABEL)
    if (log_excerpt := _log_excerpt(raw)) is not None:
        context["logExcerpt"] = log_excerpt
    return context
