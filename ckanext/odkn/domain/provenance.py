"""Pure domain helpers for ODKN origin mode and immutable forked lineage (zero CKAN imports)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ckanext.odkn.domain.models import CrossDatasetRef

ORIGIN_MODE_LOCAL = "local"
ORIGIN_MODE_MIRRORED = "mirrored"
ORIGIN_MODE_FORKED = "forked"

VALID_ORIGIN_MODES = frozenset(
    {ORIGIN_MODE_LOCAL, ORIGIN_MODE_MIRRORED, ORIGIN_MODE_FORKED}
)

PROVENANCE_EXTRA_KEYS = (
    "odkn_origin_mode",
    "odkn_upstream_uri",
    "odkn_fork_lineage",
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ForkLineage:
    """Immutable upstream derivation record frozen on a forked CKAN dataset."""

    ref: str
    sha256: str
    upstream_tlp: str
    relation: str = "prov:wasDerivedFrom"
    standard: str | None = None
    engine: str | None = None
    job: str | None = None
    repository: str | None = None

    def to_dict(self) -> dict[str, str]:
        data: dict[str, str] = {
            "relation": self.relation or "prov:wasDerivedFrom",
            "ref": self.ref,
            "sha256": self.sha256,
            "upstream_tlp": self.upstream_tlp,
        }
        if self.standard:
            data["standard"] = self.standard
        if self.engine:
            data["engine"] = self.engine
        if self.job:
            data["job"] = self.job
        if self.repository:
            data["repository"] = self.repository
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    def to_cross_dataset_ref(self) -> CrossDatasetRef:
        return CrossDatasetRef(
            kind="lineage",
            target_ref=self.ref,
            predicate_or_relation=self.relation or "prov:wasDerivedFrom",
            standard=self.standard,
            engine=self.engine,
            job=self.job,
            repository=self.repository,
            sha256=self.sha256,
        )


def _read_pkg_field(pkg_dict: Mapping[str, Any] | None, key: str) -> Any:
    """Read a provenance field from `extras` first, falling back to top-level key."""
    if not isinstance(pkg_dict, Mapping):
        return None
    raw_extras = pkg_dict.get("extras")
    if isinstance(raw_extras, list):
        for item in raw_extras:
            if (
                isinstance(item, Mapping)
                and str(item.get("key") or "") == key
                and not item.get("deleted")
            ):
                val = item.get("value")
                if val is not None and str(val).strip() != "":
                    return val
    elif isinstance(raw_extras, Mapping):
        val = raw_extras.get(key)
        if val is not None and str(val).strip() != "":
            return val
    top_val = pkg_dict.get(key)
    if top_val is not None and str(top_val).strip() != "":
        return top_val
    return None


def get_origin_mode(pkg_dict: Mapping[str, Any] | None) -> str:
    """Return canonical origin mode (`local`, `mirrored`, or `forked`) for a package dict."""
    raw = str(_read_pkg_field(pkg_dict, "odkn_origin_mode") or "").strip().lower()
    if raw in VALID_ORIGIN_MODES:
        return raw
    return ORIGIN_MODE_LOCAL


def get_upstream_uri(pkg_dict: Mapping[str, Any] | None) -> str:
    """Return stored `odkn_upstream_uri` or empty string."""
    return str(_read_pkg_field(pkg_dict, "odkn_upstream_uri") or "").strip()


def is_tracked_mirrored_package(pkg_dict: Mapping[str, Any] | None) -> bool:
    """Return True iff the package is a read-only tracked mirror (`odkn_origin_mode == 'mirrored'`)."""
    return get_origin_mode(pkg_dict) == ORIGIN_MODE_MIRRORED


def is_forked_package(pkg_dict: Mapping[str, Any] | None) -> bool:
    """Return True iff the package was forked from an upstream ODKN concept."""
    return get_origin_mode(pkg_dict) == ORIGIN_MODE_FORKED


def parse_fork_lineage(raw: Any) -> ForkLineage | None:
    """Parse and validate an `odkn_fork_lineage` JSON string or mapping into `ForkLineage`."""
    if raw is None:
        return None
    obj: Any = raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"Invalid odkn_fork_lineage JSON: {exc}") from exc
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        try:
            obj = json.loads(cleaned)
        except Exception as exc:
            raise ValueError(f"Invalid odkn_fork_lineage JSON: {exc}") from exc

    if not isinstance(obj, Mapping):
        raise ValueError("odkn_fork_lineage must be a JSON object")

    ref = str(obj.get("ref") or "").strip()
    sha256 = str(obj.get("sha256") or "").strip().lower()
    upstream_tlp = str(obj.get("upstream_tlp") or "").strip()
    relation = str(obj.get("relation") or "prov:wasDerivedFrom").strip() or "prov:wasDerivedFrom"

    if not ref:
        raise ValueError("odkn_fork_lineage.ref is required")
    if not _SHA256_RE.match(sha256):
        raise ValueError("odkn_fork_lineage.sha256 must be a 64-character lowercase hex digest")
    if not upstream_tlp:
        raise ValueError("odkn_fork_lineage.upstream_tlp is required")

    def _opt_str(name: str) -> str | None:
        val = str(obj.get(name) or "").strip()
        return val or None

    return ForkLineage(
        ref=ref,
        sha256=sha256,
        upstream_tlp=upstream_tlp,
        relation=relation,
        standard=_opt_str("standard"),
        engine=_opt_str("engine"),
        job=_opt_str("job"),
        repository=_opt_str("repository"),
    )


def extract_fork_lineage(pkg_dict: Mapping[str, Any] | None) -> ForkLineage | None:
    """Extract and parse `odkn_fork_lineage` from a CKAN package dict (returns None if absent/invalid)."""
    raw = _read_pkg_field(pkg_dict, "odkn_fork_lineage")
    if raw is None:
        return None
    try:
        return parse_fork_lineage(raw)
    except ValueError:
        return None


def fork_lineage_to_cross_ref(pkg_dict: Mapping[str, Any] | None) -> CrossDatasetRef | None:
    """Convert frozen `odkn_fork_lineage` on `pkg_dict` into a `CrossDatasetRef`, if present."""
    lineage = extract_fork_lineage(pkg_dict)
    return lineage.to_cross_dataset_ref() if lineage is not None else None
