"""`ckan odkn` Click administration commands (`doctor`, `materialize`, `reconcile-static`, `gc`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import click

from ckanext.odkn.adapters.registry import StandardAdapterRegistry
from ckanext.odkn.config import load_odkn_config, load_public_keys
from ckanext.odkn.jobs.signer_worker import (
    PURGE_QUEUE,
    SIGNER_QUEUE,
    materialize_dataset_for_pkg,
)
from ckanext.odkn.sdk import get_sdk_info, load_ed25519_private_key
from ckanext.odkn.storage.filestore import SliceStore
from ckanext.odkn.storage.generation import (
    FileGenerationCounter,
    GenerationCounterPort,
    PostgresGenerationCounter,
)
from ckanext.odkn.storage.static_publisher import (
    gc_static_releases,
    reconcile_static_clear,
)


def _check_plugin_order(plugins_list: list[str]) -> list[str]:
    issues: list[str] = []
    if "odkn" not in plugins_list:
        issues.append("Plugin 'odkn' is not enabled in ckan.plugins")
        return issues

    if "dcat" in plugins_list and "scheming_datasets" in plugins_list:
        if plugins_list.index("dcat") > plugins_list.index("scheming_datasets"):
            issues.append(
                "Invalid ckan.plugins order: 'dcat' must appear before 'scheming_datasets'"
            )
    odkn_idx = plugins_list.index("odkn")
    for core_dep in (
        "datastore",
        "duckdb_datastore",
        "xloader",
        "datapusher",
        "dcat",
        "scheming_datasets",
    ):
        if core_dep in plugins_list and plugins_list.index(core_dep) > odkn_idx:
            issues.append(
                f"Invalid ckan.plugins order: '{core_dep}' should appear before 'odkn' so @chained_action hooks wrap cleanly"
            )
    return issues


def _get_configured_plugins_list() -> list[str]:
    try:
        import ckan.plugins.toolkit as tk

        raw = tk.config.get("ckan.plugins") or ""
        if isinstance(raw, list):
            return [str(x) for x in raw]
        return [tok.strip() for tok in str(raw).split() if tok.strip()]
    except Exception:
        return []


def _make_cli_counter(engine: Any, storage_dir: Path) -> GenerationCounterPort:
    if engine is not None:
        return PostgresGenerationCounter(engine)
    return FileGenerationCounter(storage_dir / "state" / "generation.counter")


@click.group(name="odkn")
def odkn_cli() -> None:
    """Open Data Knowledge Network (ODKN v0.3) administration commands."""


def _mirrored_package_ids_subquery(model: Any) -> Any:
    from ckanext.odkn.domain.provenance import ORIGIN_MODE_MIRRORED

    return (
        model.Session.query(model.PackageExtra.package_id)
        .filter(model.PackageExtra.key == "odkn_origin_mode")
        .filter(model.PackageExtra.value == ORIGIN_MODE_MIRRORED)
        .filter(model.PackageExtra.state == "active")
    )


def create_warm_odkn_worker(queues: list[Any]) -> Any:
    """Build a non-forking RQ SimpleWorker that cleans up CKAN SQLAlchemy sessions per job."""
    import ckan.model as model
    import rq  # type: ignore[import-not-found]

    class _WarmODKNWorker(rq.SimpleWorker):  # type: ignore[misc]
        def perform_job(self, job: Any, queue: Any) -> Any:
            try:
                model.Session.remove()
                return super().perform_job(job, queue)
            finally:
                model.Session.remove()

    return _WarmODKNWorker(queues, connection=queues[0].connection)


@odkn_cli.command(name="doctor")
@click.option(
    "--role",
    type=click.Choice(["web", "worker", "ingest"]),
    default="web",
    show_default=True,
    help="Container role (`web` / `ingest` expect zero private keys; `worker` verifies 0400 signing key).",
)
@click.option("--skip-pip-check", is_flag=True, default=False, help="Skip `pip check` subprocess.")
def doctor_cmd(role: str, skip_pip_check: bool) -> None:
    """Validate ODKN SDK version, plugin load order, FileStore permissions, and keys."""
    cfg = load_odkn_config()
    sdk_info = get_sdk_info()
    reg = StandardAdapterRegistry()
    errors: list[str] = []

    plugins_list = _get_configured_plugins_list()
    errors.extend(_check_plugin_order(plugins_list))

    if not skip_pip_check:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "check"],
            capture_output=True,
            text=True,
            check=False,
        )
        # Only fail if pip is installed and reports broken requirements
        if proc.returncode != 0 and "No module named pip" not in proc.stderr:
            errors.append(f"pip check failed: {(proc.stdout or proc.stderr).strip()}")

    if role == "ingest":
        try:
            from ckanext.odkn.ingest.cli import run_ingest_doctor

            ingest_report = run_ingest_doctor(
                odkn_cfg=cfg,
                plugins_list=plugins_list,
                base_errors=errors,
                sdk_info=sdk_info,
            )
        except Exception as exc:
            ingest_report = {
                "role": "ingest",
                "status": "failed",
                "odkn_sdk_version": sdk_info["odkn_sdk_version"],
                "schema_version": sdk_info["schema_version"],
                "configured_plugins": plugins_list,
                "errors": [*errors, f"Ingest doctor unavailable: {exc}"],
            }
        click.echo(json.dumps(ingest_report, indent=2, sort_keys=True))
        if ingest_report.get("errors"):
            sys.exit(1)
        return

    # Public keys check
    pub_keys = []
    try:
        pub_keys = load_public_keys(cfg)
        if not pub_keys:
            errors.append(
                f"No public keys loaded from ckanext.odkn.public_keys_json={cfg.public_keys_json!r}"
            )
    except Exception as exc:
        errors.append(f"Failed to load public_keys_json: {exc}")

    # Storage directory checks
    if role == "web":
        if cfg.signing_key_path and Path(cfg.signing_key_path).exists():
            errors.append(
                f"Security violation: signing private key {cfg.signing_key_path} must NOT be mounted in --role=web"
            )
    else:
        for writable_dir in (cfg.storage_dir, cfg.static_clear_dir):
            try:
                writable_dir.mkdir(parents=True, exist_ok=True)
                probe = writable_dir / f".doctor-probe-{os.getpid()}"
                probe.write_bytes(b"ok")
                probe.unlink()
            except Exception as exc:
                errors.append(f"Directory {writable_dir} is not writable: {exc}")

        if not cfg.signing_key_path:
            errors.append("ckanext.odkn.signing_key_path is required for --role=worker")
        else:
            try:
                _, priv_kid = load_ed25519_private_key(
                    cfg.signing_key_path, enforce_mode_0400=True
                )
                pub_kids = {k.kid for k in pub_keys}
                if pub_kids and priv_kid not in pub_kids:
                    errors.append(
                        f"Worker signing key {priv_kid} is absent from public_keys_json ({sorted(pub_kids)})"
                    )
            except Exception as exc:
                errors.append(f"Signing key check failed: {exc}")

    report = {
        "role": role,
        "status": "ok" if not errors else "failed",
        "odkn_sdk_version": sdk_info["odkn_sdk_version"],
        "schema_version": sdk_info["schema_version"],
        "configured_plugins": plugins_list,
        "active_standards": reg.active_standard_ids(),
        "public_kids": [k.kid for k in pub_keys],
        "errors": errors,
    }
    click.echo(json.dumps(report, indent=2, sort_keys=True))
    if errors:
        sys.exit(1)


@odkn_cli.command(name="materialize")
@click.option("--all", "materialize_all", is_flag=True, default=False, help="Materialize all active datasets.")
@click.option("--dataset", "dataset_id", default="", help="Materialize a single dataset ID or slug.")
def materialize_cmd(materialize_all: bool, dataset_id: str) -> None:
    """Synchronously synthesize and sign ODKN dataset slices (must run in worker environment)."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    if not materialize_all and not dataset_id:
        raise click.UsageError("Specify either --all or --dataset <id>")

    cfg = load_odkn_config()
    counter = _make_cli_counter(model.meta.engine, cfg.storage_dir)
    store = SliceStore(cfg.storage_dir)
    store.write_root_templates(
        key_path=cfg.signing_key_path,
        generation=counter.next_generation(),
        title=cfg.site_title,
        description=cfg.site_description,
        base_uri=cfg.base_uri,
        portal_prefix=cfg.portal_prefix,
        did=cfg.did,
    )

    target_ids: list[str] = []
    if dataset_id:
        target_ids = [dataset_id]
    else:
        mirrored_subq = _mirrored_package_ids_subquery(model)
        rows = (
            model.Session.query(model.Package.id)
            .filter(model.Package.state == "active")
            .filter(model.Package.type == "dataset")
            .filter(~model.Package.id.in_(mirrored_subq))
            .all()
        )
        target_ids = [str(r[0]) for r in rows]

    results: list[dict[str, Any]] = []
    for tid in target_ids:
        pkg_dict = tk.get_action("package_show")({"ignore_auth": True}, {"id": tid})
        res = materialize_dataset_for_pkg(dict(pkg_dict), cfg=cfg, counter=counter)
        results.append(res)
    click.echo(json.dumps({"count": len(results), "results": results}, indent=2, sort_keys=True))


@odkn_cli.command(name="reconcile-static")
def reconcile_static_cmd() -> None:
    """Reconcile static `TLP:CLEAR` directory against PostgreSQL active public datasets."""
    import ckan.model as model

    cfg = load_odkn_config()
    counter = _make_cli_counter(model.meta.engine, cfg.storage_dir)
    store = SliceStore(cfg.storage_dir)
    mirrored_subq = _mirrored_package_ids_subquery(model)
    rows = (
        model.Session.query(model.Package.id)
        .filter(model.Package.state == "active")
        .filter(model.Package.private.is_(False))
        .filter(model.Package.type == "dataset")
        .filter(~model.Package.id.in_(mirrored_subq))
        .all()
    )
    expected_ids = [str(r[0]) for r in rows]
    summary = reconcile_static_clear(
        static_dir=cfg.static_clear_dir,
        slice_store=store,
        expected_clear_ids=expected_ids,
        key_path=cfg.signing_key_path,
        generation_fn=counter,
        title=cfg.site_title,
        description=cfg.site_description,
        base_uri=cfg.base_uri,
        portal_prefix=cfg.portal_prefix,
        did=cfg.did,
    )
    click.echo(json.dumps(summary, indent=2, sort_keys=True))


@odkn_cli.command(name="gc")
@click.option("--keep-generations", type=int, default=3, show_default=True)
def gc_cmd(keep_generations: int) -> None:
    """Prune superseded dataset slices and static TLP:CLEAR snapshots."""
    cfg = load_odkn_config()
    store = SliceStore(cfg.storage_dir)
    slice_stats = store.gc_storage(keep_generations=keep_generations)
    static_pruned = gc_static_releases(cfg.static_clear_dir, keep_generations=keep_generations)
    click.echo(
        json.dumps(
            {
                **slice_stats,
                "pruned_static_releases": static_pruned,
            },
            indent=2,
            sort_keys=True,
        )
    )


@odkn_cli.command(name="worker")
@click.option("--burst", is_flag=True, default=False, help="Process pending jobs and exit.")
@click.option(
    "--extra-queue",
    "extra_queues",
    multiple=True,
    help="Additional lower-priority CKAN RQ queue names (e.g. xloader) to service in-process.",
)
def worker_cmd(burst: bool, extra_queues: tuple[str, ...]) -> None:
    """Run warm non-forking RQ SimpleWorker on `odkn_purge` (priority) and `odkn_signer`."""
    from ckan.lib.jobs import get_queue

    try:
        from ckanext.dcat.processors import RDFSerializer  # type: ignore[import-not-found]

        RDFSerializer()
    except Exception:
        pass

    queues = [get_queue(PURGE_QUEUE), get_queue(SIGNER_QUEUE)]
    for eq in extra_queues:
        if eq.strip():
            queues.append(get_queue(eq.strip()))

    worker = create_warm_odkn_worker(queues)
    worker.work(burst=burst)


def get_commands() -> list[Any]:
    return [odkn_cli]
