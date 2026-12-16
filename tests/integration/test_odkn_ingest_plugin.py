"""CKAN 2.11 pytest-ckan integration tests for `odkn_ingest` plugin, guard, RBAC, fork, and isolation."""

from __future__ import annotations

import datetime as dt
import hashlib
import http.server
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ckan = pytest.importorskip("ckan")
import ckan.model as model  # noqa: E402
import ckan.plugins.toolkit as tk  # noqa: E402
from ckan.tests import factories, helpers  # noqa: E402

from ckanext.odkn.ingest.model.tables import (  # noqa: E402
    ODKNIngestItem,
    ODKNIngestRun,
    ODKNIngestSource,
)

pytestmark = [
    pytest.mark.ckan_config(
        "ckan.plugins",
        "image_view text_view datastore dcat scheming_datasets odkn odkn_ingest",
    ),
    pytest.mark.ckan_config("ckanext.odkn.ingest.allow_insecure_http", "true"),
    pytest.mark.ckan_config("ckanext.odkn.ingest.sync_inline_jobs", "true"),
    pytest.mark.usefixtures("clean_db", "clean_index"),
]


class _LocalDatosBoServer:
    def __init__(self, routes: dict[str, tuple[int, bytes, dict[str, str]]]) -> None:
        self.routes = routes
        parent = self

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path not in parent.routes:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, body, hdrs = parent.routes[self.path]
                inm = self.headers.get("If-None-Match")
                if inm and hdrs.get("ETag") and inm == hdrs["ETag"]:
                    self.send_response(304)
                    self.send_header("ETag", hdrs["ETag"])
                    self.end_headers()
                    return
                self.send_response(code)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/datos-bo"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


@pytest.fixture()
def datos_bo_http_fixture() -> Iterator[_LocalDatosBoServer]:
    bundles_b = json.dumps({"bundle_slug": "censo-2024", "title": "Censo 2024"}).encode("utf-8") + b"\n"
    nodes_b = (
        json.dumps(
            {
                "node_key": "censo-2024:dataset",
                "bundle_slug": "censo-2024",
                "okf_type": "Dataset",
                "title": "Censo 2024",
                "status": "active",
                "tags": ["TLP:CLEAR", "demografia"],
                "doc_pack": "packs/docs-000.json",
            }
        )
        + "\n"
        + json.dumps(
            {
                "node_key": "bcb-semanal:dataset",
                "bundle_slug": "bcb-semanal",
                "okf_type": "Dataset",
                "title": "BCB Semanal",
                "status": "active",
                "tags": ["TLP:AMBER", "economia"],
                "doc_pack": "packs/docs-000.json",
            }
        )
        + "\n"
    ).encode("utf-8")
    edges_b = b""
    vars_b = (
        json.dumps(
            {
                "node_key": "censo-2024:dataset",
                "file_path": "municipio/persona-municipio-*.csv",
                "variable_name": "edad",
            }
        )
        + "\n"
    ).encode("utf-8")
    pack_b = json.dumps(
        {
            "items": {
                "censo-2024:dataset": {
                    "title": "Censo 2024",
                    "description": "Datos censales.",
                    "license": "CC-BY-4.0",
                    "distributions": [
                        {
                            "ref": "https://cdn.example.bo/censo.zip",
                            "media_type": "application/zip",
                            "format": "ZIP",
                            "byte_size": 2048,
                            "sha256": "a" * 64,
                        }
                    ],
                },
                "bcb-semanal:dataset": {
                    "title": "BCB Semanal",
                    "description": "Indicadores semanales.",
                    "license": "CC-BY-4.0",
                },
            }
        }
    ).encode("utf-8")
    manifest_b = json.dumps(
        {
            "catalog_format_version": "1.0.0",
            "tables": {
                "bundle_summaries": {"ndjson": "tables/b.ndjson", "sha256": _sha(bundles_b)},
                "catalog_nodes": {"ndjson": "tables/n.ndjson", "sha256": _sha(nodes_b)},
                "catalog_edges": {"ndjson": "tables/e.ndjson", "sha256": _sha(edges_b)},
                "catalog_variables": {"ndjson": "tables/v.ndjson", "sha256": _sha(vars_b)},
            },
            "packs": {"docs": [{"path": "packs/docs-000.json", "sha256": _sha(pack_b)}]},
        }
    ).encode("utf-8")

    srv = _LocalDatosBoServer(
        {
            "/datos-bo/catalog_manifest.json": (200, manifest_b, {"ETag": '"etag-v1"'}),
            "/datos-bo/tables/b.ndjson": (200, bundles_b, {}),
            "/datos-bo/tables/n.ndjson": (200, nodes_b, {}),
            "/datos-bo/tables/e.ndjson": (200, edges_b, {}),
            "/datos-bo/tables/v.ndjson": (200, vars_b, {}),
            "/datos-bo/packs/docs-000.json": (200, pack_b, {}),
        }
    )
    try:
        yield srv
    finally:
        srv.close()


def _ensure_ingest_tables() -> None:
    ODKNIngestSource.__table__.create(bind=model.meta.engine, checkfirst=True)
    ODKNIngestItem.__table__.create(bind=model.meta.engine, checkfirst=True)
    ODKNIngestRun.__table__.create(bind=model.meta.engine, checkfirst=True)


def test_full_ingest_lifecycle_guard_fork_and_isolation(
    app: Any,
    datos_bo_http_fixture: _LocalDatosBoServer,
) -> None:
    _ensure_ingest_tables()
    sysadmin = factories.Sysadmin()
    org_a = factories.Organization(name="org-ingest-a")
    org_b = factories.Organization(name="org-ingest-b")
    sys_ctx = {"user": sysadmin["name"]}

    # 1. Create source -> refresh-index -> update rules -> sync (must converge even with 304!)
    src = helpers.call_action(
        "odkn_ingest_source_create",
        context=sys_ctx,
        slug="datos-bo",
        title="Datos Bolivia",
        base_url=datos_bo_http_fixture.base_url,
        target_org_id=org_a["id"],
        trust_mode="https_manifest_pinned",
        selection_rules_json={"schema_version": 1, "explicit_include_keys": ["censo-2024:dataset"]},
        limit_count=50,
    )
    assert "index_snapshot_json" not in src

    ref_res = helpers.call_action("odkn_ingest_source_refresh_index", context=sys_ctx, slug="datos-bo")
    assert ref_res["status"] == "succeeded"

    # Edit selection rules to include both datasets; sync must still converge even on HTTP 304
    helpers.call_action(
        "odkn_ingest_source_update",
        context=sys_ctx,
        slug="datos-bo",
        selection_rules_json={"schema_version": 1},
    )
    preview = helpers.call_action("odkn_ingest_source_preview", context=sys_ctx, slug="datos-bo")
    assert preview["selected"] == 2

    sync_res = helpers.call_action("odkn_ingest_source_sync", context=sys_ctx, slug="datos-bo")
    assert sync_res["status"] == "succeeded"
    assert sync_res["counts"]["created"] == 2

    # 2. Active lease returns ValidationError (409 Conflict); expired lease gets auto-expired
    active_run = ODKNIngestRun(
        source_id=src["id"],
        run_kind="sync",
        trigger="manual",
        status="running",
        lease_expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5),
    )
    model.Session.add(active_run)
    model.Session.commit()
    with pytest.raises(tk.ValidationError) as exc_lease:
        helpers.call_action("odkn_ingest_source_sync", context=sys_ctx, slug="datos-bo")
    assert "409 Conflict" in str(exc_lease.value)

    active_run.lease_expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    model.Session.add(active_run)
    model.Session.commit()
    sync_after_exp = helpers.call_action("odkn_ingest_source_sync", context=sys_ctx, slug="datos-bo")
    assert sync_after_exp["status"] == "succeeded"

    # 3. ReadOnlyMirrorGuard blocks sysadmin on tracked datasets while native local datasets remain editable
    items_list = helpers.call_action(
        "odkn_ingest_item_list", context=sys_ctx, source_id=src["id"]
    )["results"]
    by_key = {it["upstream_node_key"]: it for it in items_list}
    censo_item = by_key["censo-2024:dataset"]
    bcb_item = by_key["bcb-semanal:dataset"]

    with pytest.raises(tk.NotAuthorized):
        helpers.call_action(
            "package_patch",
            context=sys_ctx,
            id=censo_item["ckan_package_id"],
            title="Illegal Edit",
        )
    with pytest.raises(tk.NotAuthorized):
        helpers.call_action(
            "package_owner_org_update",
            context=sys_ctx,
            id=censo_item["ckan_package_id"],
            organization_id=org_b["id"],
        )

    # Local native dataset remains fully editable by sysadmin
    local_pkg = helpers.call_action(
        "package_create",
        context=sys_ctx,
        name="local-native-ds",
        title="Local Native",
        owner_org=org_a["id"],
        private=False,
        odkn_tlp="TLP:CLEAR",
    )
    patched_local = helpers.call_action(
        "package_patch", context=sys_ctx, id=local_pkg["id"], title="Local Native Updated"
    )
    assert patched_local["title"] == "Local Native Updated"

    # 4. Tracked excluded from /odkn/v1/catalog/index and static TLP:CLEAR, and Link header omitted
    static_current = Path(tk.config["ckanext.odkn.static_clear_dir"]) / "current"
    assert not (static_current / "datasets" / f"{censo_item['ckan_package_id']}.md").exists()

    idx_resp = app.get("/odkn/v1/catalog/index")
    assert idx_resp.status_code == 200
    assert censo_item["ckan_package_id"] not in (idx_resp.json.get("authorized_ids") or [])

    tracked_html = app.get(f"/dataset/{censo_item['ckan_package_name']}")
    assert tracked_html.status_code == 200
    assert 'rel="alternate"; type="text/markdown"' not in tracked_html.headers.get("Link", "")

    # 5. Monotonic TLP override on tracked and fork transition with permanent TLP floor
    with pytest.raises(tk.ValidationError):
        helpers.call_action(
            "odkn_ingest_item_override_update",
            context=sys_ctx,
            id=bcb_item["id"],
            local_tlp_override="TLP:CLEAR",
        )

    helpers.call_action(
        "odkn_ingest_item_override_update",
        context=sys_ctx,
        id=censo_item["id"],
        local_org_override=org_b["id"],
        local_tlp_override="TLP:AMBER",
    )

    fork_res = helpers.call_action(
        "odkn_ingest_item_fork",
        context=sys_ctx,
        id=bcb_item["id"],
        process={"standard": "dbt/1.8", "engine": "duckdb"},
    )
    assert fork_res["sync_mode"] == "forked"

    # Forked BCB (upstream TLP:AMBER) cannot downgrade via bulk_update_public or odkn_contract_upsert
    with pytest.raises(tk.ValidationError):
        helpers.call_action(
            "bulk_update_public",
            context=sys_ctx,
            org_id=org_a["id"],
            datasets=[bcb_item["ckan_package_id"]],
        )
    with pytest.raises(tk.ValidationError):
        helpers.call_action(
            "odkn_contract_upsert",
            context=sys_ctx,
            package_id=bcb_item["ckan_package_id"],
            private=False,
            odkn_tlp="TLP:CLEAR",
        )

    # 6. source_delete(purge=True) purges tracked items and preserves forked item with source_id IS NULL
    del_res = helpers.call_action(
        "odkn_ingest_source_delete",
        context=sys_ctx,
        slug="datos-bo",
        purge=True,
    )
    assert del_res["deleted"] is True
    assert del_res["purged_tracked"] == 1
    assert del_res["preserved_forked"] == 1

    persisted_fork = (
        model.Session.query(ODKNIngestItem)
        .filter(ODKNIngestItem.id == bcb_item["id"])
        .first()
    )
    assert persisted_fork is not None
    assert persisted_fork.source_id is None
    assert persisted_fork.sync_mode == "forked"
