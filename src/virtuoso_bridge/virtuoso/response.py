"""Shared helpers for normalizing SKILL transport responses."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def response_fields(response: Any) -> tuple[list[str], Any, str]:
    """Return errors, status, and output from object or dictionary responses."""
    if isinstance(response, dict):
        result = response.get("result") if isinstance(response.get("result"), dict) else {}
        errors = response.get("errors") or result.get("errors")
        status = response.get("status") or result.get("status")
        output = response.get("output")
        if output is None:
            output = result.get("output", "")
        if response.get("ok") is False and not errors:
            errors = [response.get("error") or result.get("error") or "request failed"]
        return _error_messages(errors), status, _output_text(output)

    return (
        _error_messages(getattr(response, "errors", None)),
        getattr(response, "status", None),
        _output_text(getattr(response, "output", "")),
    )


def _error_messages(errors: Any) -> list[str]:
    if errors is None or errors == "":
        return []
    if isinstance(errors, str):
        return [errors]
    if isinstance(errors, Iterable):
        return [str(error) for error in errors]
    return [str(errors)]


def _output_text(output: Any) -> str:
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    return str(output)


UNKNOWN_TRANSPORT_MARKERS = (
    "socket timeout",
    "socket error",
    "connection refused",
)


def error_text(result: Any) -> str:
    """The result's errors as one line, empty when there are none."""
    return "; ".join(getattr(result, "errors", []) or [])


def transport_outcome_unknown(result: Any) -> bool:
    """Whether a failed request may still have run in Virtuoso."""
    metadata = getattr(result, "metadata", None)
    if isinstance(metadata, dict):
        if (
            metadata.get("outcome") == "not_started"
            or metadata.get("request_sent") is False
        ):
            return False
        if metadata.get("outcome") == "unknown":
            return True
        if metadata.get("request_handle") and not getattr(result, "ok", False):
            return True
    detail = error_text(result).lower()
    return not getattr(result, "ok", False) and any(
        marker in detail for marker in UNKNOWN_TRANSPORT_MARKERS
    )


__all__ = ["UNKNOWN_TRANSPORT_MARKERS", "error_text", "response_fields", "transport_outcome_unknown"]
