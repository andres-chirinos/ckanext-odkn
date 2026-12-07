"""CKAN 2.11 pytest-ckan integration tests for `ckanext-odkn`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

ckan = pytest.importorskip("ckan")
import ckan.plugins.toolkit as tk  # noqa: E402
from ckan.tests import factories, helpers  # noqa: E402

from ckanext.odkn.sdk import Severity, validate_bundle_dir, write_localpubkey_trust_config  # noqa: E402

pytestmark = [pytest.mark.usefixtures("clean_db", "clean_index")]


def test_symmetric_tlp_validation_and_static_publish_and_purge(
    app: Any, odkn_test_kid: str, tmp_path: Path
) -> None:
    org_admin = factories.User()
    outsider = factories.User()
    org = factories.Organization(users=[{"name": org_admin["name"], "capacity": "admin"}])

    # 1. Public dataset -> automatically materialized & published to static TLP:CLEAR!
    pub_pkg = helpers.call_action(
        "package_create",
        context={"user": org_admin["name"]},
        name="movilidad-publica",
        title="Movilidad Pública La Paz",
        notes="Conteo abierto de buses municipales.",
        owner_org=org["id"],
        private=False,
        odkn_tlp="TLP:CLEAR",
    )
    pkg_id = pub_pkg["id"]

    # Verify /.well-known/odkn.json and /odkn/v1/status
    wk = app.get("/.well-known/odkn.json")
    assert wk.status_code == 200
    assert "x-ckan-odkn" in wk.json

    st = app.get("/odkn/v1/status")
    assert st.status_code == 200
    assert st.json["schema_version"] == "0.3"
    assert "dcat" in st.json["standards"]
    assert "scheming" in st.json["standards"]
    assert "datastore" in st.json["standards"]

    # Verify dataset HTML page has <link rel="alternate"> + RFC 8288 Link header (no dcat collision!)
    html_resp = app.get(f"/dataset/{pub_pkg['name']}")
    assert html_resp.status_code == 200
    assert f'/odkn/v1/datasets/{pkg_id}/concept' in html_resp.body
    assert 'rel="alternate"; type="text/markdown"' in html_resp.headers.get("Link", "")

    dcat_resp = app.get(f"/dataset/{pub_pkg['name']}.jsonld")
    assert dcat_resp.status_code == 200

    # Verify static TLP:CLEAR bundle passes odkn validate --verify --require-signed --check-crosswalk!
    static_current = Path(tk.config["ckanext.odkn.static_clear_dir"]) / "current"
    assert (static_current / "datasets" / f"{pkg_id}.md").is_file()
    trust_yaml = tmp_path / "trust.yaml"
    write_localpubkey_trust_config(trust_yaml, [odkn_test_kid])
    findings = validate_bundle_dir(
        static_current,
        trust_config_path=trust_yaml,
        require_signed=True,
        check_crosswalk=True,
        state_dir=tmp_path / "state",
    )
    assert [f for f in findings if f.severity == Severity.ERROR] == []

    # 2. Symmetric TLP validation rejects private=False + TLP:AMBER (HTTP 409 ValidationError)
    with pytest.raises(tk.ValidationError):
        helpers.call_action(
            "odkn_contract_upsert",
            context={"user": org_admin["name"]},
            package_id=pkg_id,
            odkn_tlp="TLP:AMBER",
        )

    # 3. Upsert ODCS contract + privatize dataset -> purges static TLP:CLEAR immediately!
    odcs_yaml = """apiVersion: v3.0.0
kind: DataContract
id: movilidad-contract
version: 1.0.0
schema:
  - name: trips
    properties:
      - name: route_code
        logicalType: string
        required: true
"""
    upsert_res = helpers.call_action(
        "odkn_contract_upsert",
        context={"user": org_admin["name"]},
        package_id=pkg_id,
        private=True,
        odkn_tlp="TLP:AMBER",
        odcs_yaml=odcs_yaml,
    )
    assert upsert_res["effective_tlp"] == "TLP:AMBER"
    assert upsert_res["odkn_has_odcs"] is True
    assert not (static_current / "datasets" / f"{pkg_id}.md").exists()

    # 4. Uniform 404 anti-oracle masking on /odkn/v1/datasets/<id>/concept & slice.tar.gz!
    anon_concept = app.get(f"/odkn/v1/datasets/{pkg_id}/concept")
    nonexistent_concept = app.get("/odkn/v1/datasets/00000000-0000-0000-0000-000000000000/concept")
    assert anon_concept.status_code == 404
    assert nonexistent_concept.status_code == 404
    assert json.loads(anon_concept.body) == json.loads(nonexistent_concept.body) == {"error": "not_found"}

    # Outsider token also receives uniform 404
    outsider_token = helpers.call_action(
        "api_token_create",
        context={"model": ckan.model, "user": outsider["name"]},
        user=outsider["name"],
        name="outsider-tok",
    )["token"]
    out_resp = app.get(
        f"/odkn/v1/datasets/{pkg_id}/concept",
        headers={"Authorization": outsider_token},
    )
    assert out_resp.status_code == 404

    # Authorized org_admin token receives 200 OK with Cache-Control: private, no-store!
    admin_token = helpers.call_action(
        "api_token_create",
        context={"model": ckan.model, "user": org_admin["name"]},
        user=org_admin["name"],
        name="admin-tok",
    )["token"]
    ok_resp = app.get(
        f"/odkn/v1/datasets/{pkg_id}/concept",
        headers={"Authorization": admin_token},
    )
    assert ok_resp.status_code == 200
    assert "TLP:AMBER" in ok_resp.body
    assert "no-store" in ok_resp.headers.get("Cache-Control", "")

    # 5. Bulk privatization (`bulk_update_private`) also purges static TLP:CLEAR!
    pub2 = helpers.call_action(
        "package_create",
        context={"user": org_admin["name"]},
        name="presupuesto-abierto",
        title="Presupuesto Abierto",
        owner_org=org["id"],
        private=False,
        odkn_tlp="TLP:CLEAR",
    )
    assert (static_current / "datasets" / f"{pub2['id']}.md").is_file()
    helpers.call_action(
        "bulk_update_private",
        context={"user": org_admin["name"]},
        org_id=org["id"],
        datasets=[pub2["id"]],
    )
    assert not (static_current / "datasets" / f"{pub2['id']}.md").exists()
