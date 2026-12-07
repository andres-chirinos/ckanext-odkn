"""Structured JSON logging helper for ckanext-odkn."""

from __future__ import annotations

import json
import logging
from typing import Any

LOGGER_NAME = "ckanext.odkn"


def get_logger(subname: str = "") -> logging.Logger:
    """Return a child logger under `ckanext.odkn`."""
    return logging.getLogger(f"{LOGGER_NAME}.{subname}" if subname else LOGGER_NAME)


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    *,
    run_id: str = "",
    dataset_id: str = "",
    effective_tlp: str = "",
    adapter_id: str = "",
    signing_kid: str = "",
    duration_ms: float | None = None,
    outcome: str = "ok",
    **extra: Any,
) -> None:
    """Emit a structured JSON log record over standard Python logging."""
    payload: dict[str, Any] = {
        "event": event,
        "outcome": outcome,
    }
    if run_id:
        payload["run_id"] = run_id
    if dataset_id:
        payload["dataset_id"] = dataset_id
    if effective_tlp:
        payload["effective_tlp"] = effective_tlp
    if adapter_id:
        payload["adapter_id"] = adapter_id
    if signing_kid:
        payload["signing_kid"] = signing_kid
    if duration_ms is not None:
        payload["duration_ms"] = round(duration_ms, 2)
    for k, v in extra.items():
        if v is not None:
            payload[k] = v
    logger.log(level, json.dumps(payload, sort_keys=True))
