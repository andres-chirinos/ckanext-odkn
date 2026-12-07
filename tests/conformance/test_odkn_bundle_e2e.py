"""End-to-end conformance tests against the live running CKAN 2.11 + Nginx + Worker stack."""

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

pytestmark = pytest.mark.skipif(
    not LIVE_PORTAL_URL or not LIVE_SYSADMIN_TOKEN,
    reason="Set ODKN_E2E_PORTAL_URL and ODKN_E2E_SYSADMIN_TOKEN to run live E2E conformance tests.",
)


def _ckan_action(
    base_url: str, token: str, action: str, payload: dict[str, object]
) -> dict[str, object]:
    resp = requests.post(
        f"{base_url.rstrip('/')}/api/3/action/{action}",
        headers={"Authorization": token},
        json=payload,
        timeout=90,
    )
    assert resp.status_code == 200, f"{action} failed ({resp.status_code}): {resp.text}"
    body = resp.json()
    assert body.get("success") is True
    return dict(body["result"])


def test_live_e2e_conformance_datastore_purge_sla_and_mirror_sync(tmp_path: Path) -> None:
    base_url = LIVE_PORTAL_URL.rstrip("/")
    allow_http = base_url.startswith("http://")
    suffix = str(int(time.time()))

    # 1. Discover portal status and active Ed25519 key ID
    st_resp = requests.get(f"{base_url}/odkn/v1/status", timeout=15)
    assert st_resp.status_code == 200
    st = st_resp.json()
    assert st["schema_version"] == "0.3"
    assert len(st["active_kids"]) >= 1
    kid = str(st["active_kids"][0])

    wk_resp = requests.get(f"{base_url}/.well-known/odkn.json", timeout=15)
    assert wk_resp.status_code == 200

    # 2. Create organization + member user + API token
    org = _ckan_action(
        base_url,
        LIVE_SYSADMIN_TOKEN,
        "organization_create",
        {"name": f"e2e-org-{suffix}", "title": f"Entidad E2E {suffix}"},
    )
    member_user = _ckan_action(
        base_url,
        LIVE_SYSADMIN_TOKEN,
        "user_create",
        {
            "name": f"e2e_member_{suffix}",
            "email": f"e2e_{suffix}@example.bo",
            "password": "StrongPassword123!",
        },
    )
    _ckan_action(
        base_url,
        LIVE_SYSADMIN_TOKEN,
        "organization_member_create",
        {"id": org["id"], "username": member_user["name"], "role": "editor"},
    )
    member_token_res = _ckan_action(
        base_url,
        LIVE_SYSADMIN_TOKEN,
        "api_token_create",
        {"user": member_user["name"], "name": f"tok-{suffix}"},
    )
    member_token = str(member_token_res["token"])

    # 3. Create public TLP:CLEAR dataset + upload CSV + populate DataStore
    pub_ds = _ckan_action(
        base_url,
        member_token,
        "package_create",
        {
            "name": f"public-trips-{suffix}",
            "title": "Viajes Teleférico Público",
            "notes": "Conteo diario de pasajeros por línea.",
            "owner_org": org["id"],
            "private": False,
            "odkn_tlp": "TLP:CLEAR",
        },
    )
    pub_id = str(pub_ds["id"])

    csv_content = b"linea,pasajeros\nRoja,18500\nAmarilla,22100\nVerde,14300\n"
    up_resp = requests.post(
        f"{base_url}/api/3/action/resource_create",
        headers={"Authorization": member_token},
        data={
            "package_id": pub_id,
            "name": "pasajeros.csv",
            "format": "CSV",
        },
        files={"upload": ("pasajeros.csv", csv_content, "text/csv")},
        timeout=90,
    )
    assert up_resp.status_code == 200
    res_id = str(up_resp.json()["result"]["id"])

    # Populate DataStore explicitly (triggers @chained_action datastore_create -> odkn_signer!)
    _ckan_action(
        base_url,
        member_token,
        "datastore_create",
        {
            "resource_id": res_id,
            "force": True,
            "fields": [
                {"id": "linea", "type": "text", "info": {"notes": "Nombre de línea"}},
                {"id": "pasajeros", "type": "int4", "info": {"notes": "Pasajeros día"}},
            ],
            "records": [
                {"linea": "Roja", "pasajeros": 18500},
                {"linea": "Amarilla", "pasajeros": 22100},
            ],
        },
    )

    # Wait for odkn-worker to publish static TLP:CLEAR release on Nginx /odkn/static/current
    deadline = time.monotonic() + 60.0
    static_ok = False
    while time.monotonic() < deadline:
        r = requests.get(
            f"{base_url}/odkn/static/current/datasets/{pub_id}.md", timeout=5
        )
        if r.status_code == 200 and "pasajeros" in r.text:
            static_ok = True
            break
        time.sleep(0.4)
    assert static_ok, "Public dataset with DataStore schema did not appear on /odkn/static/current"

    # 4. Create private TLP:AMBER dataset with ODCS contract
    priv_ds = _ckan_action(
        base_url,
        member_token,
        "package_create",
        {
            "name": f"amber-flota-{suffix}",
            "title": "Flota Operativa Interna",
            "notes": "Inventario restringido a la entidad.",
            "owner_org": org["id"],
            "private": True,
            "odkn_tlp": "TLP:AMBER",
        },
    )
    priv_id = str(priv_ds["id"])
    requests.post(
        f"{base_url}/api/3/action/resource_create",
        headers={"Authorization": member_token},
        data={"package_id": priv_id, "name": "flota.csv", "format": "CSV"},
        files={"upload": ("flota.csv", b"bus_id,estado\nB-01,activo\n", "text/csv")},
        timeout=90,
    ).raise_for_status()

    _ckan_action(
        base_url,
        member_token,
        "odkn_contract_upsert",
        {
            "package_id": priv_id,
            "odkn_tlp": "TLP:AMBER",
            "odcs_yaml": (
                "apiVersion: v3.0.0\nkind: DataContract\nid: flota\nversion: 1.0.0\n"
                "schema:\n  - name: flota\n    properties:\n"
                "      - name: bus_id\n        logicalType: string\n        required: true\n"
            ),
        },
    )

    # Wait for worker slice readiness on private dataset (including uploaded CSV + ODCS contract)
    slice_ready = False
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        sr = requests.get(
            f"{base_url}/odkn/v1/datasets/{priv_id}/concept",
            headers={"Authorization": member_token},
            timeout=5,
        )
        if sr.status_code == 200 and "flota.csv" in sr.text and "bus_id" in sr.text:
            slice_ready = True
            break
        time.sleep(0.4)
    assert slice_ready

    # Wait for Solr soft-commit so /odkn/v1/catalog/index includes both pub_id and priv_id
    idx_ready = False
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        ir = requests.get(
            f"{base_url}/odkn/v1/catalog/index",
            headers={"Authorization": member_token},
            timeout=10,
        )
        if ir.status_code == 200:
            ids = {str(x.get("id")) for x in (ir.json().get("items") or [])}
            if pub_id in ids and priv_id in ids:
                idx_ready = True
                break
        time.sleep(0.5)
    assert idx_ready

    # Anonymous request gets uniform 404!
    anon_r = requests.get(f"{base_url}/odkn/v1/datasets/{priv_id}/concept", timeout=5)
    assert anon_r.status_code == 404

    # 5. Run odkn-ckan-mirror sync (anonymous TLP:CLEAR and authenticated TLP:AMBER + --include-data)
    trust_yaml = tmp_path / "trust.yaml"
    write_localpubkey_trust_config(trust_yaml, [kid])

    anon_mirror = tmp_path / "anon_mirror"
    res_anon = run_mirror_sync(
        MirrorSyncConfig(
            ckan_url=base_url,
            out_dir=anon_mirror,
            trusted_pubkeys=(kid,),
            allow_insecure_http=allow_http,
        )
    )
    assert res_anon["status"] == "ok"
    assert (anon_mirror / "current" / "datasets" / f"{pub_id}.md").is_file()
    assert not (anon_mirror / "current" / "datasets" / f"{priv_id}.md").exists()
    assert [
        f
        for f in validate_bundle_dir(
            anon_mirror / "current",
            trust_config_path=trust_yaml,
            require_signed=True,
            check_crosswalk=True,
        )
        if f.severity == Severity.ERROR
    ] == []

    auth_mirror = tmp_path / "auth_mirror"
    res_auth = run_mirror_sync(
        MirrorSyncConfig(
            ckan_url=base_url,
            out_dir=auth_mirror,
            api_token=member_token,
            trusted_pubkeys=(kid,),
            include_data=True,
            allow_insecure_http=allow_http,
        )
    )
    assert res_auth["status"] == "ok"
    assert (auth_mirror / "current" / "datasets" / f"{pub_id}.md").is_file()
    assert (auth_mirror / "current" / "datasets" / f"{priv_id}.md").is_file()
    assert (auth_mirror / "current" / ".odkn" / "drift" / "datasets" / f"{priv_id}.json").is_file()
    assert [
        f
        for f in validate_bundle_dir(
            auth_mirror / "current",
            trust_config_path=trust_yaml,
            require_signed=True,
            check_crosswalk=True,
        )
        if f.severity == Severity.ERROR
    ] == []

    # 6. Verify < 5 second static purge SLA when privatizing pub_ds!
    t_purge_start = time.monotonic()
    _ckan_action(
        base_url,
        member_token,
        "odkn_contract_upsert",
        {"package_id": pub_id, "private": True, "odkn_tlp": "TLP:AMBER"},
    )
    purged_in_sla = False
    while (time.monotonic() - t_purge_start) <= 5.0:
        pr = requests.get(
            f"{base_url}/odkn/static/current/datasets/{pub_id}.md", timeout=3
        )
        if pr.status_code == 404:
            purged_in_sla = True
            break
        time.sleep(0.2)
    elapsed = time.monotonic() - t_purge_start
    assert purged_in_sla, f"Static TLP:CLEAR purge exceeded 5s SLA (elapsed={elapsed:.2f}s)"
