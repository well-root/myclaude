"""Sanitize only persisted diagnostics. Never change the live event or conversation."""
from __future__ import annotations

import logging
import re

_FIELDS = {"type", "method", "session_id", "run_id", "parent_run_id", "tool_use_id",
           "tool_name", "status", "step", "steps", "ts", "elapsed_ms", "attempt",
           "error_type", "decision", "event_type", "sub_id", "stop_reason", "usage",
           "message_count", "tool_count", "latency_ms", "reason", "input_tokens",
           "output_tokens", "context_pct", "model", "mode", "id", "code"}
_PRIVATE = re.compile(r"password|passwd|secret|token$|api[_-]?key|authorization|cookie", re.I)
_CREDENTIALS = re.compile(
    r"(?i)\b(?:bearer\s+\S+|(?:[a-z0-9_-]*(?:password|passwd|secret|token|api[_-]?key|authorization|cookie))"
    r"""["']?\s*[:=]\s*(?:(?:bearer|basic)\s+)?(?:"[^"]*"|'[^']*'|[^\s,;]+)|(?:sk-|ghp_|github_pat_)[\w-]{8,})"""
)
_KEY = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)", re.S)


def redact(text: str) -> str:
    return _CREDENTIALS.sub("[redacted]", _KEY.sub("[redacted]", text))


def sanitize(data, *, include_payload: bool):
    if isinstance(data, dict):
        return {key: ("[redacted]" if _PRIVATE.search(key) and not (key == "token" and data.get("type") == "llm.token")
                      else sanitize(value, include_payload=include_payload))
                for key, value in data.items() if include_payload or key in _FIELDS}
    if isinstance(data, (list, tuple)):
        return [sanitize(v, include_payload=include_payload) for v in data]
    return redact(data) if isinstance(data, str) else data


class SafeFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))
