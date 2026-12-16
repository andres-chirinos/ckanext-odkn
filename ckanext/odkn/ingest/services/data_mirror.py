"""Anti-SSRF local data-file mirroring into CKAN FileStore with safe pointer fallback."""

from __future__ import annotations

import hashlib
import mimetypes
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from ckanext.odkn.ingest.adapters.http_client import HTTPTransportError, SafeHTTPClient, SSRFError
from ckanext.odkn.ingest.domain.models import UpstreamDistribution

STORAGE_MODE_LOCAL_COPY = "local_copy"
STORAGE_MODE_EXTERNAL_POINTER = "external_pointer"

_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_CONTENT_DISP_FILENAME_RE = re.compile(
    r"""filename\*?=(?:UTF-8''|"?)([^";\r\n]+)"?""",
    re.IGNORECASE,
)
_FORMAT_TO_EXT: dict[str, str] = {
    "CSV": ".csv",
    "TSV": ".tsv",
    "JSON": ".json",
    "GEOJSON": ".geojson",
    "PARQUET": ".parquet",
    "ZIP": ".zip",
    "XLSX": ".xlsx",
    "PDF": ".pdf",
    "XML": ".xml",
    "TXT": ".txt",
}
_FORMAT_TO_MIME: dict[str, str] = {
    "CSV": "text/csv",
    "TSV": "text/tab-separated-values",
    "JSON": "application/json",
    "GEOJSON": "application/geo+json",
    "PARQUET": "application/vnd.apache.parquet",
    "ZIP": "application/zip",
    "XLSX": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "PDF": "application/pdf",
    "XML": "application/xml",
    "TXT": "text/plain",
}
_HTML_PREFIXES = (b"<!doctype html", b"<html", b"<!--")


@dataclass(frozen=True)
class MirroredDistribution:
    """Resolved distribution ready for CKAN FileStore upload or external pointer projection."""

    distribution: UpstreamDistribution
    storage_mode: str  # "local_copy" | "external_pointer"
    display_name: str
    filename: str
    format_label: str
    mimetype: str
    sha256: str | None
    byte_size: int | None
    raw_bytes: bytes | None = None
    mirror_note: str = ""


def _parse_content_disposition_filename(header: str) -> str:
    if not header:
        return ""
    match = _CONTENT_DISP_FILENAME_RE.search(header)
    if not match:
        return ""
    raw = urllib.parse.unquote(match.group(1).strip().strip('"').strip("'"))
    # Strip any directory segments defensively
    return raw.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].strip()


def infer_distribution_name_and_format(
    dist: UpstreamDistribution,
    idx: int,
    *,
    content_type: str = "",
    content_disposition: str = "",
    final_url: str = "",
) -> tuple[str, str, str, str]:
    """Return `(display_name, filename, format_label, mimetype)` for a distribution."""
    ref = final_url or dist.ref or ""
    parsed = urllib.parse.urlparse(ref)
    query = urllib.parse.parse_qs(parsed.query)

    fmt = (dist.format_label or "").strip().upper()
    ct_base = content_type.split(";", 1)[0].strip().lower() if content_type else ""
    if fmt in ("", "BIN"):
        out_param = (query.get("output") or query.get("format") or [""])[0].strip().lower()
        if out_param in ("csv", "tsv", "json", "xlsx", "pdf"):
            fmt = out_param.upper()
        elif "csv" in ct_base:
            fmt = "CSV"
        elif "tab-separated" in ct_base:
            fmt = "TSV"
        elif "geo+json" in ct_base:
            fmt = "GEOJSON"
        elif "json" in ct_base:
            fmt = "JSON"
        elif "zip" in ct_base:
            fmt = "ZIP"
        elif "parquet" in ct_base:
            fmt = "PARQUET"
        elif "spreadsheetml" in ct_base:
            fmt = "XLSX"
        elif "pdf" in ct_base:
            fmt = "PDF"
        elif "xml" in ct_base:
            fmt = "XML"
        else:
            fmt = fmt or "BIN"

    ext = _FORMAT_TO_EXT.get(fmt, "")
    cd_name = _parse_content_disposition_filename(content_disposition)
    path_seg = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1]).strip() if parsed.path else ""
    if path_seg.lower() in ("", "pub", "download", "export", "raw"):
        path_seg = ""

    gid = (query.get("gid") or [""])[0].strip()
    if cd_name:
        base_filename = cd_name
    elif path_seg:
        base_filename = path_seg
    elif gid and ext:
        base_filename = f"hoja-{gid}{ext}"
    elif dist.title:
        base_filename = f"{dist.title[:60]}{ext}"
    else:
        base_filename = f"recurso-{idx}{ext or '.bin'}"

    safe_filename = _SAFE_FILENAME_RE.sub("_", base_filename).strip("._") or f"recurso-{idx}{ext}"
    if ext and not safe_filename.lower().endswith(ext):
        safe_filename = f"{safe_filename}{ext}"
    if len(safe_filename) > 120:
        stem, dot, suf = safe_filename.rpartition(".")
        safe_filename = f"{stem[:100]}{dot}{suf}" if dot else safe_filename[:120]

    display_name = dist.title.strip()
    if not display_name:
        if path_seg:
            display_name = path_seg
        elif cd_name:
            display_name = cd_name
        elif gid and fmt:
            display_name = f"Tabla {idx} (gid {gid}, {fmt})"
        else:
            display_name = f"Recurso {idx} ({fmt})"

    mimetype = ct_base or (
        dist.media_type
        if dist.media_type and dist.media_type != "application/octet-stream"
        else _FORMAT_TO_MIME.get(fmt) or mimetypes.guess_type(safe_filename)[0] or "application/octet-stream"
    )
    return display_name, safe_filename, fmt, mimetype


def _looks_like_html_payload(content_type: str, payload: bytes) -> bool:
    ct_base = content_type.split(";", 1)[0].strip().lower()
    if ct_base in ("text/html", "application/xhtml+xml"):
        return True
    head = payload[:256].lstrip().lower()
    return any(head.startswith(prefix) for prefix in _HTML_PREFIXES)


def fetch_distribution_for_mirror(
    dist: UpstreamDistribution,
    idx: int,
    *,
    http_client: SafeHTTPClient | None,
    mirror_data_mode: str = "auto",
    max_resource_bytes: int = 26_214_400,
) -> MirroredDistribution:
    """Download an external distribution safely for local FileStore storage, or fall back to pointer."""
    display_name, filename, fmt, mimetype = infer_distribution_name_and_format(dist, idx)

    if mirror_data_mode == "pointer_only" or http_client is None or not dist.is_external_url or not dist.ref:
        return MirroredDistribution(
            distribution=dist,
            storage_mode=STORAGE_MODE_EXTERNAL_POINTER,
            display_name=display_name,
            filename=filename,
            format_label=fmt,
            mimetype=mimetype,
            sha256=dist.sha256,
            byte_size=dist.byte_size,
            raw_bytes=None,
            mirror_note=(
                "Configurado como enlace externo (sin descarga local)."
                if mirror_data_mode == "pointer_only"
                else ""
            ),
        )

    if dist.byte_size is not None and dist.byte_size > max_resource_bytes:
        limit_mb = max_resource_bytes / (1024 * 1024)
        return MirroredDistribution(
            distribution=dist,
            storage_mode=STORAGE_MODE_EXTERNAL_POINTER,
            display_name=display_name,
            filename=filename,
            format_label=fmt,
            mimetype=mimetype,
            sha256=dist.sha256,
            byte_size=dist.byte_size,
            raw_bytes=None,
            mirror_note=f"Supera el límite local de copia ({limit_mb:.0f} MiB); se mantiene como enlace externo.",
        )

    try:
        fetched = http_client.fetch_bytes(
            dist.ref,
            max_bytes=max_resource_bytes,
            expected_sha256=dist.sha256,
        )
    except SSRFError as exc:
        return MirroredDistribution(
            distribution=dist,
            storage_mode=STORAGE_MODE_EXTERNAL_POINTER,
            display_name=display_name,
            filename=filename,
            format_label=fmt,
            mimetype=mimetype,
            sha256=dist.sha256,
            byte_size=dist.byte_size,
            raw_bytes=None,
            mirror_note=f"Enlace bloqueado por política anti-SSRF ({exc}); se mantiene como referencia externa.",
        )
    except HTTPTransportError as exc:
        reason = str(exc)
        if "exceeded max_bytes" in reason:
            limit_mb = max_resource_bytes / (1024 * 1024)
            note = f"El archivo supera el límite de copia local ({limit_mb:.0f} MiB); se mantiene como enlace externo."
        elif "SHA-256 mismatch" in reason:
            note = "El hash SHA-256 del archivo remoto no coincide con el declarado; no se copió localmente."
        elif exc.status_code in (401, 403):
            note = "El origen requiere autenticación o bloqueó la descarga automática; se mantiene como enlace externo."
        else:
            note = "No se pudo descargar automáticamente desde el origen; se mantiene como enlace externo."
        return MirroredDistribution(
            distribution=dist,
            storage_mode=STORAGE_MODE_EXTERNAL_POINTER,
            display_name=display_name,
            filename=filename,
            format_label=fmt,
            mimetype=mimetype,
            sha256=dist.sha256,
            byte_size=dist.byte_size,
            raw_bytes=None,
            mirror_note=note,
        )

    if not fetched.raw_bytes:
        return MirroredDistribution(
            distribution=dist,
            storage_mode=STORAGE_MODE_EXTERNAL_POINTER,
            display_name=display_name,
            filename=filename,
            format_label=fmt,
            mimetype=mimetype,
            sha256=dist.sha256,
            byte_size=dist.byte_size,
            raw_bytes=None,
            mirror_note="El origen devolvió una respuesta vacía; se mantiene como enlace externo.",
        )

    # Reject HTML login/landing pages masquerading as data files (e.g., Kaggle download redirect)
    if _looks_like_html_payload(fetched.content_type, fetched.raw_bytes):
        return MirroredDistribution(
            distribution=dist,
            storage_mode=STORAGE_MODE_EXTERNAL_POINTER,
            display_name=display_name,
            filename=filename,
            format_label=fmt,
            mimetype=mimetype,
            sha256=dist.sha256,
            byte_size=dist.byte_size,
            raw_bytes=None,
            mirror_note="El enlace apunta a una página web o inicio de sesión (HTML); se mantiene como enlace externo.",
        )

    display_name, filename, fmt, mimetype = infer_distribution_name_and_format(
        dist,
        idx,
        content_type=fetched.content_type,
        content_disposition=fetched.content_disposition,
        final_url=fetched.final_url,
    )
    actual_sha = fetched.sha256 or hashlib.sha256(fetched.raw_bytes).hexdigest()
    return MirroredDistribution(
        distribution=dist,
        storage_mode=STORAGE_MODE_LOCAL_COPY,
        display_name=display_name,
        filename=filename,
        format_label=fmt,
        mimetype=mimetype,
        sha256=actual_sha,
        byte_size=len(fetched.raw_bytes),
        raw_bytes=fetched.raw_bytes,
        mirror_note="Copia local verificada (SHA-256) almacenada en este portal.",
    )


def build_pointer_resource_dict(mirrored: MirroredDistribution) -> dict[str, Any]:
    """Build a CKAN external resource dictionary from a pointer-fallback `MirroredDistribution`."""
    res: dict[str, Any] = {
        "url": mirrored.distribution.ref or "",
        "url_type": "",
        "name": mirrored.display_name,
        "format": mirrored.format_label,
        "mimetype": mirrored.mimetype,
        "odkn_storage_mode": STORAGE_MODE_EXTERNAL_POINTER,
        "odkn_upstream_url": mirrored.distribution.ref or "",
        "odkn_mirror_note": mirrored.mirror_note,
    }
    if mirrored.byte_size is not None:
        res["size"] = mirrored.byte_size
    if mirrored.sha256:
        res["hash"] = mirrored.sha256
        res["sha256"] = mirrored.sha256
    return res
