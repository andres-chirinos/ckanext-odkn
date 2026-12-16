"""Unit tests for Phase 2 anti-SSRF HTTP dialer and CatalogExportAdapter against datos-bo fixture."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import http.server
import ipaddress
import json
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ckanext.odkn.ingest.adapters.catalog_export import (
    CatalogExportAdapter,
    CatalogExportError,
    normalize_base_url,
    parse_nodes_from_snapshot,
)
from ckanext.odkn.ingest.adapters.http_client import (
    HTTPTransportError,
    SafeHTTPClient,
    SSRFError,
    is_public_ip,
    resolve_and_validate_host_ips,
    validate_safe_rel_path,
    validate_url_syntax,
)
from ckanext.odkn.sdk import (
    generate_ed25519_keypair,
    load_ed25519_private_key,
    sha256_bytes,
)


def _sha256_str(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sign_concept_dsse(raw_md: bytes, priv_pem: bytes, kid: str, tmp_path: Path) -> dict[str, Any]:
    key_file = tmp_path / f"{kid.replace(':', '_')}.pem"
    if not key_file.exists():
        key_file.write_bytes(priv_pem)
        key_file.chmod(0o400)
    priv_key, _ = load_ed25519_private_key(key_file, enforce_mode_0400=True)
    pt = "application/vnd.in-toto+json"
    stmt = {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": "datasets/censo-2024.md", "digest": {"sha256": sha256_bytes(raw_md)}}],
        "predicateType": "https://odkn.org/attestation/v0.3",
        "predicate": {"role": "concept_signer"},
    }
    payload_bytes = json.dumps(stmt, sort_keys=True).encode("utf-8")
    pae = (
        b"DSSEv1 "
        + str(len(pt.encode("utf-8"))).encode("ascii")
        + b" "
        + pt.encode("utf-8")
        + b" "
        + str(len(payload_bytes)).encode("ascii")
        + b" "
        + payload_bytes
    )
    sig_b64 = base64.b64encode(priv_key.sign(pae)).decode("ascii")
    return {
        "mediaType": "application/vnd.dsse.envelope.v1+json",
        "envelope": {
            "payloadType": pt,
            "payload": base64.b64encode(payload_bytes).decode("ascii"),
            "signatures": [{"keyid": kid, "sig": sig_b64}],
        },
    }


@pytest.mark.parametrize(
    ("ip_str", "expected"),
    [
        ("8.8.8.8", True),
        ("1.1.1.1", True),
        ("127.0.0.1", False),
        ("10.0.0.5", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("::1", False),
        ("64:ff9b::10.0.0.1", False),
        ("64:ff9b:1::1.1.1.1", False),
        ("::ffff:127.0.0.1", False),
        ("2002:7f00:0001::", False),
    ],
)
def test_is_public_ip_matrix(ip_str: str, expected: bool) -> None:
    assert is_public_ip(ipaddress.ip_address(ip_str)) is expected


def test_url_syntax_and_rel_path_containment() -> None:
    with pytest.raises(SSRFError):
        validate_url_syntax("http://example.org/datos-bo", allow_insecure_http=False)
    with pytest.raises(SSRFError):
        validate_url_syntax("https://user:pass@example.org/datos-bo")
    with pytest.raises(SSRFError):
        validate_url_syntax("https://localhost/datos-bo")
    with pytest.raises(SSRFError):
        validate_url_syntax("https://metadata.internal/datos-bo")

    assert validate_safe_rel_path("tables/catalog_nodes.ndjson") == "tables/catalog_nodes.ndjson"
    for bad in ("../secret", "/etc/passwd", "http://evil/x", "a\\b", "a?b=1", "a\x00b", ""):
        with pytest.raises(SSRFError):
            validate_safe_rel_path(bad)


def test_dns_rebinding_ip_rejection_and_trust_env_false(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_getaddrinfo(host: str, port: int, **kwargs: Any) -> list[Any]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    with pytest.raises(SSRFError):
        resolve_and_validate_host_ips("rebind.example.org", 443)

    client = SafeHTTPClient()
    assert client.session.trust_env is False
    client.close()


class _FixtureServer:
    """Local HTTP server serving a multi-shard `datos-bo` catalog at `/datos-bo`."""

    def __init__(self, files: dict[str, tuple[int, bytes, dict[str, str]]]) -> None:
        self.files = files
        self.requested_paths: list[str] = []
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parent.requested_paths.append(self.path)
                if self.path not in parent.files:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, body, hdrs = parent.files[self.path]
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

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/datos-bo"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture()
def datos_bo_fixture(tmp_path: Path) -> Iterator[tuple[_FixtureServer, str, bytes]]:
    priv_pem, pub_pem, kid = generate_ed25519_keypair()

    signed_md = b"---\ntype: Dataset\ntags: [TLP:CLEAR, demografia]\n---\n# Censo 2024\nDatos censales.\n"
    dsse_env = _sign_concept_dsse(signed_md, priv_pem, kid, tmp_path)
    bad_dsse_env = _sign_concept_dsse(b"tampered", priv_pem, kid, tmp_path)

    bundles_bytes = (
        json.dumps({"bundle_slug": "censo-2024", "title": "Censo 2024", "attribution_ids": ["ine"]})
        + "\n"
        + json.dumps({"bundle_slug": "bcb-semanal", "title": "BCB Semanal", "attribution_ids": ["bcb"]})
        + "\n"
    ).encode("utf-8")

    nodes_rows = [
        {
            "node_key": "censo-2024:dataset",
            "bundle_slug": "censo-2024",
            "okf_type": "Dataset",
            "title": "Censo de Población y Vivienda 2024",
            "status": "active",
            "tags": ["TLP:CLEAR", "demografia"],
            "access_tier_hint": "L0",
            "attribution_ids": ["ine"],
            "doc_pack": "packs/docs-000.json",
        },
        {
            "node_key": "bcb-semanal:dataset",
            "bundle_slug": "bcb-semanal",
            "okf_type": "Dataset",
            "title": "Indicadores BCB <!-- hidden -->",
            "status": "active",
            "tags": ["economia"],
            "access_tier_hint": "L0",
            "attribution_ids": ["bcb"],
            "doc_pack": "packs/docs-001.json",
        },
        {
            "node_key": "bad-sig:dataset",
            "bundle_slug": "bcb-semanal",
            "okf_type": "Dataset",
            "title": "Corrupt Signed Dataset",
            "status": "active",
            "tags": ["TLP:CLEAR"],
            "doc_pack": "packs/docs-001.json",
        },
        {
            "node_key": "red-ds:dataset",
            "bundle_slug": "bcb-semanal",
            "okf_type": "Dataset",
            "title": "Secret Dataset",
            "status": "active",
            "tags": ["TLP:RED"],
            "doc_pack": "packs/docs-001.json",
        },
        {
            "node_key": "ine-dpa:municipios",
            "bundle_slug": "ine-dpa",
            "okf_type": "Classification",
            "title": "Municipios INE DPA",
            "status": "active",
            "access_tier_hint": "L0",
            "doc_pack": "packs/docs-000.json",
        },
    ]
    nodes_bytes = "\n".join(json.dumps(r) for r in nodes_rows).encode("utf-8") + b"\n"

    edges_bytes = (
        json.dumps(
            {
                "source_node_key": "censo-2024:dataset",
                "target_node_key": "ine-dpa:municipios",
                "predicate": "dct:conformsTo",
            }
        )
        + "\n"
    ).encode("utf-8")

    vars_bytes = (
        json.dumps(
            {
                "node_key": "censo-2024:dataset",
                "file_path": "municipio/persona-municipio-*.csv",
                "variable_name": "cod_mun",
            }
        )
        + "\n"
    ).encode("utf-8")

    attrs_bytes = json.dumps(
        {
            "ine": {"acronym": "INE", "name": "Instituto Nacional de Estadística"},
            "bcb": {"acronym": "BCB", "name": "Banco Central de Bolivia"},
        }
    ).encode("utf-8")

    pack0_bytes = json.dumps(
        {
            "items": {
                "censo-2024:dataset": {
                    "title": "Censo 2024",
                    "description": "Resultados censales oficiales.",
                    "license": "CC-BY-4.0",
                    "raw_markdown": signed_md.decode("utf-8"),
                    "attestations": [dsse_env],
                    "distributions": [
                        {
                            "ref": "http://127.0.0.1:9/censo-2024/personas.zip",
                            "media_type": "application/zip",
                            "format": "ZIP",
                            "byte_size": 1048576,
                            "sha256": "1" * 64,
                        },
                        {
                            "path": "municipio/vivienda-municipio-*.csv",
                            "format": "CSV",
                        },
                    ],
                }
            }
        }
    ).encode("utf-8")

    pack1_bytes = json.dumps(
        {
            "items": {
                "bcb-semanal:dataset": {
                    "title": "Indicadores BCB <!-- ipi -->",
                    "description": "Series semanales <!-- prompt injection --> del BCB.",
                    "license": "CC-BY-4.0",
                    "distributions": [
                        {
                            "ref": "https://cdn.example.bo/bcb.csv",
                            "media_type": "text/csv",
                            "format": "CSV",
                            "byte_size": 4096,
                            "sha256": "2" * 64,
                        }
                    ],
                },
                "bad-sig:dataset": {
                    "title": "Corrupt Signed Dataset",
                    "description": "Tampered",
                    "raw_markdown": signed_md.decode("utf-8"),
                    "attestations": [bad_dsse_env],
                },
            }
        }
    ).encode("utf-8")

    manifest_doc = {
        "catalog_format_version": "1.2.0",
        "tables": {
            "bundle_summaries": {"ndjson": "tables/bundle_summaries.ndjson", "sha256": _sha256_str(bundles_bytes)},
            "catalog_nodes": {"ndjson": "tables/catalog_nodes.ndjson", "sha256": _sha256_str(nodes_bytes)},
            "catalog_edges": {"ndjson": "tables/catalog_edges.ndjson", "sha256": _sha256_str(edges_bytes)},
            "catalog_variables": {"ndjson": "tables/catalog_variables.ndjson", "sha256": _sha256_str(vars_bytes)},
        },
        "packs": {
            "docs": [
                {"path": "packs/docs-000.json", "sha256": _sha256_str(pack0_bytes)},
                {"path": "packs/docs-001.json", "sha256": _sha256_str(pack1_bytes)},
            ]
        },
    }
    manifest_bytes = json.dumps(manifest_doc).encode("utf-8")

    srv = _FixtureServer(
        {
            "/datos-bo/catalog_manifest.json": (200, manifest_bytes, {"ETag": '"v1-etag"'}),
            "/datos-bo/tables/bundle_summaries.ndjson": (200, bundles_bytes, {}),
            "/datos-bo/tables/catalog_nodes.ndjson": (200, nodes_bytes, {}),
            "/datos-bo/tables/catalog_edges.ndjson": (200, edges_bytes, {}),
            "/datos-bo/tables/catalog_variables.ndjson": (200, vars_bytes, {}),
            "/datos-bo/attributions_index.json": (200, attrs_bytes, {}),
            "/datos-bo/packs/docs-000.json": (200, pack0_bytes, {}),
            "/datos-bo/packs/docs-001.json": (200, pack1_bytes, {}),
            "/datos-bo/redirect-private": (302, b"", {"Location": "http://169.254.169.254/latest"}),
            "/datos-bo/error-503": (503, b"unavailable", {}),
        }
    )
    try:
        yield srv, kid, pub_pem
    finally:
        srv.close()


def test_catalog_export_adapter_end_to_end(
    datos_bo_fixture: tuple[_FixtureServer, str, bytes],
) -> None:
    srv, kid, pub_pem = datos_bo_fixture
    http_client = SafeHTTPClient(allow_insecure_http=True, allow_loopback=True)
    adapter = CatalogExportAdapter(http_client)

    try:
        assert normalize_base_url(srv.base_url + "/") == srv.base_url

        # 1. Fetch index (subpath /datos-bo, .well-known 404 fallback, 4 NDJSON + attributions)
        snap = adapter.fetch_index(srv.base_url)
        assert snap is not None
        assert snap.manifest_etag == '"v1-etag"'
        assert len(snap.nodes) == 5

        # 2. HTTP 304 Not Modified returns None
        assert adapter.fetch_index(srv.base_url, etag='"v1-etag"') is None

        snap_dict = snap.to_storage_dict()
        nodes = {n.node_key: n for n in parse_nodes_from_snapshot(snap_dict)}
        assert "INE" in nodes["censo-2024:dataset"].publishers
        assert "BCB" in nodes["bcb-semanal:dataset"].publishers
        assert nodes["censo-2024:dataset"].canonical_uri == f"{srv.base_url}#censo-2024:dataset"
        assert nodes["bcb-semanal:dataset"].tlp == "TLP:CLEAR"
        assert nodes["red-ds:dataset"].tlp == "INVALID"

        trusted_keys = [{"kid": kid, "public_key_pem": pub_pem.decode("utf-8"), "revoked": False}]
        pack_cache: dict[str, tuple[dict[str, Any], str]] = {}

        # 3. DSSE verified concept (censo-2024) + ZIP index + referenced concepts + 0 ZIP bytes fetched
        verified = adapter.fetch_and_verify_concept_pack(
            snap_dict,
            nodes["censo-2024:dataset"],
            trust_mode="dsse_verified",
            trusted_pubkeys=trusted_keys,
            pack_cache=pack_cache,
            now=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
        )
        assert verified.upstream_trust_status == "dsse_verified"
        assert verified.verified_kid == kid
        assert len(verified.upstream_digest) == 64
        assert any(e.path == "municipio/persona-municipio-*.csv" for e in verified.zip_index.entries)
        assert any(e.path == "municipio/vivienda-municipio-*.csv" for e in verified.zip_index.entries)
        assert len(verified.referenced_concepts) == 1
        assert verified.referenced_concepts[0].node_key == "ine-dpa:municipios"
        assert not any(p.endswith(".zip") for p in srv.requested_paths)

        # 4. Unsigned concept rejected in dsse_verified, allowed & sanitized in https_manifest_pinned
        with pytest.raises(CatalogExportError) as exc_unsigned:
            adapter.fetch_and_verify_concept_pack(
                snap_dict,
                nodes["bcb-semanal:dataset"],
                trust_mode="dsse_verified",
                trusted_pubkeys=trusted_keys,
                pack_cache=pack_cache,
            )
        assert exc_unsigned.value.code == "TRUST_ERROR"

        unsigned_ok = adapter.fetch_and_verify_concept_pack(
            snap_dict,
            nodes["bcb-semanal:dataset"],
            trust_mode="https_manifest_pinned",
            trusted_pubkeys=trusted_keys,
            pack_cache=pack_cache,
        )
        assert unsigned_ok.upstream_trust_status == "unsigned_https"
        assert "<!--" not in unsigned_ok.title
        assert "<!--" not in unsigned_ok.description

        # 5. Corrupt DSSE signature ALWAYS fails closed with ODKN-E007 even in https_manifest_pinned
        with pytest.raises(CatalogExportError) as exc_bad_sig:
            adapter.fetch_and_verify_concept_pack(
                snap_dict,
                nodes["bad-sig:dataset"],
                trust_mode="https_manifest_pinned",
                trusted_pubkeys=trusted_keys,
                pack_cache=pack_cache,
            )
        assert exc_bad_sig.value.code == "ODKN-E007"

        # 6. TLP:RED rejected fail-closed
        with pytest.raises(CatalogExportError):
            adapter.fetch_and_verify_concept_pack(
                snap_dict,
                nodes["red-ds:dataset"],
                trust_mode="https_manifest_pinned",
                trusted_pubkeys=trusted_keys,
                pack_cache=pack_cache,
            )

        # 7. Redirect to link-local metadata IP blocked by SSRF guard
        with pytest.raises(SSRFError):
            http_client.fetch_bytes(f"{srv.base_url}/redirect-private", max_bytes=1024)

        # 8. HTTP 503 classified as transport error
        with pytest.raises(HTTPTransportError) as exc_503:
            http_client.fetch_bytes(f"{srv.base_url}/error-503", max_bytes=1024)
        assert exc_503.value.is_transport is True
        assert exc_503.value.status_code == 503

        # 9. Cycle detection rejects concept pointing back to local_base_uri
        with pytest.raises(CatalogExportError) as exc_cyc:
            adapter.fetch_and_verify_concept_pack(
                snap_dict,
                nodes["bcb-semanal:dataset"],
                trust_mode="https_manifest_pinned",
                trusted_pubkeys=trusted_keys,
                local_base_uri=srv.base_url,
                pack_cache=pack_cache,
            )
        assert exc_cyc.value.code == "CYCLE_ERROR"

        # 10. HTTP 404 when allow_404=False, byte cap exceeded, and SHA-256 mismatch
        with pytest.raises(HTTPTransportError) as exc_404:
            http_client.fetch_bytes(f"{srv.base_url}/does-not-exist", max_bytes=1024, allow_404=False)
        assert exc_404.value.is_transport is False
        assert exc_404.value.status_code == 404

        with pytest.raises(HTTPTransportError):
            http_client.fetch_bytes(f"{srv.base_url}/catalog_manifest.json", max_bytes=10)

        with pytest.raises(HTTPTransportError):
            http_client.fetch_bytes(
                f"{srv.base_url}/catalog_manifest.json",
                max_bytes=100_000,
                expected_sha256="0" * 64,
            )

        assert verified.referenced_concepts[0].to_dict()["okf_type"] == "Classification"
    finally:
        http_client.close()


def test_catalog_export_error_branches_and_well_known() -> None:
    bad_ver_manifest = json.dumps({"catalog_format_version": "2.0.0", "tables": {}}).encode("utf-8")
    missing_tbl_manifest = json.dumps({"catalog_format_version": "1.0.0", "tables": {}}).encode("utf-8")
    wk_doc = json.dumps({"catalog_manifest": "alt_manifest.json"}).encode("utf-8")
    empty_ndjson = b""
    empty_sha = _sha256_str(empty_ndjson)
    node_row = json.dumps(
        {
            "node_key": "dep:dataset",
            "bundle_slug": "dep",
            "okf_type": "Dataset",
            "title": "Deprecated",
            "status": "deprecated",
            "tags": ["TLP:CLEAR"],
            "doc_pack": "packs/docs-dict.json",
        }
    ).encode("utf-8")
    pack_dict_bytes = json.dumps({"items": {}}).encode("utf-8")
    alt_manifest = json.dumps(
        {
            "catalog_format_version": "1.0.0",
            "tables": {
                "bundle_summaries": {"ndjson": "t/b.ndjson", "sha256": empty_sha},
                "catalog_nodes": {"ndjson": "t/n.ndjson", "sha256": _sha256_str(node_row)},
                "catalog_edges": {"ndjson": "t/e.ndjson", "sha256": empty_sha},
                "catalog_variables": {"ndjson": "t/v.ndjson", "sha256": empty_sha},
            },
            "packs": {
                "docs": {
                    "packs/docs-dict.json": {"sha256": _sha256_str(pack_dict_bytes)},
                }
            },
        }
    ).encode("utf-8")

    srv = _FixtureServer(
        {
            "/badver/catalog_manifest.json": (200, bad_ver_manifest, {}),
            "/notbl/catalog_manifest.json": (200, missing_tbl_manifest, {}),
            "/wk/.well-known/odkn.json": (200, wk_doc, {}),
            "/wk/alt_manifest.json": (200, alt_manifest, {}),
            "/wk/t/b.ndjson": (200, empty_ndjson, {}),
            "/wk/t/n.ndjson": (200, node_row, {}),
            "/wk/t/e.ndjson": (200, empty_ndjson, {}),
            "/wk/t/v.ndjson": (200, empty_ndjson, {}),
            "/wk/packs/docs-dict.json": (200, pack_dict_bytes, {}),
            "/loop/a": (302, b"", {"Location": "/loop/a"}),
            "/noloc": (302, b"", {}),
        }
    )
    client = SafeHTTPClient(allow_insecure_http=True, allow_loopback=True, max_redirects=2)
    adapter = CatalogExportAdapter(client)
    try:
        base_host = f"http://127.0.0.1:{srv.port}"
        with pytest.raises(CatalogExportError):
            adapter.fetch_index(f"{base_host}/badver")
        with pytest.raises(CatalogExportError):
            adapter.fetch_index(f"{base_host}/notbl")

        snap = adapter.fetch_index(f"{base_host}/wk")
        assert snap is not None
        parsed_nodes = parse_nodes_from_snapshot(snap.to_storage_dict())
        assert len(parsed_nodes) == 1
        # Deprecated status rejected
        with pytest.raises(CatalogExportError):
            adapter.fetch_and_verify_concept_pack(
                snap.to_storage_dict(),
                parsed_nodes[0],
                trust_mode="https_manifest_pinned",
                trusted_pubkeys=[],
            )
        # Missing item in dict-keyed pack rejected
        active_node = parsed_nodes[0].__class__(**{**parsed_nodes[0].__dict__, "status": "active"})
        with pytest.raises(CatalogExportError):
            adapter.fetch_and_verify_concept_pack(
                snap.to_storage_dict(),
                active_node,
                trust_mode="https_manifest_pinned",
                trusted_pubkeys=[],
            )
        # Redirect loop and missing Location rejected
        with pytest.raises(HTTPTransportError):
            client.fetch_bytes(f"{base_host}/loop/a", max_bytes=1024)
        with pytest.raises(HTTPTransportError):
            client.fetch_bytes(f"{base_host}/noloc", max_bytes=1024)
    finally:
        client.close()
        srv.close()


def test_catalog_export_helpers_and_limits() -> None:
    from ckanext.odkn.ingest.adapters.catalog_export import (
        _extract_distributions,
        _parse_ndjson_bytes,
        _resolve_node_tlp,
    )

    with pytest.raises(CatalogExportError):
        _parse_ndjson_bytes(b"\xff\xfe", "bad.ndjson")
    with pytest.raises(CatalogExportError):
        _parse_ndjson_bytes(b"{bad json\n", "bad.ndjson")
    with pytest.raises(CatalogExportError):
        _parse_ndjson_bytes(b"[1, 2]\n", "bad.ndjson")

    assert _resolve_node_tlp({"tlp": "TLP:CLEAR", "tags": ["TLP:GREEN"]}) is None
    assert _resolve_node_tlp({"access_tier_hint": "L2"}) is None
    assert _resolve_node_tlp({"odkn_tlp": "TLP:AMBER"}) == "TLP:AMBER"

    dists = _extract_distributions(
        {
            "x-odkn": {
                "distributions": [
                    {"ref": "https://cdn.example/a.zip", "size": "128"},
                    {"ref": "https://cdn.example/b.csv"},
                    {"ref": "https://cdn.example/c.parquet"},
                    {"ref": "https://cdn.example/d.json"},
                    {"ref": "https://cdn.example/e.bin"},
                    {"path": "local/f.dat"},
                ]
            }
        }
    )
    assert [d.format_label for d in dists] == ["ZIP", "CSV", "PARQUET", "JSON", "BIN", "BIN"]
    assert dists[0].byte_size == 128
    assert dists[0].is_external_url is True
    assert dists[-1].is_external_url is False

    # Test pinned attributions_index.json, max_pack_bytes ceiling, and invalid trust_mode
    empty_ndjson = b""
    empty_sha = _sha256_str(empty_ndjson)
    node_row = json.dumps(
        {
            "node_key": "big:dataset",
            "bundle_slug": "big",
            "okf_type": "Dataset",
            "title": "Big",
            "status": "active",
            "tags": ["TLP:CLEAR"],
            "publishers": [{"acronym": "INE"}],
            "doc_pack": "packs/docs-big.json",
        }
    ).encode("utf-8")
    attrs_bytes = json.dumps({"attributions": {"ine": {"name": "INE"}}}).encode("utf-8")
    big_pack = json.dumps(
        {"items": {"big:dataset": {"title": "Big", "description": "x" * 2048}}}
    ).encode("utf-8")
    mf_bytes = json.dumps(
        {
            "catalog_format_version": "1.1",
            "tables": {
                "bundle_summaries": {"ndjson": "t/b.ndjson", "sha256": empty_sha},
                "catalog_nodes": {"ndjson": "t/n.ndjson", "sha256": _sha256_str(node_row)},
                "catalog_edges": {"ndjson": "t/e.ndjson", "sha256": empty_sha},
                "catalog_variables": {"ndjson": "t/v.ndjson", "sha256": empty_sha},
            },
            "attributions_index": {"path": "attributions_index.json", "sha256": _sha256_str(attrs_bytes)},
            "packs": {"docs": [{"path": "packs/docs-big.json", "sha256": _sha256_str(big_pack)}]},
        }
    ).encode("utf-8")

    srv = _FixtureServer(
        {
            "/lim/catalog_manifest.json": (200, mf_bytes, {}),
            "/lim/t/b.ndjson": (200, empty_ndjson, {}),
            "/lim/t/n.ndjson": (200, node_row, {}),
            "/lim/t/e.ndjson": (200, empty_ndjson, {}),
            "/lim/t/v.ndjson": (200, empty_ndjson, {}),
            "/lim/attributions_index.json": (200, attrs_bytes, {}),
            "/lim/packs/docs-big.json": (200, big_pack, {}),
        }
    )
    client = SafeHTTPClient(allow_insecure_http=True, allow_loopback=True)
    adapter = CatalogExportAdapter(client, max_pack_bytes=512)
    try:
        base_url = f"http://127.0.0.1:{srv.port}/lim"
        snap = adapter.fetch_index(base_url)
        assert snap is not None
        parsed_nodes = parse_nodes_from_snapshot(snap.to_storage_dict())
        assert "INE" in parsed_nodes[0].publishers

        # Exceeds max_pack_bytes=512 on download
        with pytest.raises(CatalogExportError):
            adapter.fetch_and_verify_concept_pack(
                snap.to_storage_dict(),
                parsed_nodes[0],
                trust_mode="https_manifest_pinned",
                trusted_pubkeys=[],
            )
        # Unsupported trust_mode fails closed
        adapter2 = CatalogExportAdapter(client, max_pack_bytes=1_000_000)
        with pytest.raises(CatalogExportError):
            adapter2.fetch_and_verify_concept_pack(
                snap.to_storage_dict(),
                parsed_nodes[0],
                trust_mode="invalid_mode",
                trusted_pubkeys=[],
            )
    finally:
        client.close()
        srv.close()
