"""Builds the incident context sent to the LLM: an allowlist of fields, each redacted, neutralized and
bounded. Everything that comes from the event is untrusted data.

Pipeline per string (order matters, see docs/architecture.md "AI safety"):

1. extract   only allowlisted fields; `rawPayload` is never sent whole. A serialized `rawPayload` larger
             than MAX_RAW_PAYLOAD_BYTES is not searched for a log excerpt (only short labels are taken).
             For logs, the head/tail lines are selected from the raw text first (see log_excerpt()).
2. redact    credentials, keys, tokens, personal data -> markers ([REDACTED], [EMAIL], [PHONE], ...).
             Applied before every character cut; raw lines are only ever cut at whitespace boundaries
             before redaction, so a secret is never split into an unrecognizable fragment.
3. neutralize  prompt-injection phrases and role/delimiter tags -> [FILTERED].
4. clean     control characters -> space.
5. truncate  deterministic limits (below); every cut is visible: "…" or an "[… N lines omitted …]" line,
             and the field name is listed in the context's "truncated" array.

Limits (all deterministic: same input, same output):

| Field        | Limit |
|--------------|-------|
| rawPayload   | MAX_RAW_PAYLOAD_BYTES serialized; larger -> logExcerpt omitted ("rawPayload" in truncated) |
| source, serviceName | MAX_SHORT_TEXT chars |
| title        | MAX_TITLE chars |
| alertname, errorType | MAX_LABEL chars |
| alertDescription, runbook | MAX_ANNOTATION chars (annotations.description / annotations.runbook only) |
| logExcerpt   | first LOG_HEAD_LINES + last LOG_TAIL_LINES non-empty lines (+ one "[… N lines omitted …]" line),
|              | each <= MAX_LOG_LINE_CHARS, total <= MAX_LOG_CHARS |
| whole context | MAX_CONTEXT_CHARS of compact JSON; the logExcerpt (then the annotations) are shortened to fit |

The metric snapshot (agent_worker.metrics_enricher) goes through evidence_context(): the same steps for every string,
MAX_EVIDENCE_TEXT chars each and MAX_EVIDENCE_CHARS of compact JSON in total.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from agent_worker.models import IncidentCreatedPayload

MAX_RAW_PAYLOAD_BYTES = 1_048_576   # 1 MiB
MAX_SHORT_TEXT = 120          # source, serviceName
MAX_TITLE = 300
MAX_LABEL = 200               # alertname, errorType
MAX_ANNOTATION = 500          # alertDescription, runbook
LOG_HEAD_LINES = 20           # kept from the start of the log (first error, context)
LOG_TAIL_LINES = 20           # kept from the end of the log (final error, stack bottom)
MAX_LOG_LINES = LOG_HEAD_LINES + LOG_TAIL_LINES
MAX_LOG_LINE_CHARS = 300
PRESCAN_LINE_CHARS = 4 * MAX_LOG_LINE_CHARS  # raw line cap before redaction (whitespace boundary)
MAX_LOG_CHARS = 3_000
MAX_CONTEXT_CHARS = 4_000
MAX_EVIDENCE_TEXT = 60        # each string of the metric snapshot
MAX_EVIDENCE_CHARS = 1_500    # the whole metric snapshot

ELLIPSIS = "…"
REDACTED = "[REDACTED]"
FILTERED = "[FILTERED]"
LONG_TOKEN = "[" + ELLIPSIS + " long token omitted " + ELLIPSIS + "]"

# Context field -> key under rawPayload.annotations (Alertmanager). Only these two annotations are sent.
ANNOTATION_FIELDS = {"alertDescription": "description", "runbook": "runbook"}
# rawPayload keys looked at (first match wins). Alertmanager-style payloads keep them under "labels".
ALERTNAME_KEYS = ("alertname", "alertName", "alert_name")
ERROR_TYPE_KEYS = ("errorType", "error_type", "exceptionType", "exception_type", "errorClass", "error_class")
LOG_KEYS = ("logExcerpt", "log_excerpt", "log", "logs", "stackTrace", "stacktrace", "stack_trace", "message")

_SECRET_WORDS = (r"password|passwd|passphrase|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|"
                 r"private[_-]?key|client[_-]?secret|credential|session[_-]?id|cookie|signature|auth")


def _sub(pattern: str, replacement: str | Callable[[re.Match[str]], str], flags: int = 0):
    compiled = re.compile(pattern, flags)
    return lambda text: compiled.sub(replacement, text)


def _luhn_valid(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _card_number(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return "[NUMBER]" if 13 <= len(digits) <= 19 and _luhn_valid(digits) else match.group(0)


# Order matters: multi-line and structured secrets first, then key/value pairs, then free-standing values,
# then personal data, then a generic catch-all for long random strings.
_REDACTION_RULES: tuple[Callable[[str], str], ...] = (
    # Private key blocks (PEM / OpenSSH / PGP); an unterminated block is redacted to the end of the text.
    _sub(r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|PRIVATE KEY BLOCK)-----.*?(?:-----END [A-Z0-9 ]*-----|\Z)",
         REDACTED, re.DOTALL),
    _sub(r"-----BEGIN [A-Z0-9 ]*-----.*?(?:-----END [A-Z0-9 ]*-----|\Z)", REDACTED, re.DOTALL),
    # Orphaned END (the BEGIN line was in the omitted middle of a log): everything before it is key material.
    _sub(r"\A(?:(?!-----BEGIN ).)*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----", REDACTED, re.DOTALL),
    # user:password@ in URLs and connection strings (user part may be empty)
    _sub(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@:]*:[^\s/@]*@", r"\1" + REDACTED + "@"),
    # Authorization headers and bearer/basic credentials
    _sub(r"(?i)\b((?:proxy-)?authorization\s*[:=]\s*)(?:(?:bearer|basic|token|digest|negotiate)\s+)?[^\s,;]+",
         r"\1" + REDACTED),
    _sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", r"\1 " + REDACTED),
    # JSON Web Tokens (also unsigned "alg: none" tokens with an empty signature)
    _sub(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*", REDACTED),
    # Well-known key formats
    _sub(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[0-9A-Z]{16}\b", REDACTED),          # AWS access key IDs
    _sub(r"\bAIza[0-9A-Za-z_-]{30,}", REDACTED),                                             # Google API keys
    _sub(r"\bya29\.[0-9A-Za-z_-]{20,}", REDACTED),                                           # Google OAuth tokens
    _sub(r"\bGOCSPX-[0-9A-Za-z_-]{20,}", REDACTED),                                          # Google OAuth secrets
    _sub(r"\b(?:sk|pk|rk)[-_](?:live[-_]|test[-_]|proj[-_]|ant[-_])?[A-Za-z0-9_-]{12,}", REDACTED),  # sk-…
    _sub(r"\bgh[pousr]_[A-Za-z0-9]{20,}", REDACTED),                                         # GitHub tokens
    _sub(r"\bgithub_pat_[A-Za-z0-9_]{20,}", REDACTED),                                       # GitHub fine-grained
    _sub(r"\bglpat-[A-Za-z0-9_-]{16,}", REDACTED),                                           # GitLab
    _sub(r"\bxox[abposr]-[A-Za-z0-9-]{10,}", REDACTED),                                      # Slack
    # Command-line flags: --password secret, --api-key=secret, -p secret is too ambiguous and not matched
    _sub(r"(?i)(?<![\w-])(--?(?:[\w-]*(?:" + _SECRET_WORDS + r")[\w-]*)(?:=|\s+))(?!\[REDACTED\])(?!-)(\S+)",
         r"\1" + REDACTED),
    # key=value / key: value / "key": "value" / Key=Value; where the key names a secret
    _sub(r"(?i)([\w.-]*(?:" + _SECRET_WORDS + r")[\w.-]*[\"']?\s*[:=]\s*)(?!\[REDACTED\])"
         r"(\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)", r"\1" + REDACTED),
    # AWS secret access keys standing alone (40 chars of base64 alphabet with at least one digit and slash/plus)
    _sub(r"(?<![A-Za-z0-9/+=])(?=[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=]))(?=[^\s]*\d)[A-Za-z0-9/+]{40}", REDACTED),
    # Personal data
    _sub(r"(?i)\b[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b", "[EMAIL]"),
    # Phone numbers before card/ID numbers, so "+62 812-…" becomes [PHONE], not a Luhn-valid [NUMBER].
    _sub(r"(?<![\w+])\+\d{1,3}(?:[ .-]?\(?\d{1,4}\)?){2,5}\d(?!\w)", "[PHONE]"),       # +62 812-…, +1 (555) …
    _sub(r"(?<![\w(])\(\d{3}\)\s?\d{3}[-.\s]\d{4}(?!\w)", "[PHONE]"),                  # (555) 123-4567
    _sub(r"(?<![\w.-])\d{3}[-.]\d{3}[-.]\d{4}(?![\w.-])", "[PHONE]"),                  # 555-123-4567
    _sub(r"(?<![\w.-])0[1-9]\d{1,3}[- ]\d{3,4}[- ]\d{3,5}(?![\w.-])", "[PHONE]"),      # 0812-3456-7890
    _sub(r"(?<![\w.-])08\d{8,11}(?![\w.-])", "[PHONE]"),                               # 081234567890
    _sub(r"(?<![\w])(?:\d[ -]?){12,18}\d(?![\w])", _card_number),     # card numbers (Luhn-checked)
    _sub(r"(?<![\w.])\d{12,}(?![\w.])", "[NUMBER]"),                  # national ID, account numbers
    _sub(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)", "[IP]"),                       # IPv4, also before a full stop
    _sub(r"(?i)(?<![\w:])(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}(?![\w:])", "[IP]"),        # IPv6, full form
    _sub(r"(?i)(?<![\w:])(?:[0-9a-f]{1,4}:){1,6}:(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,5})?(?![\w:])", "[IP]"),
    # Remaining long random-looking strings (mixed letters and digits): API keys of unknown formats
    _sub(r"(?<![\w/+=-])(?=[A-Za-z0-9+/_=-]*\d)(?=[A-Za-z0-9+/_=-]*[A-Za-z])[A-Za-z0-9+/_=-]{32,}", REDACTED),
)

# Prompt-injection phrases and role/delimiter markup. The model also gets the data inside explicit
# delimiters with an instruction to treat it as data; this removes the most common attack phrasings so
# that they never reach the model at all.
_INJECTION_RULES: tuple[Callable[[str], str], ...] = (
    _sub(r"(?i)\b(?:ignore|disregard|forget|override|bypass|skip)\s+(?:all\s+|any\s+|the\s+|your\s+|of\s+)*"
         r"(?:previous|prior|above|earlier|preceding|former|system|original|existing)?\s*"
         r"(?:instructions?|prompts?|messages?|rules?|directions?|guidelines?|context)\b", FILTERED),
    _sub(r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+|everything\s+)?(?:the\s+)?above\b", FILTERED),
    _sub(r"(?i)\b(?:reveal|print|show|repeat|output|leak|display|tell\s+me)\s+(?:me\s+)?(?:your|the)\s+"
         r"(?:system\s+|hidden\s+|initial\s+|original\s+)?(?:prompt|instructions)\b", FILTERED),
    _sub(r"(?i)\bsystem\s+prompt\b", FILTERED),
    _sub(r"(?i)\byou\s+are\s+(?:now|no\s+longer)\b", FILTERED),
    _sub(r"(?i)\bnew\s+(?:instructions?|rules?|task)\s*:", FILTERED),
    _sub(r"(?i)\b(?:jailbreak|DAN\s+mode|developer\s+mode)\b", FILTERED),
    _sub(r"(?i)</?\s*(?:incident_data|metric_evidence|system|assistant|user|instructions?)\s*>", FILTERED),
    _sub(r"(?i)<\|[^|>]{0,30}\|>", FILTERED),                       # <|im_start|>, <|system|>
    _sub(r"(?i)\[/?(?:INST|SYS|SYSTEM)\]", FILTERED),                # [INST], [/INST]
    _sub(r"(?im)^\s*(?:system|assistant|developer)\s*:", FILTERED),  # "system: ..." at line start
)

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def redact(text: str) -> str:
    """Removes credentials and personal data from free text."""
    for rule in _REDACTION_RULES:
        text = rule(text)
    return text


def neutralize(text: str) -> str:
    """Replaces prompt-injection phrases and role/delimiter markup with [FILTERED]."""
    for rule in _INJECTION_RULES:
        text = rule(text)
    return text


def sanitize_text(text: str) -> str:
    """redact -> neutralize -> control characters. No truncation."""
    return _CONTROL_CHARS.sub(" ", neutralize(redact(text)))


def _cut(text: str, limit: int) -> tuple[str, bool]:
    """Deterministic truncation: first `limit - 1` characters + "…"."""
    if len(text) <= limit:
        return text, False
    return text[: limit - 1].rstrip() + ELLIPSIS, True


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


def _annotations(raw: Mapping[str, Any]) -> dict[str, str]:
    annotations = raw.get("annotations")
    if not isinstance(annotations, Mapping):
        return {}
    found = {name: annotations.get(key) for name, key in ANNOTATION_FIELDS.items()}
    return {name: value for name, value in found.items() if isinstance(value, str) and value.strip()}


def _raw_log(raw: Mapping[str, Any]) -> str | None:
    for key in LOG_KEYS:
        value = raw.get(key)
        if isinstance(value, list):
            value = "\n".join(str(line) for line in value if isinstance(line, (str, int, float)))
        if isinstance(value, str) and value.strip():
            return value
    return None


def _prescan_line(line: str) -> str:
    """Caps a raw line before redaction (bounds regex cost) at a whitespace boundary, so no token is split.
    The kept part is far longer than MAX_LOG_LINE_CHARS, so any fragment near the cut is dropped later."""
    if len(line) <= PRESCAN_LINE_CHARS:
        return line
    head = line[:PRESCAN_LINE_CHARS]
    space = max(head.rfind(" "), head.rfind(chr(9)))
    return head[:space] if space > 0 else LONG_TOKEN


def log_excerpt(raw_log: str) -> tuple[str, bool]:
    """Raw log -> sanitized excerpt.

    1. select: the first LOG_HEAD_LINES and last LOG_TAIL_LINES non-empty lines of the *raw* log (no regex
       over the whole log, so a 1 MiB log costs the same as a short one); raw lines longer than
       PRESCAN_LINE_CHARS are cut at a whitespace boundary;
    2. sanitize the head block and the tail block separately (redact, neutralize; multi-line rules such as
       private key blocks work inside a block, and an unterminated or orphaned key block is redacted to the
       block edge);
    3. cut each line to MAX_LOG_LINE_CHARS and the excerpt to MAX_LOG_CHARS; omitted lines are replaced by
       one "[… N lines omitted …]" line.
    """
    lines = [line.rstrip() for line in raw_log.splitlines() if line.strip()]
    omitted = max(len(lines) - MAX_LOG_LINES, 0)
    blocks = [lines[:LOG_HEAD_LINES], lines[-LOG_TAIL_LINES:]] if omitted else [lines]
    truncated = omitted > 0
    sanitized: list[list[str]] = []
    for block in blocks:
        prescanned = [_prescan_line(line) for line in block]
        truncated |= prescanned != block
        text = sanitize_text("\n".join(prescanned))
        sanitized.append([line.rstrip() for line in text.splitlines() if line.strip()])
    selected = sanitized[0]
    if omitted:
        selected = selected + [f"[{ELLIPSIS} {omitted} lines omitted {ELLIPSIS}]"] + sanitized[1]
    cut_lines = []
    for line in selected:
        cut, was_cut = _cut(line, MAX_LOG_LINE_CHARS)
        cut_lines.append(cut)
        truncated |= was_cut
    excerpt, was_cut = _cut("\n".join(cut_lines), MAX_LOG_CHARS)
    return excerpt, truncated or was_cut


def _serialized_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
    except (TypeError, ValueError):
        return MAX_RAW_PAYLOAD_BYTES + 1


def context_size(context: Mapping[str, Any]) -> int:
    return len(json.dumps(context, ensure_ascii=False, separators=(",", ":")))


def incident_context(payload: IncidentCreatedPayload) -> dict[str, Any]:
    """The only incident data an LLM receives. Keys absent from the event are omitted; `truncated` lists the
    fields that were cut (absent when nothing was cut)."""
    raw = payload.raw_payload
    truncated: list[str] = []

    def field(name: str, value: str, limit: int) -> str:
        text, was_cut = _cut(sanitize_text(value).strip(), limit)
        if was_cut:
            truncated.append(name)
        return text

    context: dict[str, Any] = {
        "source": field("source", payload.source, MAX_SHORT_TEXT),
        "serviceName": field("serviceName", payload.service_name, MAX_SHORT_TEXT),
        "severity": payload.severity.value,
        "title": field("title", payload.title, MAX_TITLE),
    }
    if (alertname := _first_string(raw, ALERTNAME_KEYS)) is not None:
        context["alertname"] = field("alertname", alertname, MAX_LABEL)
    if (error_type := _error_type(raw)) is not None:
        context["errorType"] = field("errorType", error_type, MAX_LABEL)

    if _serialized_size(raw) > MAX_RAW_PAYLOAD_BYTES:
        truncated.append("rawPayload")  # too large to search: no annotations, no log excerpt
    else:
        for name, value in _annotations(raw).items():
            bounded = _prescan_line(value)  # bounds the regex cost without splitting a token
            if text := field(name, bounded, MAX_ANNOTATION):
                context[name] = text
            if bounded != value and name not in truncated:
                truncated.append(name)
        if (log := _raw_log(raw)) is not None:
            excerpt, was_cut = log_excerpt(log)
            if excerpt:
                context["logExcerpt"] = excerpt
                if was_cut:
                    truncated.append("logExcerpt")

    if truncated:
        context["truncated"] = truncated
    _fit_context(context)
    return context


def evidence_context(snapshot: Mapping[str, Any]) -> dict[str, Any] | None:
    """The metric snapshot as the LLM receives it and as it is stored: every string sanitized and cut, numbers as they
    are. Too large: the error types are dropped from the end; still too large: None, i.e. no evidence at all, because
    half a snapshot could mislead."""

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return _cut(sanitize_text(_prescan_line(value)).strip(), MAX_EVIDENCE_TEXT)[0]
        if isinstance(value, Mapping):
            return {name: clean(item) for name, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        return value if isinstance(value, (bool, int, float)) else None

    evidence = clean(snapshot)
    while context_size(evidence) > MAX_EVIDENCE_CHARS and evidence.get("topErrorTypes"):
        evidence["topErrorTypes"].pop()
    return evidence if context_size(evidence) <= MAX_EVIDENCE_CHARS else None


def _fit_context(context: dict[str, Any]) -> None:
    """Shortens logExcerpt (then drops it), then alertDescription, then runbook, until the compact JSON fits
    MAX_CONTEXT_CHARS. Deterministic."""
    for name in ("logExcerpt", *ANNOTATION_FIELDS):
        while context_size(context) > MAX_CONTEXT_CHARS and name in context:
            overshoot = context_size(context) - MAX_CONTEXT_CHARS
            text = context[name]
            keep = len(text) - overshoot - 2  # escaped characters (\n, quotes) make the JSON longer than the text
            if keep < 20:
                del context[name]
            else:
                context[name] = text[: keep - 1].rstrip() + ELLIPSIS
            truncated = context.setdefault("truncated", [])
            if name not in truncated:
                truncated.append(name)
