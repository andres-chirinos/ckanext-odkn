"""Stateless HTTP mirror sync engine (`odkn-ckan-mirror`, zero `ckan` imports)."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from ckanext.odkn.domain.contract import render_subdir_index_markdown
from ckanext.odkn.sdk import (
    ContractField,
    Severity,
    TLPLevel,
    extract_concept_contract_fields_from_bundle,
    profile_cached_csvs,
    sha256_bytes,
    tlp_rank,
    validate_bundle_dir,
    write_localpubkey_trust_config,
)
from ckanext.odkn.storage.filestore import (
    atomic_symlink_swap,
    atomic_write_bytes,
    extract_safe_tar_gz,
    is_managed_upload_resource,
)
from ckanext.odkn.storage.generation import FileGenerationCounter


class MirrorSyncError(RuntimeError):
    """Raised when mirror synchronization or cryptographic verification fails."""


@dataclass(frozen=True)
class MirrorSyncConfig:
    """Parameters governing one `odkn-ckan-mirror sync` execution."""

    ckan_url: str
    out_dir: Path
    api_token: str = ""
    trusted_pubkeys: tuple[str, ...] = ()
    trust_config_path: Path | None = None
    include_data: bool = False
    max_file_bytes: int = 104_857_600
    allow_insecure_http: bool = False
    timeout_seconds: float = 30.0


def _validate_ckan_url(url: str, *, allow_insecure_http: bool) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme == "https":
        return url.strip().rstrip("/")
    if parsed.scheme == "http" and allow_insecure_http:
        return url.strip().rstrip("/")
    raise MirrorSyncError(
        f"Refusing insecure URL {url!r}; HTTPS is required unless --allow-insecure-http is passed"
    )


def _is_same_origin(target_url: str, base_url: str) -> bool:
    tp = urlparse(target_url)
    bp = urlparse(base_url)
    if not tp.scheme:
        return True
    return tp.scheme == bp.scheme and tp.netloc == bp.netloc


def _check_sdk_status(status_doc: dict[str, Any]) -> None:
    schema_ver = str(status_doc.get("schema_version") or "")
    if schema_ver != "0.3":
        raise MirrorSyncError(
            f"Incompatible server schema_version={schema_ver!r}; expected '0.3'"
        )
    sdk_ver = str(status_doc.get("odkn_sdk_version") or "")
    parts = sdk_ver.split(".")
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise MirrorSyncError(f"Invalid server odkn_sdk_version={sdk_ver!r}")
    if (int(parts[0]), int(parts[1])) < (0, 5):
        raise MirrorSyncError(
            f"Server odkn_sdk_version={sdk_ver!r} is older than required >=0.5.0"
        )


def _extract_concept_contract_fields(bundle_root: Path, concept_id: str) -> list[ContractField]:
    """Extract ContractFields from a materialized dataset slice for CSV profiling."""
    return extract_concept_contract_fields_from_bundle(bundle_root, concept_id)


def run_mirror_sync(
    cfg: MirrorSyncConfig,
    *,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Execute full 6-step incremental mirror sync with offline DSSE + crosswalk verification."""
    run_id = str(uuid.uuid4())
    out_root = cfg.out_dir
    out_root.mkdir(parents=True, exist_ok=True)
    status_file = out_root / "mirror-status.json"
    state_dir = out_root / ".mirror_state"
    slices_cache = state_dir / "slices"
    blobs_cache = state_dir / "blobs"
    verify_state_dir = state_dir / "verify_state"
    slices_cache.mkdir(parents=True, exist_ok=True)
    blobs_cache.mkdir(parents=True, exist_ok=True)
    verify_state_dir.mkdir(parents=True, exist_ok=True)

    gen_counter = FileGenerationCounter(state_dir / "generation.counter")
    gen = gen_counter.next_generation()

    def _write_status(status: str, synced: int, pruned: int, errors: list[str]) -> dict[str, Any]:
        payload = {
            "run_id": run_id,
            "generation": gen,
            "datasets_synced": synced,
            "datasets_pruned": pruned,
            "status": status,
            "errors": errors,
        }
        atomic_write_bytes(
            status_file,
            (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )
        return payload

    try:
        base_url = _validate_ckan_url(
            cfg.ckan_url, allow_insecure_http=cfg.allow_insecure_http
        )
        http = session or requests.Session()
        headers: dict[str, str] = {"Accept": "application/json"}
        if cfg.api_token.strip():
            headers["Authorization"] = cfg.api_token.strip()

        # Step 1: Verify /odkn/v1/status & build pinned trust_providers.yaml
        st_resp = http.get(
            f"{base_url}/odkn/v1/status", headers=headers, timeout=cfg.timeout_seconds
        )
        st_resp.raise_for_status()
        _check_sdk_status(st_resp.json())

        if cfg.trust_config_path is not None:
            trust_yaml = cfg.trust_config_path
            if not trust_yaml.is_file():
                raise MirrorSyncError(f"Trust config file not found: {trust_yaml}")
        elif cfg.trusted_pubkeys:
            trust_yaml = state_dir / "trust_providers.yaml"
            write_localpubkey_trust_config(trust_yaml, cfg.trusted_pubkeys)
        else:
            raise MirrorSyncError(
                "Refusing unauthenticated TOFU: supply --trusted-pubkey ed25519:<hex> or --trust-config <path>"
            )

        # Load prior local sync manifest (`dataset_id -> item dict`)
        local_index_path = state_dir / "local_datasets.json"
        local_datasets: dict[str, dict[str, Any]] = {}
        last_since = ""
        if local_index_path.is_file():
            saved = json.loads(local_index_path.read_text(encoding="utf-8"))
            local_datasets = dict(saved.get("datasets") or {})
            last_since = str(saved.get("last_modified_watermark") or "")

        # Step 2: Incremental /odkn/v1/catalog/index crawl + authorized_ids pruning
        cursor: str | None = "0"
        changed_items: list[dict[str, Any]] = []
        authorized_ids: set[str] | None = None

        while cursor is not None:
            params: dict[str, str] = {
                "cursor": cursor,
                "limit": "100",
                "include_authorized_ids": "true" if cursor == "0" else "false",
            }
            if last_since:
                params["since"] = last_since
            idx_resp = http.get(
                f"{base_url}/odkn/v1/catalog/index",
                headers=headers,
                params=params,
                timeout=cfg.timeout_seconds,
            )
            idx_resp.raise_for_status()
            page = idx_resp.json()
            for item in page.get("items") or []:
                if isinstance(item, dict) and item.get("id"):
                    changed_items.append(item)
            if cursor == "0" and isinstance(page.get("authorized_ids"), list):
                authorized_ids = {str(x) for x in page["authorized_ids"] if x}
            nxt = page.get("next_cursor")
            cursor = str(nxt) if nxt is not None else None

        pruned_ids: set[str] = set()
        if authorized_ids is not None:
            pruned_ids = set(local_datasets.keys()) - authorized_ids
            for pid in pruned_ids:
                local_datasets.pop(pid, None)
                # Clean unused cached slice if any
        for item in changed_items:
            local_datasets[str(item["id"])] = item

        # Determine effective TLP ceiling across active mirrored datasets
        max_tlp = TLPLevel.CLEAR
        for ds_item in local_datasets.values():
            cand = TLPLevel(str(ds_item.get("effective_tlp") or "TLP:CLEAR"))
            if tlp_rank(cand.value) > tlp_rank(max_tlp.value):
                max_tlp = cand

        # Step 3: Download root bundle-template + changed dataset slices into releases/<gen>/
        releases_root = out_root / "releases"
        releases_root.mkdir(parents=True, exist_ok=True)
        stage_dir = Path(tempfile.mkdtemp(dir=releases_root, prefix=f".gen-{gen}.tmp."))

        try:
            tpl_resp = http.get(
                f"{base_url}/odkn/v1/bundle-template",
                headers=headers,
                params={"ceiling": max_tlp.value},
                timeout=cfg.timeout_seconds,
            )
            tpl_resp.raise_for_status()
            extract_safe_tar_gz(tpl_resp.content, stage_dir)

            subdir_entries: list[tuple[str, str]] = []
            csv_jobs: dict[str, list[tuple[str, Path, str | None, list[ContractField]]]] = {}

            for ds_id, ds_item in sorted(local_datasets.items()):
                expected_slice_sha = str(ds_item["slice_sha256"]).lower()
                cached_slice = slices_cache / f"{expected_slice_sha}.tar.gz"
                if not cached_slice.is_file():
                    sl_resp = http.get(
                        f"{base_url}/odkn/v1/datasets/{ds_id}/slice.tar.gz",
                        headers=headers,
                        timeout=cfg.timeout_seconds,
                    )
                    sl_resp.raise_for_status()
                    actual_sha = sha256_bytes(sl_resp.content)
                    if actual_sha != expected_slice_sha:
                        raise MirrorSyncError(
                            f"Slice SHA-256 mismatch for dataset {ds_id}: expected {expected_slice_sha}, got {actual_sha}"
                        )
                    atomic_write_bytes(cached_slice, sl_resp.content)

                extract_safe_tar_gz(cached_slice.read_bytes(), stage_dir)
                subdir_entries.append((f"{ds_id}.md", str(ds_item.get("name") or ds_id)))

                # Step 4: Optional same-origin --include-data streaming + CSV profiling
                if cfg.include_data:
                    concept_id = f"datasets/{ds_id}"
                    c_fields = _extract_concept_contract_fields(stage_dir, concept_id)
                    for r in ds_item.get("resources") or []:
                        if not isinstance(r, dict) or not is_managed_upload_resource(r):
                            continue
                        raw_dl = str(r.get("download_url") or "").strip()
                        if not raw_dl:
                            continue
                        full_dl = urljoin(base_url + "/", raw_dl)
                        if not _is_same_origin(full_dl, base_url):
                            continue
                        declared_size = r.get("size")
                        if isinstance(declared_size, int) and declared_size > cfg.max_file_bytes:
                            continue
                        expected_r_sha = (
                            str(r["sha256"]).lower()
                            if r.get("sha256") and len(str(r["sha256"])) == 64
                            else None
                        )
                        cached_blob = (
                            blobs_cache / expected_r_sha if expected_r_sha else None
                        )
                        if cached_blob is None or not cached_blob.is_file():
                            with http.get(
                                full_dl,
                                headers=headers,
                                stream=True,
                                timeout=cfg.timeout_seconds,
                            ) as dl_resp:
                                dl_resp.raise_for_status()
                                buf_chunks: list[bytes] = []
                                total = 0
                                truncated = False
                                for chunk in dl_resp.iter_content(chunk_size=65536):
                                    if not chunk:
                                        continue
                                    total += len(chunk)
                                    if total > cfg.max_file_bytes:
                                        truncated = True
                                        break
                                    buf_chunks.append(chunk)
                                if truncated:
                                    continue
                                data_bytes = b"".join(buf_chunks)
                            actual_r_sha = sha256_bytes(data_bytes)
                            if expected_r_sha and actual_r_sha != expected_r_sha:
                                raise MirrorSyncError(
                                    f"Downloaded resource {r.get('id')} SHA-256 mismatch: expected {expected_r_sha}, got {actual_r_sha}"
                                )
                            cached_blob = blobs_cache / actual_r_sha
                            if not cached_blob.is_file():
                                atomic_write_bytes(cached_blob, data_bytes)
                        else:
                            actual_r_sha = expected_r_sha or sha256_bytes(cached_blob.read_bytes())

                        bundle_blob = (
                            stage_dir / ".odkn" / "cache" / "blobs" / "sha256" / actual_r_sha
                        )
                        if not bundle_blob.exists():
                            bundle_blob.parent.mkdir(parents=True, exist_ok=True)
                            try:
                                os.link(cached_blob, bundle_blob)
                            except OSError:
                                shutil.copy2(cached_blob, bundle_blob)

                        fmt_upper = str(r.get("format") or "").upper()
                        if fmt_upper == "CSV" or full_dl.lower().endswith(".csv"):
                            norm_ref = (
                                "https://" + full_dl[len("http://") :]
                                if full_dl.startswith("http://")
                                else full_dl
                            )
                            csv_jobs.setdefault(concept_id, []).append(
                                (norm_ref, bundle_blob, expected_r_sha, c_fields)
                            )

            if subdir_entries:
                atomic_write_bytes(
                    stage_dir / "datasets" / "index.md",
                    render_subdir_index_markdown("Datasets", subdir_entries),
                )

            if cfg.include_data and csv_jobs:
                profile_cached_csvs(
                    stage_dir, csv_jobs, max_bytes=min(cfg.max_file_bytes, 52_428_800)
                )

            # Step 5: Offline DSSE + Crosswalk Validation Gate!
            findings = validate_bundle_dir(
                stage_dir,
                trust_config_path=trust_yaml,
                require_signed=True,
                check_crosswalk=True,
                state_dir=verify_state_dir,
            )
            errors = [
                f"{f.code}:{f.subcode or ''}:{f.path or ''}:{f.message}"
                for f in findings
                if f.severity == Severity.ERROR
            ]
            if errors:
                raise MirrorSyncError(
                    f"ODKN validation failed with {len(errors)} error(s): {'; '.join(errors)}"
                )

            # Step 6: Atomic promotion!
            final_dir = releases_root / str(gen)
            if final_dir.exists():
                shutil.rmtree(final_dir)
            os.replace(stage_dir, final_dir)
        except BaseException:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

        atomic_symlink_swap(out_root / "current", f"releases/{gen}")

        watermark = max(
            (str(d.get("metadata_modified") or "") for d in local_datasets.values()),
            default=last_since,
        )
        atomic_write_bytes(
            local_index_path,
            (
                json.dumps(
                    {
                        "last_modified_watermark": watermark,
                        "datasets": local_datasets,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8"),
        )
        return _write_status("ok", len(local_datasets), len(pruned_ids), [])
    except Exception as exc:
        _write_status("failed", 0, 0, [str(exc)])
        raise MirrorSyncError(str(exc)) from exc
