"""Unit tests for SSRF-safe local data mirroring, format inference, and UI provenance helpers."""

from __future__ import annotations

import hashlib
from typing import Any

from ckanext.odkn.ingest.adapters.catalog_export import _extract_distributions
from ckanext.odkn.ingest.adapters.http_client import FetchResult, HTTPTransportError, SSRFError
from ckanext.odkn.ingest.domain.models import UpstreamDistribution
from ckanext.odkn.ingest.services.data_mirror import (
    STORAGE_MODE_EXTERNAL_POINTER,
    STORAGE_MODE_LOCAL_COPY,
    build_pointer_resource_dict,
    fetch_distribution_for_mirror,
    infer_distribution_name_and_format,
)


class _StubHTTPClient:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def fetch_bytes(
        self,
        url: str,
        *,
        max_bytes: int,
        etag: str | None = None,
        expected_sha256: str | None = None,
        allow_404: bool = False,
    ) -> FetchResult:
        return self._handler(url, max_bytes=max_bytes, expected_sha256=expected_sha256)


def test_extract_distributions_detects_google_sheets_csv_query_param() -> None:
    pack = {
        "distributions": [
            {
                "url": "https://docs.google.com/spreadsheets/d/e/2PACX/pub?gid=762714425&single=true&output=csv",
            }
        ]
    }
    dists = _extract_distributions(pack)
    assert len(dists) == 1
    assert dists[0].format_label == "CSV"
    display, filename, fmt, mime = infer_distribution_name_and_format(dists[0], 1)
    assert fmt == "CSV"
    assert filename == "hoja-762714425.csv"
    assert "762714425" in display
    assert mime == "text/csv"


def test_fetch_distribution_local_copy_success_and_sha256() -> None:
    csv_bytes = b"col1,col2\n1,2\n"
    digest = hashlib.sha256(csv_bytes).hexdigest()
    dist = UpstreamDistribution(
        ref="https://raw.githubusercontent.com/org/repo/main/reservas.csv",
        path=None,
        media_type="text/csv",
        format_label="CSV",
        byte_size=len(csv_bytes),
        sha256=digest,
        title="",
    )
    stub = _StubHTTPClient(
        lambda url, **kw: FetchResult(
            status_code=200,
            raw_bytes=csv_bytes,
            etag=None,
            sha256=digest,
            bytes_fetched=len(csv_bytes),
            final_url=url,
            content_type="text/csv; charset=utf-8",
            content_disposition='attachment; filename="reservas.csv"',
        )
    )
    res = fetch_distribution_for_mirror(dist, 1, http_client=stub, mirror_data_mode="auto")  # type: ignore[arg-type]
    assert res.storage_mode == STORAGE_MODE_LOCAL_COPY
    assert res.raw_bytes == csv_bytes
    assert res.sha256 == digest
    assert res.filename == "reservas.csv"
    assert res.display_name == "reservas.csv"
    assert res.format_label == "CSV"


def test_fetch_distribution_rejects_html_login_wall_and_falls_back_to_pointer() -> None:
    dist = UpstreamDistribution(
        ref="https://www.kaggle.com/datasets/sociest/anh-dispatch-report/download",
        path=None,
        media_type="application/octet-stream",
        format_label="BIN",
        byte_size=None,
        sha256=None,
        title="",
    )
    html = b"<!DOCTYPE html><html><body>Sign in to Kaggle</body></html>"
    stub = _StubHTTPClient(
        lambda url, **kw: FetchResult(
            status_code=200,
            raw_bytes=html,
            etag=None,
            sha256=hashlib.sha256(html).hexdigest(),
            bytes_fetched=len(html),
            final_url="https://www.kaggle.com/account/login",
            content_type="text/html; charset=utf-8",
        )
    )
    res = fetch_distribution_for_mirror(dist, 1, http_client=stub, mirror_data_mode="auto")  # type: ignore[arg-type]
    assert res.storage_mode == STORAGE_MODE_EXTERNAL_POINTER
    assert res.raw_bytes is None
    assert "HTML" in res.mirror_note
    ptr = build_pointer_resource_dict(res)
    assert ptr["url_type"] == ""
    assert ptr["odkn_storage_mode"] == STORAGE_MODE_EXTERNAL_POINTER
    assert ptr["odkn_upstream_url"] == dist.ref


def test_fetch_distribution_pointer_only_and_oversize_and_errors() -> None:
    dist = UpstreamDistribution(
        ref="https://example.org/huge.csv",
        path=None,
        media_type="text/csv",
        format_label="CSV",
        byte_size=50_000_000,
        sha256=None,
        title="Archivo grande",
    )
    # 1. pointer_only mode skips network
    r_ptr = fetch_distribution_for_mirror(dist, 1, http_client=None, mirror_data_mode="pointer_only")
    assert r_ptr.storage_mode == STORAGE_MODE_EXTERNAL_POINTER

    # 2. declared byte_size above cap skips download
    stub_never = _StubHTTPClient(lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not fetch")))
    r_big = fetch_distribution_for_mirror(
        dist,
        1,
        http_client=stub_never,  # type: ignore[arg-type]
        mirror_data_mode="auto",
        max_resource_bytes=1_000_000,
    )
    assert r_big.storage_mode == STORAGE_MODE_EXTERNAL_POINTER
    assert "límite" in r_big.mirror_note

    # 3. SSRF error falls back cleanly
    small_dist = UpstreamDistribution(
        ref="https://example.org/data.csv",
        path=None,
        media_type="text/csv",
        format_label="CSV",
        byte_size=None,
        sha256=None,
        title="",
    )
    stub_ssrf = _StubHTTPClient(lambda *a, **kw: (_ for _ in ()).throw(SSRFError("private IP")))
    r_ssrf = fetch_distribution_for_mirror(small_dist, 1, http_client=stub_ssrf)  # type: ignore[arg-type]
    assert r_ssrf.storage_mode == STORAGE_MODE_EXTERNAL_POINTER
    assert "anti-SSRF" in r_ssrf.mirror_note

    # 4. HTTP 401 falls back cleanly
    stub_401 = _StubHTTPClient(
        lambda *a, **kw: (_ for _ in ()).throw(HTTPTransportError("HTTP 401", status_code=401, is_transport=False))
    )
    r_401 = fetch_distribution_for_mirror(small_dist, 1, http_client=stub_401)  # type: ignore[arg-type]
    assert r_401.storage_mode == STORAGE_MODE_EXTERNAL_POINTER
    assert "autenticación" in r_401.mirror_note
