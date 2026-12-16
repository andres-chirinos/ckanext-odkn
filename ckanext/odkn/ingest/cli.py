"""Click CLI subgroup `ckan odkn ingest ...` and `run_ingest_doctor()` diagnostics."""

from __future__ import annotations

import datetime as dt
import json
import signal
import sys
import time
from typing import Any

import click
from sqlalchemy import desc, inspect

from ckanext.odkn.cli import create_warm_odkn_worker
from ckanext.odkn.config import ODKNConfig
from ckanext.odkn.ingest.config import load_ingest_config
from ckanext.odkn.ingest.jobs.worker import (
    INGEST_QUEUE,
    assert_no_private_key_file_on_disk,
    read_last_tick_at,
    tick_due_sources,
)
from ckanext.odkn.ingest.model.tables import (
    ODKNIngestItem,
    ODKNIngestRun,
    ODKNIngestSource,
)


def _sysadmin_ctx() -> dict[str, Any]:
    return {"ignore_auth": True, "user": "cli-sysadmin"}


def run_ingest_doctor(
    *,
    odkn_cfg: ODKNConfig,
    plugins_list: list[str],
    base_errors: list[str],
    sdk_info: dict[str, str],
) -> dict[str, Any]:
    """Validate `odkn_ingest` plugin load order, Alembic tables, zero private keys, Redis, and key expiry."""
    errors = list(base_errors)
    warnings: list[str] = []

    if "odkn_ingest" not in plugins_list:
        errors.append("Plugin 'odkn_ingest' is not enabled in ckan.plugins")
    else:
        idx_ingest = plugins_list.index("odkn_ingest")
        if "odkn" not in plugins_list or plugins_list.index("odkn") > idx_ingest:
            errors.append("Plugin order violation: 'odkn' must precede 'odkn_ingest' in ckan.plugins")
        for loader_plugin in ("xloader", "datapusher"):
            if loader_plugin in plugins_list and plugins_list.index(loader_plugin) > idx_ingest:
                errors.append(
                    f"Plugin order violation: '{loader_plugin}' must precede 'odkn_ingest' in ckan.plugins"
                )

    try:
        assert_no_private_key_file_on_disk(odkn_cfg)
    except RuntimeError as exc:
        errors.append(str(exc))

    tables_ok = False
    expiring_keys: list[dict[str, str]] = []
    try:
        import ckan.model as model

        inspector = inspect(model.meta.engine)
        required = {"odkn_ingest_source", "odkn_ingest_item", "odkn_ingest_run"}
        present = set(inspector.get_table_names())
        missing = sorted(required - present)
        if missing:
            errors.append(
                f"Missing odkn_ingest tables ({', '.join(missing)}); run `ckan db upgrade -p odkn_ingest`"
            )
        else:
            tables_ok = True
            now = dt.datetime.now(dt.UTC)
            for src in model.Session.query(ODKNIngestSource).all():
                for key_entry in src.trusted_pubkeys_json or []:
                    if not isinstance(key_entry, dict):
                        continue
                    raw_na = str(key_entry.get("not_after") or "").strip()
                    if not raw_na:
                        continue
                    try:
                        parsed = dt.datetime.fromisoformat(raw_na.replace("Z", "+00:00"))
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=dt.UTC)
                        if parsed <= now:
                            warnings.append(
                                f"Source {src.slug}: trusted key {key_entry.get('kid')} expired at {raw_na}"
                            )
                            expiring_keys.append(
                                {"source": str(src.slug), "kid": str(key_entry.get("kid") or ""), "not_after": raw_na}
                            )
                    except ValueError:
                        warnings.append(
                            f"Source {src.slug}: malformed not_after {raw_na!r} on key {key_entry.get('kid')}"
                        )
    except Exception as exc:
        errors.append(f"Database/Alembic check failed: {exc}")

    queue_depth: int | None = None
    last_tick_at: str | None = None
    try:
        from ckan.lib.jobs import get_queue

        q = get_queue(INGEST_QUEUE)
        queue_depth = int(len(q))
        last_tick_at = read_last_tick_at()
    except Exception as exc:
        errors.append(f"Redis/RQ queue '{INGEST_QUEUE}' check failed: {exc}")

    ingest_cfg = load_ingest_config()
    return {
        "role": "ingest",
        "status": "ok" if not errors else "failed",
        "odkn_sdk_version": sdk_info["odkn_sdk_version"],
        "schema_version": sdk_info["schema_version"],
        "configured_plugins": plugins_list,
        "tables_ready": tables_ok,
        "ingest_queue": INGEST_QUEUE,
        "ingest_queue_depth": queue_depth,
        "last_tick_at": last_tick_at,
        "allow_insecure_http": ingest_cfg.allow_insecure_http,
        "expiring_or_expired_keys": expiring_keys,
        "warnings": warnings,
        "errors": errors,
    }


@click.group(name="ingest")
def ingest_cli() -> None:
    """Selective ODKN-to-CKAN mirroring and forking (`odkn_ingest`) commands."""


@ingest_cli.command(name="worker")
@click.option("--burst", is_flag=True, default=False, help="Process pending jobs and exit.")
def ingest_worker_cmd(burst: bool) -> None:
    """Run warm non-forking RQ SimpleWorker on the isolated `odkn_ingest` queue (zero private keys)."""
    from ckan.lib.jobs import get_queue

    assert_no_private_key_file_on_disk()
    queues = [get_queue(INGEST_QUEUE)]
    worker = create_warm_odkn_worker(queues)
    worker.work(burst=burst)


@ingest_cli.command(name="tick")
@click.option(
    "--loop-seconds",
    type=int,
    default=0,
    show_default=True,
    help="If > 0, loop persistently every N seconds with graceful SIGTERM handling.",
)
def ingest_tick_cmd(loop_seconds: int) -> None:
    """Expire stale leases and enqueue due scheduled ODKN ingest sources."""
    if loop_seconds <= 0:
        result = tick_due_sources()
        click.echo(json.dumps(result, indent=2, sort_keys=True))
        return

    stop_requested = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    while not stop_requested:
        result = tick_due_sources()
        click.echo(json.dumps(result, sort_keys=True))
        sys.stdout.flush()
        slept = 0
        while slept < loop_seconds and not stop_requested:
            time.sleep(1)
            slept += 1


@ingest_cli.command(name="refresh-index")
@click.argument("slug")
def ingest_refresh_index_cmd(slug: str) -> None:
    """Fetch and verify the catalog manifest and NDJSON tables for SOURCE `slug`."""
    import ckan.plugins.toolkit as tk

    res = tk.get_action("odkn_ingest_source_refresh_index")(
        _sysadmin_ctx(), {"slug": slug, "trigger": "cli"}
    )
    click.echo(json.dumps(res, indent=2, sort_keys=True))


@ingest_cli.command(name="preview")
@click.argument("slug")
@click.option("--limit", "limit_count", type=int, default=None, help="Override preview limit_count.")
def ingest_preview_cmd(slug: str, limit_count: int | None) -> None:
    """Preview selected datasets from the stored PostgreSQL index snapshot (0 HTTP)."""
    import ckan.plugins.toolkit as tk

    payload: dict[str, Any] = {"slug": slug}
    if limit_count is not None:
        payload["limit_count"] = limit_count
    res = tk.get_action("odkn_ingest_source_preview")(_sysadmin_ctx(), payload)
    click.echo(json.dumps(res, indent=2, sort_keys=True))


@ingest_cli.command(name="sync")
@click.argument("slug")
@click.option("--dry-run", is_flag=True, default=False, help="Plan sync without writing CKAN packages.")
def ingest_sync_cmd(slug: str, dry_run: bool) -> None:
    """Trigger a selective mirror sync for SOURCE `slug`."""
    import ckan.plugins.toolkit as tk

    res = tk.get_action("odkn_ingest_source_sync")(
        _sysadmin_ctx(), {"slug": slug, "dry_run": dry_run, "trigger": "cli"}
    )
    click.echo(json.dumps(res, indent=2, sort_keys=True))


@ingest_cli.command(name="fork")
@click.argument("package_id")
@click.option("--standard", default="", help="Optional transformation standard (e.g. dbt/1.8).")
@click.option("--engine", default="", help="Optional execution engine (e.g. duckdb).")
@click.option("--job", default="", help="Optional pipeline job identifier.")
@click.option("--repository", default="", help="Optional source repository URL.")
def ingest_fork_cmd(
    package_id: str,
    standard: str,
    engine: str,
    job: str,
    repository: str,
) -> None:
    """Fork a `tracked` mirrored dataset into an independently editable & signable `forked` dataset."""
    import ckan.plugins.toolkit as tk

    process = {
        k: v
        for k, v in (
            ("standard", standard),
            ("engine", engine),
            ("job", job),
            ("repository", repository),
        )
        if v.strip()
    }
    res = tk.get_action("odkn_ingest_item_fork")(
        _sysadmin_ctx(), {"package_id": package_id, "process": process}
    )
    click.echo(json.dumps(res, indent=2, sort_keys=True))


@ingest_cli.command(name="status")
@click.argument("slug", required=False, default="")
def ingest_status_cmd(slug: str) -> None:
    """Print summary status of all ingest sources (or a single source `slug`)."""
    import ckan.plugins.toolkit as tk

    if slug:
        src = tk.get_action("odkn_ingest_source_show")(_sysadmin_ctx(), {"slug": slug})
        runs = tk.get_action("odkn_ingest_run_list")(
            _sysadmin_ctx(), {"source_id": src["id"], "limit": 10}
        )
        out: Any = {"source": src, "recent_runs": runs, "last_tick_at": read_last_tick_at()}
    else:
        sources = tk.get_action("odkn_ingest_source_list")(_sysadmin_ctx(), {})
        out = {"sources": sources, "last_tick_at": read_last_tick_at()}
    click.echo(json.dumps(out, indent=2, sort_keys=True))


@ingest_cli.command(name="purge-catalog")
@click.argument("slug")
@click.option("--yes", is_flag=True, default=False, help="Confirm purging tracked datasets (forks preserved).")
def ingest_purge_catalog_cmd(slug: str, yes: bool) -> None:
    """Purge all `tracked` datasets of `slug` while preserving `forked` packages intact."""
    import ckan.plugins.toolkit as tk

    if not yes:
        raise click.UsageError("Pass --yes to confirm purging tracked datasets for this source")
    res = tk.get_action("odkn_ingest_source_delete")(_sysadmin_ctx(), {"slug": slug, "purge": True})
    click.echo(json.dumps(res, indent=2, sort_keys=True))


@ingest_cli.command(name="gc")
@click.option("--keep-runs", type=int, default=50, show_default=True, help="Runs to retain per source.")
def ingest_gc_cmd(keep_runs: int) -> None:
    """Prune old terminal `odkn_ingest_run` audit rows keeping the newest `--keep-runs` per source."""
    import ckan.model as model

    keep = max(1, int(keep_runs))
    deleted = 0
    for src in model.Session.query(ODKNIngestSource).all():
        runs = (
            model.Session.query(ODKNIngestRun)
            .filter(ODKNIngestRun.source_id == src.id)
            .filter(~ODKNIngestRun.status.in_(("queued", "running")))
            .order_by(desc(ODKNIngestRun.created_at))
            .all()
        )
        for stale in runs[keep:]:
            model.Session.delete(stale)
            deleted += 1
    model.Session.commit()
    orphan_items = (
        model.Session.query(ODKNIngestItem)
        .filter(ODKNIngestItem.source_id.is_(None))
        .filter(ODKNIngestItem.sync_mode == "forked")
        .count()
    )
    click.echo(
        json.dumps(
            {"deleted_runs": deleted, "preserved_orphan_forks": orphan_items},
            indent=2,
            sort_keys=True,
        )
    )
