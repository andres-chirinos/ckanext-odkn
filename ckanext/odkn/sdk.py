"""Internal facade isolating all imports from the `odkn` v0.5.0 Python SDK."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

import odkn
import odkn.attestation as odkn_attestation
import odkn.contracts as odkn_contracts
import odkn.validator as odkn_validator
from odkn import (
    BundleFS,
    ContractField,
    Finding,
    MinTrustProfile,
    NodeTrustConfig,
    ODKNClient,
    Severity,
    TLPLevel,
    default_contract_registry,
    default_profiler_registry,
    generate_manifest,
    is_restricted_tlp,
    load_node_trust_config,
    parse_document,
    parse_tlp,
    render_schema_markdown,
    sign_artifact_ed25519,
    sign_concept_ed25519,
    sign_index_ed25519,
    sign_snapshot_ed25519,
    sort_findings,
    tlp_rank,
)

if odkn.SCHEMA_VERSION != "0.3":
    raise RuntimeError(
        f"Incompatible odkn SCHEMA_VERSION={odkn.SCHEMA_VERSION!r}; expected '0.3'"
    )

ODKN_SDK_VERSION: str = odkn.ODKN_VERSION
ODKN_SCHEMA_VERSION: str = odkn.SCHEMA_VERSION

__all__ = [
    "BundleFS",
    "ContractField",
    "DSSEVerificationResult",
    "Finding",
    "MinTrustProfile",
    "NodeTrustConfig",
    "ODKN_SCHEMA_VERSION",
    "ODKN_SDK_VERSION",
    "Severity",
    "TLPLevel",
    "ed25519_kid_from_public_pem",
    "extract_concept_contract_fields_from_bundle",
    "format_utc_now",
    "generate_ed25519_keypair",
    "get_sdk_info",
    "is_restricted_tlp",
    "load_ed25519_private_key",
    "parse_and_extract_contract",
    "parse_tlp",
    "profile_cached_csvs",
    "render_schema_markdown",
    "sanitize_markdown_ipi",
    "sha256_bytes",
    "sign_dataset_slice",
    "sign_root_bundle",
    "tlp_rank",
    "validate_bundle_dir",
    "verify_dsse_concept_envelopes",
    "write_localpubkey_trust_config",
]

_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->|<!--|-->")
_HIDDEN_UNICODE_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\U000e0000-\U000e007f]"
)
_ED25519_KID_RE = re.compile(r"^ed25519:[0-9a-f]{64}$")


@dataclass(frozen=True)
class DSSEVerificationResult:
    """Outcome of single-concept DSSE envelope verification against pinned Ed25519 keys."""

    verified: bool
    kid: str | None
    payload_sha256: str
    error_code: str | None = None
    reason: str | None = None


def sha256_bytes(data: bytes) -> str:
    """Return lowercase 64-hex SHA-256 digest."""
    return hashlib.sha256(data).hexdigest()


def format_utc_now(now: dt.datetime | None = None) -> str:
    """Return RFC3339 UTC timestamp with Z suffix."""
    ts = now or dt.datetime.now(dt.UTC)
    return odkn_attestation.format_rfc3339_utc(ts)


def get_sdk_info() -> dict[str, str]:
    """Return version metadata for the underlying odkn SDK."""
    return {
        "odkn_sdk_version": ODKN_SDK_VERSION,
        "schema_version": ODKN_SCHEMA_VERSION,
    }


def generate_ed25519_keypair() -> tuple[bytes, bytes, str]:
    """Generate an unencrypted Ed25519 keypair (priv_pem, pub_pem, ed25519:<hex>)."""
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    kid = odkn_attestation.ed25519_key_id(priv)
    return priv_pem, pub_pem, kid


def ed25519_kid_from_public_pem(pub_pem: bytes | str) -> str:
    """Derive canonical ed25519:<pub_hex> key ID from a PEM public key."""
    raw = pub_pem.encode("utf-8") if isinstance(pub_pem, str) else pub_pem
    loaded = serialization.load_pem_public_key(raw)
    if not isinstance(loaded, Ed25519PublicKey):
        raise ValueError("Expected Ed25519 public key PEM")
    pub_raw = loaded.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return f"ed25519:{pub_raw.hex()}"


def load_ed25519_private_key(
    key_path: str | Path,
    *,
    enforce_mode_0400: bool = True,
) -> tuple[Ed25519PrivateKey, str]:
    """Load an Ed25519 PKCS#8 PEM private key, checking 0400 file permissions when required."""
    p = Path(key_path)
    st = os.stat(p, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError(f"Signing key {p} must be a regular file")
    mode = stat.S_IMODE(st.st_mode)
    if enforce_mode_0400 and mode != 0o400:
        raise PermissionError(
            f"Signing key {p} has insecure permissions {oct(mode)}; expected 0o400"
        )
    passphrase_env = os.environ.get("ODKN_KEY_PASSPHRASE")
    password = passphrase_env.encode("utf-8") if passphrase_env else None
    loaded = serialization.load_pem_private_key(p.read_bytes(), password=password)
    if not isinstance(loaded, Ed25519PrivateKey):
        raise ValueError(f"Signing key {p} is not an Ed25519 private key")
    return loaded, odkn_attestation.ed25519_key_id(loaded)


def write_localpubkey_trust_config(
    out_path: str | Path,
    public_key_ids: Sequence[str],
    *,
    entity_type: str = "institution",
) -> NodeTrustConfig:
    """Write and validate a localpubkey NodeTrustConfig YAML file."""
    cleaned: list[str] = []
    for kid in public_key_ids:
        k = kid.strip()
        if not re.fullmatch(r"ed25519:[0-9a-f]{64}", k):
            raise ValueError(f"Invalid Ed25519 key ID {kid!r}; expected ed25519:<64-hex>")
        if k not in cleaned:
            cleaned.append(k)
    if not cleaned:
        raise ValueError("At least one trusted ed25519:<hex> public key ID is required")
    doc = {
        "providers": {
            "localpubkey": {
                "enabled": True,
                "entity_type": entity_type,
                "roles": [
                    "concept_signer",
                    "bundle_maintainer",
                    "ops_signer",
                    "governance_signer",
                ],
                "public_keys": cleaned,
            }
        }
    }
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return load_node_trust_config(target, allow_default_paths=False)


def sanitize_markdown_ipi(text: str) -> tuple[str, bool]:
    """Scrub HTML comments and hidden/bidi Unicode to fixed point and verify clean scan_ipi."""
    current = text.replace("\r\n", "\n").replace("\r", "\n")
    scrubbed = False
    for _ in range(8):
        nxt = _HTML_COMMENT_RE.sub("", current)
        nxt = _HIDDEN_UNICODE_RE.sub("", nxt)
        if nxt != current:
            scrubbed = True
            current = nxt
        else:
            break
    reason = odkn_validator.scan_ipi(current)
    if reason:
        # Strip any residual non-printable control characters except \n and \t
        cleaned = "".join(
            ch for ch in current if ch in ("\n", "\t") or (ord(ch) >= 0x20 and ord(ch) != 0x7F)
        )
        if cleaned != current:
            scrubbed = True
            current = cleaned
        residual = odkn_validator.scan_ipi(current)
        if residual:
            raise ValueError(f"Residual IPI content rejected by odkn.scan_ipi: {residual}")
    return current, scrubbed


def parse_and_extract_contract(
    raw_bytes: bytes,
    rel_path: str,
    *,
    standard_hint: str = "",
    max_bytes: int = 4_194_304,
) -> tuple[str, list[ContractField], Any]:
    """Parse contract bytes safely via odkn and extract normalized ContractFields."""
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"Contract {rel_path} exceeds max_bytes={max_bytes}")
    parsed = odkn_contracts.parse_contract_bytes(raw_bytes, rel_path)
    reg = default_contract_registry()
    adapter = reg.resolve(standard_hint, rel_path, parsed)
    if adapter is None:
        # Infer standard when hint is empty
        if isinstance(parsed, dict):
            if "openapi" in parsed or "swagger" in parsed:
                ver = str(parsed.get("openapi") or parsed.get("swagger") or "3.1.0")
                standard_hint = f"openapi/{ver}"
            elif parsed.get("apiVersion") or parsed.get("kind") == "DataContract":
                ver = str(parsed.get("version") or "3.0.0")
                standard_hint = f"odcs/{ver}"
            elif "resources" in parsed or "fields" in parsed:
                standard_hint = "tableschema/1.0"
        adapter = reg.resolve(standard_hint, rel_path, parsed)
    if adapter is None:
        raise ValueError(f"Unsupported or unrecognized contract schema in {rel_path}")
    inferred_std = standard_hint
    if not inferred_std:
        if isinstance(parsed, dict) and ("openapi" in parsed or "swagger" in parsed):
            inferred_std = f"openapi/{parsed.get('openapi') or parsed.get('swagger') or '3.1.0'}"
        elif "odcs" in rel_path.lower():
            inferred_std = "odcs/3.0.0"
        else:
            inferred_std = "tableschema/1.0"
    mem_bundle = BundleFS(mem_files={rel_path: raw_bytes})
    diags: list[Finding] = []
    fields = adapter.extract_fields(rel_path, parsed, mem_bundle, diagnostics=diags)
    return inferred_std, fields, parsed


def extract_concept_contract_fields_from_bundle(
    bundle_root: str | Path, concept_id: str
) -> list[ContractField]:
    """Extract normalized ContractFields referenced by `<concept_id>.md` inside `bundle_root`."""
    root = Path(bundle_root)
    md_path = root / f"{concept_id}.md"
    if not md_path.is_file():
        return []
    try:
        doc = parse_document(md_path.read_bytes())
        fm = doc.frontmatter or {}
        x_odkn = fm.get("x-odkn") or {}
        contracts = x_odkn.get("contracts") or []
        if isinstance(contracts, dict):
            contracts = [contracts]
        bfs = BundleFS(root)
        reg = default_contract_registry()
        fields: list[ContractField] = []
        for entry in contracts:
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            rel = f"datasets/{str(entry['path']).lstrip('/')}"
            if not bfs.exists(rel):
                rel = str(entry["path"]).lstrip("/")
            if not bfs.exists(rel):
                continue
            raw = bfs.read_bytes(rel)
            parsed = odkn_contracts.parse_contract_bytes(raw, rel)
            std = str(entry.get("standard") or "")
            adapter = reg.resolve(std, rel, parsed)
            if adapter is not None:
                fields.extend(adapter.extract_fields(rel, parsed, bfs))
        return fields
    except Exception:
        return []


def sign_dataset_slice(
    slice_dir: str | Path,
    concept_id: str,
    key_path: str | Path,
    *,
    generation: int = 1,
    enforce_mode_0400: bool = True,
    now: dt.datetime | None = None,
) -> str:
    """Sign concept .md and optional Layer 2 (.access.json) and Layer 3 (.policy.json) sidecars."""
    root = Path(slice_dir)
    priv, kid = load_ed25519_private_key(key_path, enforce_mode_0400=enforce_mode_0400)
    concept_rel = f"{concept_id}.md"
    sign_concept_ed25519(
        root,
        concept_rel,
        priv,
        kid,
        now=now,
        attestation_role="custodian",
        generation=generation,
    )
    access_path = root / ".odkn" / "access" / f"{concept_id}.access.json"
    if access_path.exists():
        sign_artifact_ed25519(
            root,
            concept_id,
            "access",
            priv,
            kid,
            attestation_role="custodian",
            now=now,
            generation=generation,
        )
    policy_path = root / ".odkn" / "policy" / f"{concept_id}.policy.json"
    if policy_path.exists():
        sign_artifact_ed25519(
            root,
            concept_id,
            "policy",
            priv,
            kid,
            attestation_role="curator",
            now=now,
            generation=generation,
        )
    return kid


def sign_root_bundle(
    bundle_dir: str | Path,
    key_path: str | Path,
    *,
    generation: int = 1,
    include_snapshot: bool = False,
    enforce_mode_0400: bool = True,
    now: dt.datetime | None = None,
) -> str:
    """Sign root index.md, optionally snapshot.sig.json, and write .odkn/manifest.json."""
    root = Path(bundle_dir)
    priv, kid = load_ed25519_private_key(key_path, enforce_mode_0400=enforce_mode_0400)
    sign_index_ed25519(root, priv, kid, now=now, generation=generation)
    if include_snapshot:
        sign_snapshot_ed25519(root, priv, kid, generation=generation, now=now)
    manifest_bytes = generate_manifest(BundleFS(root), now=now)
    manifest_dir = root / ".odkn"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / "manifest.json").write_bytes(manifest_bytes)
    return kid


def validate_bundle_dir(
    bundle_dir: str | Path,
    *,
    trust_config_path: str | Path | None = None,
    require_signed: bool = True,
    check_crosswalk: bool = True,
    state_dir: str | Path | None = None,
    now: dt.datetime | None = None,
) -> list[Finding]:
    """Validate and cryptographically verify a bundle directory offline using ODKNClient."""
    node_cfg: NodeTrustConfig | None = None
    if trust_config_path is not None:
        node_cfg = load_node_trust_config(trust_config_path, allow_default_paths=False)
    min_trust = (
        MinTrustProfile.PRODUCTION.value
        if require_signed
        else MinTrustProfile.DISCOVERY.value
    )
    client = ODKNClient(
        min_trust=min_trust,
        node_config=node_cfg,
        state_dir=state_dir,
        allow_default_paths=False,
    )
    findings = client.validate(
        Path(bundle_dir),
        verify=(trust_config_path is not None or require_signed),
        require_signed=require_signed,
        check_crosswalk=check_crosswalk,
        now=now,
    )
    return sort_findings(findings)


def profile_cached_csvs(
    bundle_dir: str | Path,
    concept_csvs: Mapping[str, Sequence[tuple[str, Path, str | None, Sequence[ContractField]]]],
    *,
    max_rows: int = 500_000,
    max_bytes: int = 52_428_800,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Profile cached CSV files into .odkn/drift/<concept_id>.json + _run.json without mutating .md."""
    root = Path(bundle_dir)
    ts = now or dt.datetime.now(dt.UTC)
    checked_at = format_utc_now(ts)
    profiler_reg = default_profiler_registry()
    drift_root = root / ".odkn" / "drift"
    drift_root.mkdir(parents=True, exist_ok=True)

    concepts_checked = 0
    drifted_count = 0
    error_count = 0

    # Find CSV profiler from default registry
    csv_profiler = None
    for candidate_media in ("text/csv",):
        for attr_name in ("resolve", "get"):
            fn = getattr(profiler_reg, attr_name, None)
            if callable(fn):
                try:
                    csv_profiler = fn(candidate_media, "sample.csv") if attr_name == "resolve" else fn("csv")
                except TypeError:
                    continue
                if csv_profiler is not None:
                    break
        if csv_profiler is not None:
            break

    for concept_id, entries in sorted(concept_csvs.items()):
        dist_entries: list[dict[str, Any]] = []
        concept_status = "ok"
        for target_ref, csv_path, expected_sha256, fields in entries:
            raw = csv_path.read_bytes()
            actual_sha = sha256_bytes(raw)
            if expected_sha256 and expected_sha256.lower() != actual_sha:
                concept_status = "drifted"
            observed: dict[str, Any] | None = None
            if csv_profiler is not None and len(raw) <= max_bytes:
                mem_rel = "cached.csv"
                mem_fs = BundleFS(mem_files={mem_rel: raw})
                res = csv_profiler.profile(
                    mem_fs,
                    mem_rel,
                    fields=fields,
                    max_rows=max_rows,
                    max_bytes=max_bytes,
                    now=ts,
                )
                observed = (
                    dict(res.observed_profile)
                    if isinstance(res.observed_profile, Mapping)
                    else None
                )
            dist_entries.append(
                {
                    "target_ref": target_ref,
                    "target_sha256": expected_sha256.lower() if expected_sha256 else None,
                    "probe_sha256": actual_sha,
                    "observed_profile": observed,
                }
            )
        if concept_status == "drifted":
            drifted_count += 1
        concepts_checked += 1
        out_file = drift_root / f"{concept_id}.json"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        drift_doc = {
            "concept_id": concept_id,
            "checked_at": checked_at,
            "status": concept_status,
            "evidence_class": "observed_attestation",
            "distributions": dist_entries,
        }
        out_file.write_text(
            json.dumps(drift_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    heartbeat = {
        "run_at": checked_at,
        "git_main_sha": "0" * 40,
        "concepts_checked": concepts_checked,
        "drifted_count": drifted_count,
        "error_count": error_count,
    }
    (drift_root / "_run.json").write_text(
        json.dumps(heartbeat, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return heartbeat


def _parse_rfc3339_utc(raw: Any) -> dt.datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _dsse_pae(payload_type: str, payload_bytes: bytes) -> bytes:
    pt_bytes = payload_type.encode("utf-8")
    return (
        b"DSSEv1 "
        + str(len(pt_bytes)).encode("ascii")
        + b" "
        + pt_bytes
        + b" "
        + str(len(payload_bytes)).encode("ascii")
        + b" "
        + payload_bytes
    )


def verify_dsse_concept_envelopes(
    envelopes: Sequence[Mapping[str, Any]],
    raw_bytes: bytes,
    trusted_keys: Sequence[Mapping[str, Any]],
    *,
    now: dt.datetime | None = None,
) -> DSSEVerificationResult:
    """Verify concept DSSE envelopes against pinned `ed25519:<64-hex>` keys and raw concept bytes.

    Fail-closed contract (`ODKN-E007`):
    - Rejects empty `raw_bytes`, malformed envelopes, revoked/expired/untrusted keys,
      invalid Ed25519 signatures, or any mismatch with `subject[].digest.sha256`.
    """
    actual_sha = sha256_bytes(raw_bytes) if raw_bytes else ""
    if not raw_bytes:
        return DSSEVerificationResult(
            verified=False,
            kid=None,
            payload_sha256="",
            error_code="ODKN-E007",
            reason="Raw concept bytes are required for DSSE subject digest verification",
        )
    if not envelopes:
        return DSSEVerificationResult(
            verified=False,
            kid=None,
            payload_sha256=actual_sha,
            error_code="ODKN-E007",
            reason="No DSSE envelopes supplied",
        )

    ref_now = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)

    # Index pinned Ed25519 keys with revocation and expiry metadata
    pinned: dict[str, tuple[Ed25519PublicKey, dt.datetime | None, bool]] = {}
    for entry in trusted_keys:
        if not isinstance(entry, Mapping):
            continue
        kid = str(entry.get("kid") or "").strip().lower()
        pub_pem = str(entry.get("public_key_pem") or "").strip()
        if not kid and pub_pem:
            try:
                kid = ed25519_kid_from_public_pem(pub_pem)
            except Exception:
                continue
        if not _ED25519_KID_RE.match(kid):
            continue
        if pub_pem:
            try:
                derived_kid = ed25519_kid_from_public_pem(pub_pem)
            except Exception:
                continue
            if derived_kid != kid:
                continue
        try:
            pub_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(kid[len("ed25519:") :]))
        except ValueError:
            continue
        try:
            not_after = _parse_rfc3339_utc(entry.get("not_after"))
        except ValueError:
            return DSSEVerificationResult(
                verified=False,
                kid=kid,
                payload_sha256=actual_sha,
                error_code="ODKN-E007",
                reason=f"Malformed not_after timestamp on trusted key {kid}",
            )
        revoked = bool(entry.get("revoked", False))
        pinned[kid] = (pub_key, not_after, revoked)

    if not pinned:
        return DSSEVerificationResult(
            verified=False,
            kid=None,
            payload_sha256=actual_sha,
            error_code="ODKN-E007",
            reason="No valid pinned ed25519:<64-hex> trusted keys configured",
        )

    last_reason = "No valid DSSE signature matched a trusted key"
    last_kid: str | None = None

    for raw_entry in envelopes:
        if not isinstance(raw_entry, Mapping):
            last_reason = "Malformed DSSE envelope entry"
            continue
        inner_env = raw_entry.get("envelope")
        env_obj: Mapping[str, Any] = inner_env if isinstance(inner_env, Mapping) else raw_entry
        payload_type = str(env_obj.get("payloadType") or "").strip()
        b64_payload = str(env_obj.get("payload") or "").strip()
        sigs = env_obj.get("signatures")
        if not payload_type or not b64_payload or not isinstance(sigs, list) or not sigs:
            last_reason = "Incomplete DSSE envelope (missing payloadType, payload, or signatures)"
            continue

        try:
            payload_bytes = base64.b64decode(b64_payload, validate=True)
            stmt = json.loads(payload_bytes.decode("utf-8"))
        except Exception as exc:
            last_reason = f"Invalid DSSE payload encoding: {exc}"
            continue

        if not isinstance(stmt, Mapping):
            last_reason = "DSSE payload is not a JSON object"
            continue

        # Enforce subject[].digest.sha256 == sha256(raw_bytes)
        subjects = stmt.get("subject")
        if not isinstance(subjects, list) or not subjects:
            last_reason = "DSSE statement missing subject array"
            continue
        digest_matched = False
        for subj in subjects:
            if not isinstance(subj, Mapping):
                continue
            digest_map = subj.get("digest")
            if isinstance(digest_map, Mapping):
                declared = str(digest_map.get("sha256") or "").strip().lower()
                if declared == actual_sha:
                    digest_matched = True
                    break
        if not digest_matched:
            last_reason = f"DSSE subject sha256 mismatch (expected {actual_sha})"
            continue

        # Check statement-level expiration if present
        predicate = stmt.get("predicate")
        if isinstance(predicate, Mapping) and predicate.get("expires_at"):
            try:
                stmt_exp = _parse_rfc3339_utc(predicate.get("expires_at"))
            except ValueError:
                last_reason = "Malformed DSSE predicate.expires_at timestamp"
                continue
            if stmt_exp is not None and stmt_exp <= ref_now:
                last_reason = "DSSE attestation predicate has expired"
                continue

        pae = _dsse_pae(payload_type, payload_bytes)
        for sig_obj in sigs:
            if not isinstance(sig_obj, Mapping):
                last_reason = "Invalid DSSE signature object"
                continue
            declared_kid = str(sig_obj.get("keyid") or "").strip().lower()
            try:
                sig_bytes = base64.b64decode(str(sig_obj.get("sig") or ""), validate=True)
            except Exception as exc:
                last_reason = f"Invalid DSSE signature base64: {exc}"
                continue

            candidate_kids = (
                [declared_kid]
                if declared_kid and declared_kid in pinned
                else ([] if declared_kid else list(pinned.keys()))
            )
            if not candidate_kids:
                last_kid = declared_kid or None
                last_reason = f"Untrusted signing key {declared_kid!r}"
                continue

            for kid in candidate_kids:
                pub_key, not_after, revoked = pinned[kid]
                try:
                    pub_key.verify(sig_bytes, pae)
                except InvalidSignature:
                    last_kid = kid
                    last_reason = f"Invalid Ed25519 signature for key {kid}"
                    continue

                if revoked:
                    last_kid = kid
                    last_reason = f"Signing key {kid} is revoked"
                    continue
                if not_after is not None and not_after <= ref_now:
                    last_kid = kid
                    last_reason = f"Signing key {kid} expired at {not_after.isoformat()}"
                    continue

                return DSSEVerificationResult(
                    verified=True,
                    kid=kid,
                    payload_sha256=actual_sha,
                    error_code=None,
                    reason=None,
                )

    return DSSEVerificationResult(
        verified=False,
        kid=last_kid,
        payload_sha256=actual_sha,
        error_code="ODKN-E007",
        reason=last_reason,
    )
