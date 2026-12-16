"""Isolated RQ queue (`odkn_ingest`), private-key disk guard, and `tick_due_sources()`."""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Any

from ckanext.odkn.config import ODKNConfig, load_odkn_config
from ckanext.odkn.ingest.config import ODKNIngestConfig, load_ingest_config
from ckanext.odkn.ingest.domain.rules import validate_schedule
from ckanext.odkn.ingest.model.tables import ODKNIngestRun, ODKNIngestSource
from ckanext.odkn.ingest.services.sync_engine import (
    LeaseConflictError,
    acquire_run_lease,
    expire_stale_leases,
    run_approve_prune,
    run_refresh_index,
    run_sync_source,
)
from ckanext.odkn.logging_utils import get_logger, log_event

log = get_logger("ingest.jobs.worker")

INGEST_QUEUE = "odkn_ingest"
SECRETS_DIR_PATH = Path("/run/odkn-secrets")


def assert_no_private_key_file_on_disk(odkn_cfg: ODKNConfig | None = None) -> None:
    """Fail-closed startup guard aligned with `cli.py:doctor_cmd` ensuring no private key is mounted.

    Checks `signing_key_path` (if pointing to a regular file) and inspects `/run/odkn-secrets/`
    for any regular files (ignoring an empty directory pre-created by `Dockerfile`).
    """
    cfg = odkn_cfg or load_odkn_config()
    if cfg.signing_key_path:
        key_p = Path(cfg.signing_key_path)
        if key_p.is_file():
            raise RuntimeError(
                f"Security violation: signing private key {key_p} must NOT be mounted in odkn-ingest-worker"
            )
    if SECRETS_DIR_PATH.is_dir():
        try:
            regular_files = [p for p in SECRETS_DIR_PATH.iterdir() if p.is_file()]
        except OSError:
            regular_files = []
        if regular_files:
            names = ", ".join(sorted(p.name for p in regular_files))
            raise RuntimeError(
                f"Security violation: /run/odkn-secrets/ contains key material ({names}) in odkn-ingest-worker"
            )


def _redis_last_tick_key() -> str:
    site_id = "default"
    try:
        import ckan.plugins.toolkit as tk

        site_id = str(tk.config.get("ckan.site_id") or "default").strip() or "default"
    except Exception:
        pass
    return f"{site_id}:odkn_ingest:last_tick_at"


def record_last_tick_at(ts: dt.datetime | None = None) -> str:
    """Store RFC3339 UTC timestamp in Redis `<ckan.site_id>:odkn_ingest:last_tick_at`."""
    stamp = (ts or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        from ckan.lib.redis import connect_to_redis

        redis_conn = connect_to_redis()
        redis_conn.set(_redis_last_tick_key(), stamp)
    except Exception:
        pass
    return stamp


def read_last_tick_at() -> str | None:
    """Read `<ckan.site_id>:odkn_ingest:last_tick_at` from Redis (returns None if unset/unavailable)."""
    try:
        from ckan.lib.redis import connect_to_redis

        redis_conn = connect_to_redis()
        val = redis_conn.get(_redis_last_tick_key())
        if isinstance(val, bytes):
            return val.decode("utf-8")
        return str(val) if val else None
    except Exception:
        return None


def refresh_index_job(run_id: str) -> dict[str, Any]:
    """RQ job entrypoint for `refresh_index`."""
    import ckan.model as model

    assert_no_private_key_file_on_disk()
    return run_refresh_index(model.Session, run_id)


def sync_source_job(run_id: str) -> dict[str, Any]:
    """RQ job entrypoint for `sync`."""
    import ckan.model as model

    assert_no_private_key_file_on_disk()
    return run_sync_source(model.Session, run_id)


def approve_prune_job(run_id: str) -> dict[str, Any]:
    """RQ job entrypoint for `approve_prune`."""
    import ckan.model as model

    assert_no_private_key_file_on_disk()
    return run_approve_prune(model.Session, run_id)


def enqueue_ingest_run(
    session: Any,
    run: ODKNIngestRun,
    *,
    cfg: ODKNIngestConfig | None = None,
) -> dict[str, Any]:
    """Dispatch an acquired `ODKNIngestRun` inline (`sync_inline_jobs=True`) or onto RQ `odkn_ingest`."""
    resolved_cfg = cfg or load_ingest_config()
    job_map = {
        "refresh_index": refresh_index_job,
        "sync": sync_source_job,
        "approve_prune": approve_prune_job,
    }
    job_fn = job_map.get(str(run.run_kind))
    if job_fn is None:
        raise ValueError(f"Unsupported ingest run_kind={run.run_kind!r}")

    if resolved_cfg.sync_inline_jobs:
        if run.run_kind == "refresh_index":
            return run_refresh_index(session, str(run.id), cfg=resolved_cfg)
        if run.run_kind == "sync":
            return run_sync_source(session, str(run.id), cfg=resolved_cfg)
        return run_approve_prune(session, str(run.id), cfg=resolved_cfg)

    try:
        import ckan.plugins.toolkit as tk

        tk.enqueue_job(
            job_fn,
            args=[str(run.id)],
            queue=INGEST_QUEUE,
            rq_kwargs={"timeout": resolved_cfg.job_timeout_s},
            title=f"odkn_ingest:{run.run_kind}:{run.id}",
        )
        return {"run_id": str(run.id), "status": "queued", "queue": INGEST_QUEUE}
    except Exception as exc:
        run.status = "failed"
        run.finished_at = dt.datetime.now(dt.UTC)
        run.errors_json = [{"code": "ENQUEUE_ERROR", "message": str(exc)[:500]}]
        session.add(run)
        session.commit()
        raise


def tick_due_sources(
    session: Any | None = None,
    *,
    cfg: ODKNIngestConfig | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Expire stale leases, enqueue due scheduled sources, advance `next_run_at`, and update Redis."""
    resolved_cfg = cfg or load_ingest_config()
    ts = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)

    if session is None:
        import ckan.model as model

        session = model.Session

    expired_count = expire_stale_leases(session, now=ts)
    session.commit()

    due_sources = (
        session.query(ODKNIngestSource)
        .filter(ODKNIngestSource.enabled.is_(True))
        .filter(ODKNIngestSource.schedule_preset != "manual")
        .all()
    )

    enqueued: list[dict[str, str]] = []
    skipped_locked: list[str] = []
    for src in due_sources:
        if src.next_run_at is not None:
            next_at = (
                src.next_run_at.replace(tzinfo=dt.UTC)
                if src.next_run_at.tzinfo is None
                else src.next_run_at.astimezone(dt.UTC)
            )
            if next_at > ts:
                continue

        interval_mins = validate_schedule(
            str(src.schedule_preset),
            src.poll_interval_minutes,
            min_poll_minutes=resolved_cfg.min_poll_minutes,
        )
        try:
            run = acquire_run_lease(
                session,
                src,
                run_kind="sync",
                trigger="tick",
                cfg=resolved_cfg,
                now=ts,
            )
        except LeaseConflictError:
            skipped_locked.append(str(src.slug))
            continue

        if interval_mins is not None:
            src.next_run_at = ts + dt.timedelta(minutes=interval_mins)
            session.add(src)
            session.commit()

        enqueue_ingest_run(session, run, cfg=resolved_cfg)
        enqueued.append({"source": str(src.slug), "run_id": str(run.id)})

    tick_stamp = record_last_tick_at(ts)
    log_event(
        log,
        logging.INFO,
        "odkn_ingest_tick_completed",
        outcome="ok",
        expired_leases=expired_count,
        enqueued_count=len(enqueued),
        skipped_locked=len(skipped_locked),
    )
    return {
        "last_tick_at": tick_stamp,
        "expired_leases": expired_count,
        "enqueued": enqueued,
        "skipped_locked": skipped_locked,
    }
