"""Live E2E conformance tests for `odkn_ingest` against Docker Compose (`--profile ingest`)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
import requests

from ckanext.odkn.mirror.sync import MirrorSyncConfig, run_mirror_sync
from ckanext.odkn.sdk import Severity, validate_bundle_dir, write_localpubkey_trust_config

LIVE_PORTAL_URL = os.environ.get("ODKN_E2E_PORTAL_URL", "").strip()
LIVE_SYSADMIN_TOKEN = os.environ.get("ODKN_E2E_SYSADMIN_TOKEN", "").strip()
LIVE_UPSTREAM_CATALOG_URL = os.environ.get(
    "ODKN_E2E_INGEST_SOURCE_URL", "https://www.andreschirinos.com/datos-bo"
).strip()

pytestmark = pytest.mark.skipif(
    not LIVE_PORTAL_URL or not LIVE_SYSADMIN_TOKEN,
    reason="Set ODKN_E2E_PORTAL_URL and ODKN_E2E_SYSADMIN_TOKEN to run live E2E conformance tests.",
)


def _ckan_action(
    base_url: str,
    token: str,
    action: str,
    payload: dict[str, object],
    *,
    expect_ok: bool = True,
) -> dict[str, object]:
    resp = requests.post(
        f"{base_url.rstrip('/')}/api/3/action/{action}",
        headers={"Authorization": token},
        json=payload,
        timeout=90,
    )
    if expect_ok:
        assert resp.status_code == 200, f"{action} failed ({resp.status_code}): {resp.text}"
        body = resp.json()
        assert body.get("success") is True
        return dict(body["result"])
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


def _wait_for_run(base_url: str, token: str, run_id: str, *, timeout_s: float = 120.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        run = _ckan_action(base_url, token, "odkn_ingest_run_show", {"id": run_id})
        if run["status"] not in ("queued", "running"):
            return run
        time.sleep(1.5)
    raise AssertionError(f"Ingest run {run_id} did not finish within {timeout_s}s")


def test_live_e2e_odkn_ingest_mirror_guard_fork_and_validate(tmp_path: Path) -> None:
    base_url = LIVE_PORTAL_URL.rstrip("/")
    allow_http = base_url.startswith("http://")
    suffix = str(int(time.time()))
    slug = f"e2e-datos-bo-{suffix}"

    org = _ckan_action(
        base_url,
        LIVE_SYSADMIN_TOKEN,
        "organization_create",
        {"name": f"ingest-e2e-org-{suffix}", "title": f"Ingest E2E Org {suffix}"},
    )

    # 1. Register source (https_manifest_pinned, limit=2) -> refresh-index -> preview -> sync
    src = _ckan_action(
        base_url,
        LIVE_SYSADMIN_TOKEN,
        "odkn_ingest_source_create",
        {
            "slug": slug,
            "title": f"E2E Datos BO {suffix}",
            "base_url": LIVE_UPSTREAM_CATALOG_URL,
            "target_org_id": org["id"],
            "trust_mode": "https_manifest_pinned",
            "selection_rules_json": {"schema_version": 1},
            "limit_count": 2,
        },
    )
    try:
        ref = _ckan_action(base_url, LIVE_SYSADMIN_TOKEN, "odkn_ingest_source_refresh_index", {"slug": slug})
        ref_done = _wait_for_run(base_url, LIVE_SYSADMIN_TOKEN, str(ref["run_id"]))
        assert ref_done["status"] == "succeeded"

        preview = _ckan_action(base_url, LIVE_SYSADMIN_TOKEN, "odkn_ingest_source_preview", {"slug": slug})
        assert int(preview["selected"]) >= 1

        sync_req = _ckan_action(base_url, LIVE_SYSADMIN_TOKEN, "odkn_ingest_source_sync", {"slug": slug})
        sync_done = _wait_for_run(base_url, LIVE_SYSADMIN_TOKEN, str(sync_req["run_id"]))
        assert sync_done["status"] in ("succeeded", "partial_failure")

        items_res = _ckan_action(
            base_url,
            LIVE_SYSADMIN_TOKEN,
            "odkn_ingest_item_list",
            {"source_id": src["id"], "limit": 10},
        )
        items = list(items_res["results"])  # type: ignore[arg-type]
        assert len(items) >= 1
        first_item = items[0]
        pkg_id = str(first_item["ckan_package_id"])

        # 2. ReadOnlyMirrorGuard blocks sysadmin direct edits on tracked mirror
        blocked = _ckan_action(
            base_url,
            LIVE_SYSADMIN_TOKEN,
            "package_patch",
            {"id": pkg_id, "title": "Should Fail"},
            expect_ok=False,
        )
        assert blocked["status_code"] == 403

        # 3. Tracked mirror is excluded from /odkn/static/current/
        static_md = requests.get(f"{base_url}/odkn/static/current/datasets/{pkg_id}.md", timeout=15)
        assert static_md.status_code == 404

        # 4. Fork the tracked item -> becomes editable & published with signed ODKN bundle!
        forked = _ckan_action(
            base_url,
            LIVE_SYSADMIN_TOKEN,
            "odkn_ingest_item_fork",
            {"id": first_item["id"], "process": {"standard": "odkn-e2e/1.0", "engine": "pytest"}},
        )
        assert forked["sync_mode"] == "forked"

        # Wait briefly for odkn-worker to materialize the forked slice and validate mirror output
        st = requests.get(f"{base_url}/odkn/v1/status", timeout=15).json()
        kid = str(st["active_kids"][0])
        out_dir = tmp_path / "fork_mirror"
        time.sleep(3.0)
        run_mirror_sync(
            MirrorSyncConfig(
                ckan_url=base_url,
                out_dir=out_dir,
                trusted_pubkeys=(kid,),
                api_token=LIVE_SYSADMIN_TOKEN,
                allow_insecure_http=allow_http,
            )
        )
        trust_yaml = tmp_path / "trust.yaml"
        write_localpubkey_trust_config(trust_yaml, [kid])
        findings = validate_bundle_dir(
            out_dir / "current",
            trust_config_path=trust_yaml,
            require_signed=True,
            check_crosswalk=True,
            state_dir=tmp_path / "state",
        )
        assert [f for f in findings if f.severity == Severity.ERROR] == []
    finally:
        # 5. Cleanup purges tracked items while preserving forked packages
        _ckan_action(
            base_url,
            LIVE_SYSADMIN_TOKEN,
            "odkn_ingest_source_delete",
            {"slug": slug, "purge": True},
            expect_ok=False,
        )
