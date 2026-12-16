"""Typed runtime configuration loader for `ckanext.odkn.ingest.*`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ckanext.odkn.config import load_odkn_config


@dataclass(frozen=True)
class ODKNIngestConfig:
    """Immutable configuration for the opt-in `odkn_ingest` plugin."""

    allow_insecure_http: bool = False
    max_sources: int = 25
    max_items_per_source: int = 500
    max_portal_items: int = 2000
    min_poll_minutes: int = 5
    http_connect_timeout_s: float = 10.0
    http_read_timeout_s: float = 20.0
    queue_wait_timeout_s: int = 300
    job_timeout_s: int = 300
    sync_inline_jobs: bool = False
    max_index_bytes: int = 16_777_216  # 16 MiB
    max_pack_bytes: int = 4_194_304  # 4 MiB
    max_zip_indexed_entries: int = 200
    churn_threshold_default: float = 0.25
    consecutive_transport_error_limit: int = 5
    max_contract_bytes: int = 4_194_304  # Inherited from ckanext.odkn.max_contract_bytes
    mirror_data_mode: str = "auto"  # "auto" | "local_copy" | "pointer_only"
    max_resource_bytes: int = 26_214_400  # 25 MiB per mirrored data distribution


def _as_bool(raw: Any, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("true", "1", "yes", "on")


def _as_int(raw: Any, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
    try:
        val = int(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        val = default
    if val < minimum:
        val = minimum
    if maximum is not None and val > maximum:
        val = maximum
    return val


def _as_float(
    raw: Any,
    default: float,
    *,
    minimum: float = 0.0,
    maximum: float | None = None,
) -> float:
    try:
        val = float(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        val = default
    if val < minimum:
        val = minimum
    if maximum is not None and val > maximum:
        val = maximum
    return val


def load_ingest_config(raw_config: Mapping[str, Any] | None = None) -> ODKNIngestConfig:
    """Load `ckanext.odkn.ingest.*` from CKAN config (or mapping), reusing `max_contract_bytes`."""
    cfg_map: Mapping[str, Any]
    if raw_config is not None:
        cfg_map = raw_config
    else:
        try:
            import ckan.plugins.toolkit as tk

            cfg_map = tk.config
        except Exception:
            cfg_map = {}

    odkn_cfg = load_odkn_config(cfg_map)

    return ODKNIngestConfig(
        allow_insecure_http=_as_bool(cfg_map.get("ckanext.odkn.ingest.allow_insecure_http"), False),
        max_sources=_as_int(cfg_map.get("ckanext.odkn.ingest.max_sources"), 25, minimum=1, maximum=500),
        max_items_per_source=_as_int(
            cfg_map.get("ckanext.odkn.ingest.max_items_per_source"), 500, minimum=1, maximum=500
        ),
        max_portal_items=_as_int(
            cfg_map.get("ckanext.odkn.ingest.max_portal_items"), 2000, minimum=1, maximum=100_000
        ),
        min_poll_minutes=_as_int(
            cfg_map.get("ckanext.odkn.ingest.min_poll_minutes"), 5, minimum=5, maximum=10_080
        ),
        http_connect_timeout_s=_as_float(
            cfg_map.get("ckanext.odkn.ingest.http_connect_timeout_s"), 10.0, minimum=1.0, maximum=30.0
        ),
        http_read_timeout_s=_as_float(
            cfg_map.get("ckanext.odkn.ingest.http_read_timeout_s"), 20.0, minimum=1.0, maximum=30.0
        ),
        queue_wait_timeout_s=_as_int(
            cfg_map.get("ckanext.odkn.ingest.queue_wait_timeout_s"), 300, minimum=30, maximum=3600
        ),
        job_timeout_s=_as_int(
            cfg_map.get("ckanext.odkn.ingest.job_timeout_s"), 300, minimum=30, maximum=900
        ),
        sync_inline_jobs=_as_bool(cfg_map.get("ckanext.odkn.ingest.sync_inline_jobs"), False),
        max_index_bytes=_as_int(
            cfg_map.get("ckanext.odkn.ingest.max_index_bytes"), 16_777_216, minimum=65_536, maximum=67_108_864
        ),
        max_pack_bytes=_as_int(
            cfg_map.get("ckanext.odkn.ingest.max_pack_bytes"), 4_194_304, minimum=65_536, maximum=16_777_216
        ),
        max_zip_indexed_entries=_as_int(
            cfg_map.get("ckanext.odkn.ingest.max_zip_indexed_entries"), 200, minimum=1, maximum=500
        ),
        churn_threshold_default=_as_float(
            cfg_map.get("ckanext.odkn.ingest.churn_threshold_default"), 0.25, minimum=0.05, maximum=1.0
        ),
        consecutive_transport_error_limit=_as_int(
            cfg_map.get("ckanext.odkn.ingest.consecutive_transport_error_limit"), 5, minimum=1, maximum=50
        ),
        max_contract_bytes=odkn_cfg.max_contract_bytes,
        mirror_data_mode=(
            str(cfg_map.get("ckanext.odkn.ingest.mirror_data_mode") or "auto").strip().lower()
            if str(cfg_map.get("ckanext.odkn.ingest.mirror_data_mode") or "auto").strip().lower()
            in ("auto", "local_copy", "pointer_only")
            else "auto"
        ),
        max_resource_bytes=_as_int(
            cfg_map.get("ckanext.odkn.ingest.max_resource_bytes"),
            26_214_400,
            minimum=65_536,
            maximum=104_857_600,
        ),
    )
