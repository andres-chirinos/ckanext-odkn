"""Configuration reader and public-key loader for `ckanext.odkn.*` INI keys."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ckanext.odkn.domain.models import PublicKeyEntry
from ckanext.odkn.sdk import ed25519_kid_from_public_pem


@dataclass(frozen=True)
class ODKNConfig:
    """Resolved runtime configuration from CKAN INI settings."""

    site_url: str
    site_title: str
    site_description: str
    base_uri: str
    portal_prefix: str
    did: str
    storage_dir: Path
    static_clear_dir: Path
    static_base_url: str
    signing_key_path: str
    public_keys_json: str
    max_contract_bytes: int
    snapshot_dcat_jsonld: bool
    managed_url_types: tuple[str, ...] = ("upload", "s3", "cloudstorage")
    allow_remote_uploader_fetch: bool = True


def _as_bool(val: Any, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _parse_url_types(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ("upload", "s3", "cloudstorage")
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(x).strip().lower() for x in raw if str(x or "").strip()]
    else:
        tokens = [t.strip().lower() for t in str(raw).replace(",", " ").split() if t.strip()]
    return tuple(dict.fromkeys(tokens)) or ("upload", "s3", "cloudstorage")


def get_ckan_config_dict(override: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    if override is not None:
        return override
    try:
        import ckan.plugins.toolkit as tk

        return cast(Mapping[str, Any], tk.config)
    except Exception:
        return {}


def load_odkn_config(override: Mapping[str, Any] | None = None) -> ODKNConfig:
    """Load and normalize all `ckanext.odkn.*` settings with documented defaults."""
    cfg = get_ckan_config_dict(override)
    site_url = str(cfg.get("ckan.site_url") or "https://portal.odkn.local").rstrip("/")
    site_title = str(cfg.get("ckan.site_title") or "CKAN ODKN Portal")
    site_description = str(
        cfg.get("ckan.site_description")
        or "Open Data Knowledge Network catalog published by CKAN."
    )
    storage_base = Path(str(cfg.get("ckan.storage_path") or "/var/lib/ckan"))

    raw_base_uri = str(cfg.get("ckanext.odkn.base_uri") or f"{site_url}/odkn/")
    if raw_base_uri.startswith("http://"):
        base_uri = "https://" + raw_base_uri[len("http://") :]
    elif not raw_base_uri.startswith("https://"):
        base_uri = f"https://portal.odkn.local/{raw_base_uri.lstrip('/')}"
    else:
        base_uri = raw_base_uri
    if not base_uri.endswith("/"):
        base_uri += "/"

    portal_prefix = str(cfg.get("ckanext.odkn.portal_prefix") or "portal").strip() or "portal"
    did = str(cfg.get("ckanext.odkn.did") or "").strip()
    storage_dir = Path(str(cfg.get("ckanext.odkn.storage_dir") or (storage_base / "odkn")))
    static_clear_dir = Path(
        str(cfg.get("ckanext.odkn.static_clear_dir") or (storage_base / "odkn_static"))
    )
    static_base_url = str(
        cfg.get("ckanext.odkn.static_base_url") or f"{site_url}/odkn/static/current"
    ).rstrip("/")
    signing_key_path = str(cfg.get("ckanext.odkn.signing_key_path") or "").strip()
    public_keys_json = str(cfg.get("ckanext.odkn.public_keys_json") or "").strip()
    max_contract_bytes = int(cfg.get("ckanext.odkn.max_contract_bytes") or 4_194_304)
    snapshot_dcat_jsonld = _as_bool(cfg.get("ckanext.odkn.snapshot_dcat_jsonld"), default=True)
    managed_url_types = _parse_url_types(cfg.get("ckanext.odkn.managed_url_types"))
    allow_remote_uploader_fetch = _as_bool(
        cfg.get("ckanext.odkn.allow_remote_uploader_fetch"), default=True
    )

    return ODKNConfig(
        site_url=site_url,
        site_title=site_title,
        site_description=site_description,
        base_uri=base_uri,
        portal_prefix=portal_prefix,
        did=did,
        storage_dir=storage_dir,
        static_clear_dir=static_clear_dir,
        static_base_url=static_base_url,
        signing_key_path=signing_key_path,
        public_keys_json=public_keys_json,
        max_contract_bytes=max_contract_bytes,
        snapshot_dcat_jsonld=snapshot_dcat_jsonld,
        managed_url_types=managed_url_types,
        allow_remote_uploader_fetch=allow_remote_uploader_fetch,
    )


def load_public_keys(cfg: ODKNConfig) -> list[PublicKeyEntry]:
    """Load configured active and grace-period Ed25519 public keys from `public_keys_json`."""
    if not cfg.public_keys_json:
        return []
    p = Path(cfg.public_keys_json)
    if not p.is_file():
        return []
    raw = json.loads(p.read_text(encoding="utf-8"))
    items = raw.get("keys") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    entries: list[PublicKeyEntry] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        pem = str(item.get("public_key_pem") or "").strip()
        if not pem:
            continue
        derived_kid = ed25519_kid_from_public_pem(pem)
        declared_kid = str(item.get("kid") or derived_kid).strip()
        if declared_kid != derived_kid:
            raise ValueError(
                f"Public key kid mismatch in {p}: declared {declared_kid!r} != {derived_kid!r}"
            )
        roles_raw = item.get("roles")
        roles = (
            tuple(str(r) for r in roles_raw)
            if isinstance(roles_raw, list) and roles_raw
            else (
                "concept_signer",
                "bundle_maintainer",
                "ops_signer",
                "governance_signer",
            )
        )
        not_after = str(item["not_after"]) if item.get("not_after") else None
        entries.append(
            PublicKeyEntry(
                kid=derived_kid,
                public_key_pem=pem + ("\n" if not pem.endswith("\n") else ""),
                roles=roles,
                not_after=not_after,
            )
        )
    return entries
