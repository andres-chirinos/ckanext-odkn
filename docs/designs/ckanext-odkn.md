# `ckanext-odkn`: CKAN 2.11 Extension for Open Data Knowledge Network (ODKN v0.3)

*   **Author:** Andres Chirinos (@andres-chirinos)
*   **Status:** Approved
*   **Date:** 2026-12-06

--------------------------------------------------------------------------------

## Overview

`ckanext-odkn` is a CKAN 2.11 extension (Python 3.11) built on the [`odkn` PyPI package](https://pypi.org/project/odkn/) (`odkn>=0.5.0,<0.6.0`, from [`github.com/andres-chirinos/odkn`](https://github.com/andres-chirinos/odkn)) that turns a CKAN portal into a cryptographically verifiable publisher of Open Data Knowledge Network (ODKN `SCHEMA_VERSION = "0.3"`) bundles over Open Knowledge Format (OKF v0.3).

CKAN remains the system of record for dataset management, users, organizations, API tokens, and native access control. `ckanext-odkn` adds three capabilities on top of CKAN:

1.  **Data-contract authority inside CKAN:** Defines and enriches dataset contracts (`x-odkn.contracts[]`, ODCS, SLAs, lineage, SKOS relations) and TLP tags (`tags[]`), synthesizing missing schema details from active CKAN extensions (`ckanext-datastore`, attached `odcs.yaml` / `datapackage.json`, and optional `ckanext-validation`).
2.  **Unified standards discovery and routing:** Detects loaded CKAN standard extensions (`ckanext-dcat`, `ckanext-scheming`, `ckanext-datastore`, optional `ckanext-validation` and OpenAPI extensions) and exposes an `IODKNStandard` CKAN plugin interface so third-party extensions (`spatial`, `harvest`, `csvtocsvw`, custom plugins) can contribute contract claims, metadata links, and snapshot artifacts without colliding with existing CKAN routes.
3.  **Access-scoped ODKN publishing and mirroring:** Exports verified OKF v0.3 + `x-odkn` bundles filtered strictly by CKAN's native authorization (`tk.check_access`) and symmetric TLP tiers (`TLP:CLEAR`, `TLP:GREEN`, `TLP:AMBER`, `TLP:AMBER+STRICT`), paired with a standalone HTTP mirror CLI (`odkn-ckan-mirror`) and an Nginx reverse proxy serving static `TLP:CLEAR` bundles in front of CKAN.

### Domain Glossary

*   **OKF v0.3 (Open Knowledge Format):** Plain Markdown files with YAML frontmatter organized in a directory hierarchy (`index.md` at the root, concept `.md` files underneath; dot-prefixed directories like `.odkn/` hold detached metadata and sidecars).
*   **ODKN v0.3 (`x-odkn` & `.odkn/`):** A profile over OKF v0.3 (`odkn.SCHEMA_VERSION == "0.3"`). Concept YAML frontmatter uses `x-odkn:` for contracts, distributions, lineage, and SKOS labels/relations, while concept TLP labels live in OKF core `tags[]` (`"TLP:CLEAR"`, `"TLP:AMBER"`, etc.) and bundle TLP ceilings live in root `index.md` (`x-odkn.tlp_ceiling`). Detached sidecars under `.odkn/` hold Layer 2 live service descriptors (`.odkn/access/`), Layer 3 non-authoritative client guardrails (`.odkn/policy/`), origin hashes (`.odkn/origins/`), distribution profiles (`.odkn/drift/`), and Ed25519 DSSE in-toto v1 attestations (`.odkn/attestations/`).
*   **DSSE (Dead Simple Signing Envelope):** A JSON envelope pairing an in-toto Statement v1 payload (`subject[]` binding bundle-relative paths and SHA-256 digests) with Ed25519 signatures (`ed25519:<pub_hex>` key IDs) for offline verification.
*   **Crosswalk (`--check-crosswalk`):** Deterministic verification in `odkn validate` checking that declared fields, identifiers, and types in `x-odkn.contracts[]` align across referenced ODCS, Frictionless Table Schema, OpenAPI, and concept Markdown tables without drift.
*   **`did`, `trust_policy`, and `MinTrustProfile`:** Root `index.md` fields and verifier policy controls in ODKN v0.3. `did` (`did:webvh:...`) identifies the publishing portal; `trust_policy` declares whether the bundle requires full snapshot/index signatures (`signed-required`) or supports per-concept signed slices (`gradual`); `MinTrustProfile` (`DISCOVERY` vs. `PRODUCTION`) configures fail-closed verification strictness in `ODKNClient`.
*   **TLP (Traffic Light Protocol):** FIRST TLP 2.0 labels mapped symmetrically to CKAN dataset visibility: `private=False` permits `TLP:CLEAR` (default, L1 public) or `TLP:GREEN` (L1 community); `private=True` permits `TLP:AMBER` (default, L2 organization-scoped) or `TLP:AMBER+STRICT` (L3 restricted organization-scoped with non-authoritative policy guardrails).
*   **ODCS (`odcs.yaml`) vs. `datapackage.json`:** `odcs.yaml` is an Open Data Contract Standard file describing schema, SLAs, quality rules, and ownership; `datapackage.json` is a Frictionless Data descriptor for tabular resources and Table Schemas.
*   **`euro_dcat_ap_scheming`:** A `ckanext-dcat` v2+ plugin enabling composable `ckanext-scheming` dataset schemas (`ckanext.dcat.schemas:dcat_ap_3.yaml` and `presets.yaml`), which requires `dcat` to load before `scheming_datasets` in `ckan.plugins`.

## The Problem

Public and institutional CKAN portals already manage datasets, organizations, API tokens, and partial standards through separate extensions (`ckanext-dcat` for DCAT-AP/RDF, `ckanext-scheming` for forms, `ckanext-datastore` for tabular schemas and queries). However, three gaps block downstream ODKN systems, institutional mirrors, and AI agents:

1.  **Fragmented contracts and standards:** Contract metadata (column types, SLAs, lineage, SKOS terms, OpenAPI specs) is scattered across `datastore` dictionaries, attached files, and extension-specific endpoints with no unified discovery surface or precedence rules.
2.  **No permission-scoped mirroring:** An external read-only ODKN script can crawl public DCAT URLs, but cannot act as the in-CKAN contract authority, cannot react immediately when a dataset changes from public (`TLP:CLEAR`) to private (`TLP:AMBER`) via single or bulk organization actions, and cannot enforce symmetric visibility invariants aligned with CKAN's internal authorization.
3.  **Tightly coupled runtime and static consumption:** Serving every automated consumer or AI agent directly from synchronous CKAN WSGI workers and PostgreSQL creates unnecessary load on public catalogs, while uncoordinated batch mirrors risk leaking newly privatized datasets or exposing Ed25519 signing keys inside web workers.

**Proposed solution:** Build `ckanext-odkn` as a unidirectional CKAN-to-ODKN extension (`CKAN -> ODKN`) with a unified `IODKNStandard` adapter interface, deterministic contract precedence reusing `odkn` v0.5.0 contract adapters, symmetric CKAN-to-TLP enforcement over native `tk.check_access`, an isolated RQ signing/purge worker, a standalone HTTP mirror CLI (`odkn-ckan-mirror`), and a decoupled Docker Compose reference stack serving static `TLP:CLEAR` bundles in front of CKAN.

## Goals

*   **Valid ODKN v0.3 export:** Every exported bundle (static `TLP:CLEAR` or token-scoped `AMBER`/`AMBER+STRICT`) passes `odkn validate <bundle> --verify --require-signed --trust-config <path> --no-default-trust-config --check-crosswalk` with zero structural, policy, cryptographic, or crosswalk errors.
*   **Deterministic contract authority:** Resolve dataset contracts across explicit stored contracts / attached `odcs.yaml`, attached `datapackage.json`, optional `ckanext-validation` schemas, and `ckanext-datastore` `data_dictionary` using a 4-level precedence hierarchy and machine-readable drift diagnostics.
*   **Unified standards registration:** Implement built-in adapters (`dcat`, `scheming`, `datastore`, plus optional `validation` and `openapi`) and third-party standard plugins through a single `IODKNStandard` CKAN plugin interface detected at runtime via `plugins.plugin_loaded()`, exposing isolated `/odkn/v1/*` and `/.well-known/odkn.json` routes without colliding with `ckanext-dcat`.
*   **Fail-closed access-scoped mirroring:** Enforce symmetric `private` <-> `TLP` invariants and CKAN native `tk.check_access` before any FileStore or DataStore I/O, mask unauthorized private lookups with uniform `404` responses, strip upward-TLP and cross-organization private references before signing, and purge static `TLP:CLEAR` artifacts within `< 5 s` when datasets become private or deleted (including bulk organization actions).
*   **Decoupled mirror CLI and reference deployment:** Provide a stateless HTTP mirror CLI with atomic staged publishing (`releases/<gen> -> current`) and a standalone Docker Compose reference deployment under `deploy/` (CKAN 2.11 on Python 3.11, PostgreSQL, Solr 9, Redis, `odkn-worker`, `xloader-worker`, Nginx).
*   **Operational debuggability:** Provide structured JSON logging (`logging`) and a role-aware `ckan odkn doctor --role web|worker` CLI command reporting loaded extensions, plugin load order, `odkn` SDK version, FileStore permissions, and signing key status.

## Non-Goals

*   **Bidirectional ODKN-to-CKAN ingestion:** Importing ODKN bundles back into CKAN is out of scope for v1 (deferred to v2) to avoid N × M semantic loss and conflicts with `ckanext-harvest`.
*   **Replacing CKAN's RBAC engine:** `ckanext-odkn` delegates dataset read access 100% to CKAN's native `tk.check_access` and enforces symmetric `private` <-> `TLP` validation so CKAN's native Solr, DCAT, FileStore, and DataStore isolation applies without parallel RBAC engines.
*   **Overriding core or `ckanext-dcat` routes:** `ckanext-odkn` does not register content negotiation on `/dataset/<id>` or proxy live DataStore SQL queries.
*   **Enterprise HSM/KMS:** `ckanext-odkn` isolates Ed25519 private keys to the background `odkn-worker` container behind `sdk.py`; building a networked KMS is out of scope.
*   **Hard dependency on `ckanext-validation`:** Mainline `ckanext-validation` is unsupported on CKAN 2.11; it is supported strictly as an optional duck-typed adapter tested against mock fixtures, not a required runtime or Compose dependency.

## Open Questions

None.

## Critical User Journeys (CUJs)

### CUJ 1: Publisher Defines and Enriches a Data Contract in CKAN

*   **Given:** A CKAN 2.11 instance with `ckanext-odkn`, `ckanext-scheming`, `ckanext-datastore`, `ckanext-xloader`, and `ckanext-dcat` enabled, and an organization editor with a dataset containing a CSV resource loaded into DataStore.
*   **When:** The editor attaches an `odcs.yaml` contract (or calls `odkn_contract_upsert`, or `xloader` finishes populating DataStore via `datastore_create`).
*   **Then:** `odkn-worker` resolves the canonical contract using its 4-level precedence chain, backfills missing column metadata from `datastore_info`, records any schema drift diagnostics, signs the dataset's `BundleFS` slice with Ed25519 DSSE, and exposes it under `/odkn/v1/datasets/<id>/*`.

### CUJ 2: Worker Publishes Static `TLP:CLEAR` Mirror and External Clients Verify Offline

*   **Given:** A CKAN portal with both public (`TLP:CLEAR`) and organization-private (`TLP:AMBER`) datasets, and Nginx mounted in front of CKAN serving `/odkn/static/*`.
*   **When:** `odkn-worker` materializes public datasets (or an external unauthenticated consumer runs `odkn-ckan-mirror sync` with a pinned `--trusted-pubkey`).
*   **Then:** Only `TLP:CLEAR` datasets (with higher-TLP and private cross-references stripped prior to signing) are signed by `odkn-worker` (`index.sig.json` + `snapshot.sig.json`), validated, and atomically swapped (`releases/<gen> -> current`) on `/odkn/static/*`; external `odkn-ckan-mirror` clients download and verify the bundle offline with zero private keys.

### CUJ 3: Authorized Entity Copies Access-Scoped Restricted Datasets

*   **Given:** An external system or institutional mirror holding a CKAN API token belonging to a user in Organization A with access to specific `private=True` (`TLP:AMBER` / `TLP:AMBER+STRICT`) datasets, plus the portal's pinned `ed25519:<pub_hex>` public key.
*   **When:** The consumer runs `odkn-ckan-mirror sync --token-env CKAN_API_TOKEN --trusted-pubkey ed25519:<hex> [--include-data]`.
*   **Then:** `ckanext-odkn` evaluates `tk.check_access('package_show', ...)` before any FileStore or DataStore I/O, returns uniform `404` for unauthorized private dataset IDs, serves pre-signed dataset slices (including `.odkn/policy/<id>.policy.json`) and the pre-signed tier-ceiling root `index.md` (`trust_policy: "gradual"`), and `odkn-ckan-mirror` produces a local bundle passing `odkn validate <bundle> --verify --require-signed --trust-config <path> --no-default-trust-config --check-crosswalk`.

### CUJ 4: Dataset Reclassification or Bulk Privatization Purges Static `TLP:CLEAR` Exposure

*   **Given:** A public dataset currently published in the static `TLP:CLEAR` mirror served by Nginx under `/odkn/static/*` (`Cache-Control: public, max-age=60, must-revalidate`).
*   **When:** An organization admin sets `private=True` (accompanied by `odkn_tlp=TLP:AMBER`), deletes the dataset, or runs CKAN's bulk organization `bulk_update_private` / `bulk_update_delete` action.
*   **Then:** `ckanext-odkn`'s controller hook or `@tk.chained_action` wrapper enqueues an immediate job on the high-priority `odkn_purge` queue that removes the dataset from a new static `releases/<gen>` snapshot and flips `current` within `< 5 s` in the reference stack so unauthenticated callers receive `404`.

### CUJ 5: Third-Party Extension Registers a Domain Standard

*   **Given:** A CKAN portal with a third-party extension (e.g., `ckanext-spatial` or `ckanext-csvtocsvw`) that implements `IODKNStandard` (`inherit=True`) loaded after `odkn` in `ckan.plugins`.
*   **When:** `odkn-worker` synthesizes a dataset containing metadata handled by that extension.
*   **Then:** `ckanext-odkn` discovers the plugin via `PluginImplementations(IODKNStandard)`, invokes its typed hooks inside an isolated fault boundary, includes its provenance-tagged claims and links in the dataset slice and `/.well-known/odkn.json`, and logs a structured warning without failing export if the plugin raises an exception.

## Technical Plan (Architecture)

### 1. System Topology and Component Boundaries

`ckanext-odkn` separates web request serving, Ed25519 cryptographic signing, external HTTP mirroring, and reference deployment infrastructure into four bounded components:

```mermaid
flowchart LR
    Consumer["ODKN Consumer / AI Agent"]
    MirrorCLI["HTTP Mirror CLI (odkn-ckan-mirror)"]

    subgraph Proxy["Nginx Reverse Proxy"]
        StaticRoute["/odkn/static/* (public, max-age=60, must-revalidate)"]
        APIRoute["/odkn/v1/*, /.well-known/odkn.json & /api/* (no-store)"]
    end

    subgraph CKANWeb["CKAN 2.11 WSGI Web Workers (No Private Keys)"]
        Blueprint["IBlueprint (/odkn/v1/*, /.well-known/odkn.json)"]
        AuthGate["CKAN Native Auth Gate (tk.check_access)"]
        Actions["IActions (odkn_contract_upsert, odkn_contract_show, odkn_status_show)"]
        Registry["IODKNStandard Registry (dcat, scheming, datastore, ...)"]
        Hooks["IPackageController / IResourceController + @chained_action"]
    end

    subgraph Worker["Isolated RQ Worker: odkn_purge > odkn_signer (Holds Ed25519 Key)"]
        Synth["Contract Synthesizer & Graph/IPI Sanitizer"]
        Signer["odkn v0.5 SDK Adapter (BundleFS Sign + Validate)"]
        Pub["Atomic Static Publisher (releases/gen -> current)"]
    end

    subgraph Storage["Shared State"]
        PG["PostgreSQL + DataStore + Generation Sequence"]
        Redis["Redis (odkn_purge & odkn_signer Queues)"]
        FS["Shared POSIX FileStore (Dataset Slices + Templates)"]
        StaticVol["Static TLP:CLEAR Volume"]
    end

    Consumer --> StaticRoute --> StaticVol
    Consumer --> APIRoute --> Blueprint --> AuthGate --> FS
    MirrorCLI --> APIRoute
    Blueprint --> Actions --> Registry
    Hooks --> Redis --> Synth --> Signer --> FS
    Signer --> Pub --> StaticVol
    CKANWeb --> PG
    Synth --> PG
```

1.  **`ckanext-odkn` Web Extension (WSGI workers — zero private keys):** Owns CKAN `IBlueprint`, `IActions`, `IAuthFunctions`, `IConfigurer`, `IConfigDeclaration`, `IClick`, `ITemplateHelpers`, `IODKNStandard` discovery, 4 scalar pointer fields in `scheming`/`extras`, and read-only streaming of pre-signed immutable dataset slices after `tk.check_access`.
2.  **Isolated RQ Signing & Purge Worker (`ckan jobs worker odkn_purge odkn_signer`):** The sole runtime component with read access to the Ed25519 private key. Dequeues `odkn_purge` strictly ahead of `odkn_signer` so visibility-tightening purges never wait behind bulk catalog harvests. Triggered by dataset/resource hooks and `@tk.chained_action` wrappers (`bulk_update_private`, `bulk_update_public`, `bulk_update_delete`, `datastore_create`, `datastore_delete`).
3.  **Standalone HTTP Mirror CLI (`odkn-ckan-mirror`):** A stateless HTTP client (`requests` + `odkn` SDK, zero `ckan` imports). Authenticates with a CKAN API token, fetches authorized dataset slices and pre-signed tier-ceiling root templates from `/odkn/v1/*`, optionally caches CKAN-hosted resource files (`--include-data`), verifies with `odkn validate`, and flips `releases/<gen> -> current`.
4.  **Standalone Reference Deployment (`deploy/docker-compose.yml`):** Packaged outside the installable Python wheel so `ckanext-odkn` remains portable across any CKAN 2.11 host.

### 2. `odkn` v0.5.0 SDK Reuse & Dependency Boundary

All `odkn` imports are encapsulated in `ckanext/odkn/sdk.py`, pinning `odkn>=0.5.0,<0.6.0` and asserting `odkn.SCHEMA_VERSION == "0.3"` at startup. Instead of reimplementing parsers or value objects, `sdk.py` reuses `odkn` v0.5.0 directly:

*   **Domain & Security Types:** `TLPLevel`, `SecurityClassification`, `parse_tlp`, `tlp_rank`, `is_restricted_tlp`, `MinTrustProfile`, `NodeTrustConfig`, and `scan_ipi` (scrubbing HTML comments and hidden/bidi Unicode before signing so user-authored CKAN `notes` never trigger `ODKN-W006`).
*   **Contract Parsing:** `default_contract_registry()` (`ODCSContractAdapter`, `FrictionlessContractAdapter`, `OpenAPIContractAdapter`), `ContractField`, `parse_contract_bytes` (strict YAML 1.2 Core Schema, 4 MiB cap, alias/depth DoS guards), and `render_schema_markdown`.
*   **Signing, Manifests & Validation:** `sign_concept_ed25519`, `sign_artifact_ed25519`, `sign_index_ed25519`, `sign_snapshot_ed25519`, `generate_manifest`, `DistributionProfiler`, and `ODKNClient`.

### 3. `BundleFS` Slice Persistence, Generation Authority & Contract Precedence

To avoid Solr `StrField` (>32 KB) limits, dual-storage drift, and multi-endpoint blob sprawl:

*   **Scalar pointer fields in `scheming`/`extras`:** Only four small scalar fields live on the CKAN dataset (`ckanext.odkn:schemas/presets.json` when `scheming_datasets` is active, or namespaced `odkn_*` `extras` via one shared storage helper when absent):
    *   `odkn_tlp` (`TLP:CLEAR` | `TLP:GREEN` | `TLP:AMBER` | `TLP:AMBER+STRICT`)
    *   `odkn_profile` (`odkn-v0.3`)
    *   `odkn_slice_sha256` (SHA-256 of the dataset's current pre-signed `slice.tar.gz`)
    *   `odkn_has_odcs` (`true` | `false`)
*   **Immutable `BundleFS` dataset slices & root templates:** Each dataset materialization produces a self-contained `BundleFS`-compatible tree archived atomically under `<ckan.storage_path>/odkn/` using immutable CKAN `package.id` (UUID) for `concept_id = datasets/<package_id>`:

    ```text
    <storage_path>/odkn/
      templates/{clear,green,amber,amber_strict}/   # Pre-signed .gitattributes + index.md + index.sig.json
      datasets/<package_id>/
        releases/<gen>/
          datasets/<package_id>.md                  # OKF v0.3 + x-odkn concept (LF normalized)
          datasets/<package_id>/<asset_name>        # Local contract/snapshot assets (odcs.yaml, dcat.jsonld, ...)
          .odkn/access/<package_id>.access.json     # Layer 2 live DataStore service descriptor + attestation
          .odkn/policy/<package_id>.policy.json     # Layer 3 guardrails (required when TLP >= GREEN, ODKN-E012)
          .odkn/origins/<package_id>.origin.json    # Detached FileStore resource SHA-256 provenance
          .odkn/attestations/...                    # Concept, access, and policy Ed25519 DSSE .sig.json files
        slices/<slice_sha256>.tar.gz                #Deterministic gzip tarball of releases/<gen>/
        latest.json                                 # Atomic pointer (gen, effective_tlp, slice_sha256, modified)
    ```

*   **Monotonic Generation Counter (`GenerationCounterPort`):** In runtime deployments, `odkn-worker` acquires a PostgreSQL transaction advisory lock (`pg_advisory_xact_lock`) and advances an idempotent PostgreSQL sequence (`odkn_generation_seq`) over CKAN's existing SQLAlchemy engine—eliminating NFS `fcntl.flock` hazards while requiring zero ORM tables or Alembic migrations. A `ckan odkn gc --keep-generations 3` CLI command prunes superseded dataset releases, slices, and static snapshots.
*   **4-Level Deterministic Contract Precedence Chain:**
    1.  Explicit contract uploaded via `odkn_contract_upsert` or attached `odcs.yaml` in CKAN FileStore.
    2.  Attached `datapackage.json` in CKAN FileStore.
    3.  Optional duck-typed `ckanext-validation` Frictionless Table Schema (`resource.get("schema")` dict + `resource_validation_show`).
    4.  `ckanext-datastore` `data_dictionary` via `datastore_info` (excluding `_id` and `_full_text`, backfilling missing column metadata only).

    Lower-priority sources backfill missing fields without overwriting higher-priority declarations; conflicts emit structured `drift_diagnostics[]`. Synthesis reads strictly from local CKAN FileStore (`url_type == 'upload'`) and never fetches remote HTTP URLs.

### 4. Unified `IODKNStandard` Plugin Interface, Load Order & Built-in Adapters

Built-in adapters and third-party extensions implement `IODKNStandard` (`ckanext/odkn/interfaces.py`) with typed domain dataclasses:

```python
class IODKNStandard(ckan.plugins.interfaces.Interface):
    def odkn_standard_id(self) -> str: ...
    def odkn_is_available(self) -> bool: ...
    def odkn_extract_contract_claims(self, pkg_dict: dict, context: dict) -> list[ContractClaim]: ...
    def odkn_extract_metadata_links(self, pkg_dict: dict, context: dict) -> list[MetadataLink]: ...
    def odkn_snapshot_artifacts(self, pkg_dict: dict, context: dict) -> list[SnapshotArtifact]: ...
```

*   **Canonical `ckan.plugins` load order:** `envvars image_view text_view datastore xloader dcat scheming_datasets odkn <third_party_odkn_plugins>`. Loading `dcat` before `scheming_datasets` satisfies `euro_dcat_ap_scheming` template/preset resolution; loading `odkn` after core providers ensures `odkn`'s `@tk.chained_action` wrappers intercept `datastore_*` and `bulk_update_*` cleanly; loading third-party `IODKNStandard` plugins after `odkn` lets them override built-in providers by `odkn_standard_id()` with an explicit audit log.
*   **Built-in v1 providers (instantiated internally by `ODKNPlugin`, probing `plugins.plugin_loaded()` at runtime):**
    *   `dcat`: Calls `RDFSerializer().serialize_dataset(pkg_dict, _format='jsonld')` in-process (when `ckanext.odkn.snapshot_dcat_jsonld = true`) and emits `/dataset/<id>.jsonld` and `.ttl` links.
    *   `scheming`: Reads the 4 scalar ODKN fields (`extras` fallback when `scheming_datasets` is disabled) and maps standard catalog metadata (`title`, `notes`, `license_id`, `tags`) to OKF core frontmatter.
    *   `datastore`: Reads `datastore_info` for `datastore_active` resources to synthesize `tableschema/*` contracts in `x-odkn.contracts[]`, and emits live DataStore query endpoints in Layer 2 `.odkn/access/<id>.access.json` (`access_kind: "data-service"`, `conforms_to: "ckan:action-api-3"`, avoiding `ODKN-W003`). Checks `plugins.plugin_loaded('xloader')` for ingestion provenance.
    *   `validation` (optional, unit-tested via mock fixtures): Probes `plugins.plugin_loaded('validation')`, reads dict-valued `resource.get('schema')` and `resource_validation_show({'resource_id': res['id']})`.
    *   `openapi` (optional, unit-tested via mock fixtures): Detects [`ckanext-openapiview`](https://github.com/open-data/ckanext-openapiview) (`view_type == 'openapi_view'` via `resource_view_list`) and [`mjanez/ckanext-openapi`](https://github.com/mjanez/ckanext-openapi) (`openapi` plugin, which requires `scheming_datasets`).

### 5. Symmetric CKAN-to-TLP Mapping, Native RBAC & Graph Sanitization

To prevent visibility split-brain across Solr `package_search`, `ckanext-dcat` `/catalog.*` feeds, and `datastore_search_sql` without building a parallel RBAC engine, `ckanext-odkn` enforces a **symmetric visibility invariant** and delegates all caller read checks to CKAN's native `tk.check_access('package_show', context, {'id': id})`:

| CKAN `private` | Input `odkn_tlp` | Write / Upsert Behavior | Effective Runtime TLP (if legacy DB state) | Static `TLP:CLEAR` Mirror |
| :--- | :--- | :--- | :--- | :--- |
| `False` | Unset or `TLP:CLEAR` | Accepted -> `TLP:CLEAR` (L1) | `TLP:CLEAR` (L1) | Included |
| `False` | `TLP:GREEN` | Accepted -> `TLP:GREEN` (L1 + `.policy.json`) | `TLP:GREEN` (L1) | Excluded (`TLP:CLEAR`-only mirror) |
| `False` | `TLP:AMBER`, `TLP:AMBER+STRICT`, `TLP:RED`, or malformed | **Rejected (`ValidationError`: HTTP `409` Action / `422` Blueprint)** | Quarantined (excluded from `/odkn/*` & static mirror; logs alert) | Excluded (purged) |
| `True` | Unset or `TLP:AMBER` | Accepted -> `TLP:AMBER` (L2 + `.policy.json`) | `TLP:AMBER` (L2) | Excluded (purged) |
| `True` | `TLP:AMBER+STRICT` | Accepted -> `TLP:AMBER+STRICT` (L3 + `.policy.json`) | `TLP:AMBER+STRICT` (L3) | Excluded (purged) |
| `True` | `TLP:CLEAR`, `TLP:GREEN`, `TLP:RED`, or malformed | **Rejected (`ValidationError`: HTTP `409` Action / `422` Blueprint)** | Fail-closed -> `TLP:AMBER+STRICT` (L3; logs security alert) | Excluded (never exported) |

*   **Anti-oracle masking:** Unauthorized requests on `/odkn/v1/*` return an identical `404 Not Found` status code, headers, and JSON body to nonexistent dataset IDs, evaluated via `tk.check_access('package_show', ...)` before any FileStore or DataStore I/O.
*   **URI/CURIE-only cross-dataset links & synthesis-time redaction:** Cross-dataset `x-odkn.lineage[]` and `x-odkn.relations[]` entries are rendered strictly as `https://` IRIs or declared `index.md` CURIEs (never local `path:`, avoiding `ODKN-E003` on subset mirrors). Before signing, `odkn-worker` strips any reference targeting a higher TLP tier or a `private=True` dataset owned by a different CKAN `owner_org`, ensuring one immutable pre-signed slice never leaks cross-organization private IDs.

### 6. HTTP Route Surface & Discovery

All HTTP routes live under isolated `IBlueprint` prefixes and never override `/dataset/<id>`:

*   `GET /.well-known/odkn.json` — Standard ODKN ADR D15 manifest (`odkn.generate_manifest()` conforming to `odkn-manifest.schema.json`, advertising static `TLP:CLEAR` root, `/odkn/v1/status`, and `/odkn/v1/keys/public.json`).
*   `GET /odkn/v1/status` — Server `odkn` package version (`0.5.x`), `schema_version` (`"0.3"`), active `IODKNStandard` IDs, and active `ed25519:<pub_hex>` key IDs.
*   `GET /odkn/v1/keys/public.json` — Active and grace-period Ed25519 public keys (`kid` as `ed25519:<pub_hex>`, PEM, `roles`, `not_after`) compatible with `odkn trust init --local-only`.
*   `GET /odkn/v1/bundle-template?ceiling=<tlp>` — Pre-signed root template tarball (`.gitattributes`, `index.md` with `trust_policy: "gradual"` and `x-odkn.tlp_ceiling`, `.odkn/attestations/index.sig.json`) up to the caller's authorized ceiling.
*   `GET /odkn/v1/catalog/index` — Paginated caller-authorized catalog index (`?since=<iso8601>&cursor=<token>&limit=100`) returning changed `items[]` (`id`, `name`, `metadata_modified`, `effective_tlp`, `slice_sha256`, `resources[]` with CKAN upload SHA-256/size) plus `authorized_ids[]` (complete active ID list on page 1 when `include_authorized_ids=true` for zero-tombstone deletion/privatization reconciliation).
*   `GET /odkn/v1/datasets/<id>/concept` — Pre-materialized OKF v0.3 + `x-odkn` Markdown concept (`text/markdown`).
*   `GET /odkn/v1/datasets/<id>/slice.tar.gz` — Pre-signed immutable `BundleFS` dataset slice tarball.
*   **Headers & link discovery:** `/odkn/v1/*` routes emit `Cache-Control: private, no-store`, `Vary: Accept, Authorization`, and RFC 8288 `Link` headers pointing to native standard endpoints (instead of `302` redirects, preserving `Authorization` headers for API clients while letting browsers/agents discover native URLs). Dataset HTML pages inject `<link rel="alternate" type="text/markdown" href="/odkn/v1/datasets/<id>/concept">` via `read_base.html` and HTTP `Link` via Flask `after_request`.

### 7. Static `TLP:CLEAR` Lifecycle & Standalone HTTP Mirror CLI

*   **Event-driven static publishing & priority purge:** Whenever `odkn-worker` processes `odkn_purge` (triggered by leaving `TLP:CLEAR`, `bulk_update_private`, `bulk_update_delete`, or `after_dataset_delete`) or `odkn_signer`, it stages a new `releases/<gen>/` static tree using hardlinks to unchanged `TLP:CLEAR` dataset slices, re-signs root `index.sig.json` + `snapshot.sig.json` (`trust_policy: "signed-required"`), and atomically flips `current -> releases/<gen>`. `ckan odkn reconcile-static` runs every 5 minutes as a crash-recovery backstop.
*   **`odkn-ckan-mirror sync` workflow:**
    1.  Verifies `/odkn/v1/status` (`schema_version == "0.3"`, compatible `odkn >= 0.5`) and builds local `trust_providers.yaml` (`NodeTrustConfig`) pinned strictly to the operator-supplied `--trusted-pubkey ed25519:<pub_hex>` (or `--trust-config <file>`, never unauthenticated TOFU).
    2.  Queries `/odkn/v1/catalog/index` incrementally using its local cursor and computes `local_ids - authorized_ids` to remove deleted or newly unauthorized datasets without server tombstones.
    3.  Fetches `/odkn/v1/bundle-template?ceiling=<max_tlp>` and extracts unchanged local slices + newly downloaded `/odkn/v1/datasets/<id>/slice.tar.gz` archives into `releases/<gen>/`.
    4.  When `--include-data` is passed, streams same-origin CKAN FileStore resources (`url_type == "upload"` under `--ckan-url`, bounded by `--max-file-bytes`, default 100 MiB) into `.odkn/cache/blobs/sha256/` (dot-prefixed, ignored by OKF concept traversal so signed `.md` `ref: https://...` bytes remain untouched), verifies `.odkn/origins/` hashes, and runs `odkn`'s `DistributionProfiler` on downloaded CSVs into `.odkn/drift/`.
    5.  Executes `odkn validate releases/<gen> --verify --require-signed --trust-config <trust_providers.yaml> --no-default-trust-config --check-crosswalk`.
    6.  Flips `current -> releases/<gen>` atomically if validation exits `0`; otherwise writes `mirror-status.json` and exits non-zero.

## Non-Functional Requirements

*   **Security & Privacy:**
    *   Ed25519 private keys exist solely in `odkn-worker` (never in CKAN WSGI containers). Every DSSE envelope carries an `ed25519:<pub_hex>` `keyid`, supporting dual-key rotation via `/odkn/v1/keys/public.json`.
    *   Static `TLP:CLEAR` files (`/odkn/static/*`) and authenticated `/odkn/v1/*` + `/api/*` routes are strictly segregated at the reverse proxy (`Cache-Control: public, max-age=60, must-revalidate` vs. `Cache-Control: private, no-store` with proxy caching disabled).
    *   Synthesis performs zero outbound network requests; `--include-data` fetches only same-origin `--ckan-url` FileStore uploads.
*   **Performance & Latency:**
    *   Synchronous `/odkn/v1/*` reads execute a single `tk.check_access` check followed by a pre-materialized FileStore read, targeting `p95 < 100 ms` server overhead (excluding payload transfer) independent of dataset resource count.
    *   Visibility-tightening purges on `odkn_purge` target `< 5 s` completion from CKAN commit to `current` symlink swap in the reference stack.
*   **Rollout, Rollback & Observability:**
    *   Multi-node CKAN deployments in v1 require shared POSIX storage (NFSv4/EFS) for `<storage_path>/odkn` and the static volume, coordinated by PostgreSQL `pg_advisory_xact_lock`.
    *   All actions, blueprint routes, worker jobs, and CLI commands emit structured JSON records via standard Python `logging` (`run_id`/`request_id`, `dataset_id`, `effective_tlp`, `adapter_id`, `signing_kid`, `duration_ms`, `outcome`).
    *   `ckan odkn doctor --role web|worker` validates SDK compatibility, `pip check`, `ckan.plugins` order, FileStore permissions, and role-appropriate key availability.

## Risks & Mitigations

*   **Redis or `odkn-worker` downtime delaying `TLP:CLEAR` purges:** If Redis or `odkn-worker` crashes when a dataset becomes `private=True`, `/odkn/static/*` could serve the prior static snapshot until recovery. *Mitigation:* Dedicate priority queue `odkn_purge` ahead of `odkn_signer`, configure container restart policies + healthchecks, bound downstream caching with `max-age=60, must-revalidate`, and run `ckan odkn reconcile-static` every 5 minutes (alerting on non-zero exit).
*   **Bulk harvest / import queue pressure:** Large `ckanext-harvest` runs can enqueue thousands of dataset updates simultaneously. *Mitigation:* Coalesce `odkn_signer` jobs by deterministic `job_id = f"odkn:materialize:{dataset_id}"`, decouple `odkn_purge` ahead of `odkn_signer`, and use hardlinks when staging new static `releases/<gen>/` snapshots so unchanged datasets incur zero byte copies.
*   **Unbounded FileStore slice and static snapshot growth:** Frequent dataset edits accumulate historical `releases/<gen>/` trees and `.tar.gz` slices. *Mitigation:* Ship `ckan odkn gc --keep-generations 3` to prune unreferenced slices and old static releases safely under PostgreSQL advisory lock.
*   **Subset mirror omission attacks:** Because caller-scoped `AMBER` mirrors use `trust_policy: "gradual"` without a caller-specific server-signed `snapshot.sig.json`, a network MITM could omit an entire dataset from `/odkn/v1/catalog/index` over plain HTTP (though it cannot forge or strip signatures on returned datasets due to `--require-signed`). *Mitigation:* Enforce HTTPS (`https://`) in `odkn-ckan-mirror` (requiring an explicit `--allow-insecure-http` flag for local dev) and validate `index.sig.json` + every concept/policy/access `.sig.json` with `--require-signed`.

## Alternatives Considered

### Alternative A: Standalone External CLI Only (No CKAN Extension)

*   **Pros:** Zero server-side installation, no CKAN 2.11 dependency constraints, works against CKAN 2.9–2.10 portals via public Action APIs, and unit-tests without PostgreSQL or Solr.
*   **Cons:** Cannot act as the data-contract authoring layer inside CKAN, cannot discover third-party `IODKNStandard` plugins, cannot enforce symmetric `private` <-> `TLP` rules on write, and cannot trigger sub-5-second `TLP:CLEAR` static purges on dataset or bulk visibility changes.
*   **Reason for Rejection:** In-CKAN contract authoring, native authorization alignment, and immediate event-driven static-mirror invalidation require server-side CKAN hooks, while `odkn-ckan-mirror` still remains decoupled as a pure HTTP client.

### Alternative B: Bidirectional `CKAN <-> ODKN` Sync in v1

*   **Pros:** Enables two CKAN portals to replicate full catalog state back and forth through ODKN bundles without `ckanext-harvest`.
*   **Cons:** Introduces N × M semantic loss between non-isomorphic schemas, creates merge conflicts with `ckanext-harvest` and `ckanext-dcat`, and doubles v1 validation and conflict-resolution scope.
*   **Reason for Rejection:** v1 scopes strictly to a unidirectional `CKAN -> ODKN` publisher and mirror pipeline; `ODKN -> CKAN` ingestion is deferred to v2.

### Alternative C: Full-Contract Alembic SQL Tables vs. Inline `scheming`/`extras` Blobs

*   **Pros:** Full-contract SQL ORM tables support relational queries across contract fields without shared POSIX FileStore mounts; inline `scheming`/`extras` JSON blobs require zero FileStore management and appear directly in `package_show`.
*   **Cons:** Full-contract SQL ORM tables add Alembic schema migrations and duplicate `odkn`'s native `BundleFS` file model; inline multi-kilobyte contracts in `scheming`/`extras` hit Solr's 32 KB `StrField` limit, bloat every `package_search` response, and drift when portals enable `scheming` later.
*   **Reason for Rejection:** Storing immutable `BundleFS` dataset slices in FileStore with 4 scalar pointers in `scheming`/`extras` and a lightweight PostgreSQL sequence/advisory lock for generation numbers avoids both Alembic ORM migrations and Solr bloat.

### Alternative D: Online Ed25519 Signing Inside WSGI Workers or a Synchronous Signing Sidecar

*   **Pros:** Can mint a freshly signed `snapshot.sig.json` covering any arbitrary per-request subset of datasets on the fly.
*   **Cons:** Loading private keys in WSGI workers exposes the Ed25519 key to vulnerabilities in third-party CKAN plugins and adds signing CPU latency on HTTP reads; a synchronous signing sidecar adds an extra service and remains usable as a signing oracle if a WSGI worker is compromised.
*   **Reason for Rejection:** Pre-signing immutable per-dataset slices and 3 tier-ceiling `index.md` templates inside the isolated `odkn-worker` eliminates WSGI key exposure and keeps HTTP reads fast, accepting the trade-off that partial token-scoped mirrors verify per-concept + tier-index signatures (`trust_policy: "gradual"` + `--require-signed`) while the complete static `TLP:CLEAR` mirror also carries `snapshot.sig.json`.

### Alternative E: Full HTTP Proxy Interception or Separate Passive-Adapter Subsystem

*   **Pros:** Proxying native extension traffic under `/odkn/*` hides native URL paths; keeping passive adapters separate from `IODKNStandard` avoids defining a plugin interface in v1.
*   **Cons:** Proxying duplicates auth, streaming, and CORS logic for `dcat` and `datastore`, while `302` redirects strip `Authorization` headers on authenticated API calls. Maintaining passive adapters separately from `IODKNStandard` duplicates runtime probing and error isolation.
*   **Reason for Rejection:** Implementing all built-in and third-party providers through `IODKNStandard` with snapshotted declarative artifacts and RFC 8288 `Link` headers avoids route collisions, auth-stripping redirects, and duplicated adapter plumbing.

### Alternative F: Deferring `--include-data` Resource Caching to v2

*   **Pros:** Keeps `odkn-ckan-mirror` minimal with zero binary streaming or disk-cap logic in v1.
*   **Cons:** Prevents institutional consumers holding scoped API tokens from materializing an offline mirror with local CSV distribution profiles (`.odkn/drift/`) in a single command.
*   **Reason for Rejection:** Bounded same-origin `--include-data` caching (`.odkn/cache/blobs/sha256/` + `.odkn/origins/` + CSV `DistributionProfiler` output in `.odkn/drift/`, with `--max-file-bytes` and zero `.md` mutation) satisfies offline entity mirroring without breaking pre-signed DSSE envelopes.

## Additional Resources

*   Upstream ODKN v0.3 specification & Python SDK (`v0.5.0`): [`github.com/andres-chirinos/odkn`](https://github.com/andres-chirinos/odkn) and [`odkn` on PyPI](https://pypi.org/project/odkn/).
*   CKAN Extensions Index: [`ckan-hub.org/extension/index`](https://ckan-hub.org/extension/index?sort=-last_commit_at).
*   Predecessor ideation brief: [concepts_brief.md](../../concepts_brief.md) (initial problem exploration and Goldfish brainstorm trade-offs superseded by this specification).

## Future Improvements

*   **ODKN-to-CKAN ingestion (v2):** Import verified ODKN bundles into another CKAN instance with conflict-resolution policies and `ckanext-harvest` integration.
*   **Additional built-in `IODKNStandard` adapters (v2):** First-class adapters for `ckanext-spatial` (GeoDCAT-AP / ISO-19139), `ckanext-csvtocsvw` (CSVW), and `ckanext-harvest` provenance links.
*   **Object-store backend for dataset slices:** Native S3/GCS storage backend for `<storage_path>/odkn/` to remove the shared POSIX volume requirement in multi-node CKAN clusters.
*   **`IApiToken` custom TLP ceiling claims:** Optional CKAN `IApiToken` plugin allowing users to mint API tokens restricted to a lower TLP ceiling than their full account permissions.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

Work is partitioned into **5 sequential, incremental phases**. Every phase leaves the repository buildable and passes an explicit verification gate before the next phase begins.

### Configuration Schema (`IConfigDeclaration` Keys & Defaults)

| INI Key | Type | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `ckanext.odkn.base_uri` | `str` | `<ckan.site_url>/odkn/` | Root `x-odkn.base_uri` emitted in `index.md` templates |
| `ckanext.odkn.portal_prefix` | `str` | `portal` | Compact CURIE prefix mapped to `base_uri` in `index.md` |
| `ckanext.odkn.did` | `str` | `""` (optional) | Optional `did:webvh:...` identifier in root `index.md` |
| `ckanext.odkn.storage_dir` | `str` | `<ckan.storage_path>/odkn` | Shared POSIX directory for dataset slices and root templates |
| `ckanext.odkn.static_clear_dir` | `str` | `<ckan.storage_path>/odkn_static` | Shared POSIX directory for static `TLP:CLEAR` releases (`releases/<gen> -> current`) |
| `ckanext.odkn.static_base_url` | `str` | `<ckan.site_url>/odkn/static/current` | Public URL advertised in `/.well-known/odkn.json` |
| `ckanext.odkn.signing_key_path` | `str` | `""` (required on worker) | Path to `0400` Ed25519 PEM private key (mounted only in `odkn-worker`) |
| `ckanext.odkn.public_keys_json` | `str` | `""` (required) | Path to JSON file listing active + grace-period `ed25519:<pub_hex>` public keys |
| `ckanext.odkn.max_contract_bytes` | `int` | `4194304` (4 MiB) | Maximum byte size for FileStore contract/schema files read during synthesis |
| `ckanext.odkn.snapshot_dcat_jsonld` | `bool` | `true` | Snapshot in-process `ckanext-dcat` JSON-LD into dataset slices when `dcat` is loaded |

---

### Phase 1: Packaging, `odkn` v0.5.0 SDK Facade & Pure Domain Layer

#### 1. `pyproject.toml` (Create)

*   **Type / Scope**: Python Package & Build Configuration
*   **Proposed Changes**: Configure `ckanext-odkn` (`requires-python = ">=3.11"`), runtime dependencies `odkn>=0.5.0,<0.6.0` and `requests>=2.32.0,<3.0.0`, and `[project.optional-dependencies].dev` (`pytest>=8.0`, `pytest-cov>=5.0`, `ruff>=0.6`, `mypy>=1.10,<1.11` matching CKAN 2.11's `sqlalchemy[mypy]==1.4.52`). Register `[project.entry-points."ckan.plugins"]` with single entry point `odkn = "ckanext.odkn.plugin:ODKNPlugin"` and `[project.scripts]` `odkn-ckan-mirror = "ckanext.odkn.mirror.cli:main"`. Configure `[tool.setuptools.packages.find]` (`include = ["ckanext*"]`) and `[tool.setuptools.package-data]` (`"ckanext.odkn" = ["schemas/*.json", "templates/**/*.html"]`).

#### 2. `ckanext/odkn/__init__.py`, `ckanext/odkn/domain/__init__.py`, `ckanext/odkn/storage/__init__.py`, `ckanext/odkn/adapters/__init__.py`, `ckanext/odkn/logic/__init__.py`, `ckanext/odkn/blueprints/__init__.py`, `ckanext/odkn/jobs/__init__.py`, `ckanext/odkn/mirror/__init__.py` (Create)

*   **Type / Scope**: PEP 420 Namespace & Subpackage Initialization
*   **Proposed Changes**: Omit `ckanext/__init__.py` so `ckanext` remains a pure PEP 420 implicit namespace package compatible with `ckanext.datastore`, `ckanext.dcat`, `ckanext.scheming`, and `ckanext.xloader`. Expose `__version__ = "0.1.0"` in `ckanext/odkn/__init__.py` with zero CKAN or `odkn` imports at module load time.

#### 3. `ckanext/odkn/sdk.py` (Create)

*   **Type / Scope**: Internal `odkn` v0.5.0 SDK Facade
*   **Proposed Changes**: Sole module importing `odkn`. Verify `odkn.SCHEMA_VERSION == "0.3"` at import/init. Re-export `TLPLevel` and expose typed facade helpers wrapping real `odkn` v0.5.0 APIs: `parse_and_extract_contract(raw_bytes: bytes, media_type: str, max_bytes: int)` (delegating to `parse_contract_bytes` + `default_contract_registry()`), `sanitize_markdown_ipi(text: str) -> tuple[str, bool]` (scrubbing HTML comments and invisible/bidi Unicode and verifying clean `scan_ipi()`), `sign_dataset_slice(slice_dir: Path, concept_rel_path: str, key_path: Path, generation: int)` (calling `sign_concept_ed25519`, `sign_artifact_ed25519` for `.access.json` / `.policy.json`), `sign_root_bundle(bundle_dir: Path, key_path: Path, generation: int, include_snapshot: bool)` (calling `sign_index_ed25519`, optional `sign_snapshot_ed25519`, and `generate_manifest`), `profile_csv_bundle(bundle_dir: Path, csv_map: dict[str, Path])` (wrapping `DistributionProfiler`), `validate_bundle_dir(bundle_dir: Path, trust_config_path: Path, require_signed: bool, check_crosswalk: bool)` (calling `ODKNClient(node_config=..., min_trust=MinTrustProfile.PRODUCTION, allow_default_paths=False).validate(...)`), and `get_sdk_info() -> dict`.

#### 4. `ckanext/odkn/domain/models.py` (Create)

*   **Type / Scope**: Pure-Python Domain Dataclasses
*   **Proposed Changes**: Define frozen dataclasses (`ContractClaim`, `DriftDiagnostic`, `MetadataLink`, `SnapshotArtifact`, `ResolvedDatasetContract`, `DatasetSliceMetadata`, `PublicKeyEntry`) using `odkn.TLPLevel` (`TLP:CLEAR`, `TLP:GREEN`, `TLP:AMBER`, `TLP:AMBER+STRICT`).

#### 5. `ckanext/odkn/domain/tlp.py` (Create)

*   **Type / Scope**: Symmetric CKAN-to-TLP Validation Policy
*   **Proposed Changes**: Implement `validate_tlp_for_write(is_private: bool, raw_odkn_tlp: str | None) -> TLPLevel` (raising `TLPPolicyError` when `is_private=False` and TLP not in `{None, "", "TLP:CLEAR", "TLP:GREEN"}` or when `is_private=True` and TLP not in `{None, "", "TLP:AMBER", "TLP:AMBER+STRICT"}`) and `resolve_runtime_tlp(is_private: bool, raw_odkn_tlp: str | None) -> RuntimeTLPDecision` implementing all 6 rows of the Section 5 truth table (quarantining legacy misconfigured `private=False` rows and failing closed to `TLP:AMBER+STRICT` on `private=True`).

#### 6. `ckanext/odkn/domain/contract.py` (Create)

*   **Type / Scope**: 4-Level Contract Precedence, Graph Sanitizer & OKF Concept Renderer
*   **Proposed Changes**: Implement `merge_contract_claims(claims: list[ContractClaim]) -> tuple[ResolvedDatasetContract, list[DriftDiagnostic]]` enforcing the 4-level priority order (`explicit_odcs` > `datapackage` > `validation_schema` > `datastore_dictionary`), `sanitize_cross_dataset_refs(refs, dataset_tlp, dataset_org_id, lookup_fn)` (converting links to `https://` IRIs or CURIEs and stripping targets with `tlp_rank > current` or `is_private and target_org_id != dataset_org_id`), `build_policy_sidecar(concept_id: str, tlp: TLPLevel) -> dict | None` (`authoritative: False`, `allow_external_llm_context: False` for `>= TLP:GREEN`), `build_access_sidecar(concept_id: str, datastore_links: list[MetadataLink]) -> dict | None`, and `render_concept_markdown(...) -> bytes` (emitting concept TLP in top-level OKF `tags[]`, LF line endings, and IPI-scrubbed prose).

#### 7. `tests/unit/test_tlp_matrix.py` & `tests/unit/test_contract_precedence.py` (Create)

*   **Type / Scope**: Phase 1 Unit Tests
*   **Proposed Changes**: Parameterized tests covering all 6 truth-table rows in `tlp.py`, 4-level precedence merging and `drift_diagnostics` in `contract.py`, cross-TLP and cross-organization private link stripping, `.policy.json` / `.access.json` generation, IPI HTML-comment/Unicode scrubbing, and real `sdk.py` round-trip signing + `validate_bundle_dir` verification on temporary `BundleFS` directories.
*   **Phase 1 Checkpoint**: `pip install -e ".[dev]" && ruff check ckanext tests/unit && mypy ckanext/odkn && pytest tests/unit/test_tlp_matrix.py tests/unit/test_contract_precedence.py -v` exits `0`.

---

### Phase 2: Slice Storage, Generation Counter & Atomic Static Publisher

#### 8. `ckanext/odkn/storage/generation.py` (Create)

*   **Type / Scope**: Monotonic Generation Counter Port & Adapters
*   **Proposed Changes**: Define `GenerationCounterPort` (`next_generation() -> int`) with two implementations: `PostgresGenerationCounter(engine)` executing `SELECT pg_advisory_xact_lock(79182341)` + `CREATE SEQUENCE IF NOT EXISTS odkn_generation_seq` + `SELECT nextval('odkn_generation_seq')` inside a transaction, and `FileGenerationCounter(lock_file: Path)` (`fcntl.flock`) strictly for single-process DB-free unit/CLI tests.

#### 9. `ckanext/odkn/storage/filestore.py` (Create)

*   **Type / Scope**: `BundleFS` Dataset Slice & Root Template Store
*   **Proposed Changes**: Manage `<storage_dir>/` with atomic writes (`NamedTemporaryFile` in target dir + `os.fsync` + `os.replace`) and deterministic gzip tarballs (`mtime=0`, sorted members) for `datasets/<pkg_id>/slices/<sha256>.tar.gz` and `datasets/<pkg_id>/latest.json` (`{"generation": int, "effective_tlp": str, "slice_sha256": str, "metadata_modified": str, "has_odcs": bool}`). Implement `write_root_templates(key_path, generation, config)` building and signing `templates/{clear,green,amber,amber_strict}/`, `read_uploaded_resource_bytes(resource_dict, max_bytes)` requiring `resource_dict.get("url_type") == "upload"` and opening `ckan.lib.uploader.get_resource_uploader(resource_dict).get_path(resource_dict["id"])` with `os.O_RDONLY | os.O_NOFOLLOW`, and `gc_storage(keep_generations: int)`.

#### 10. `ckanext/odkn/storage/static_publisher.py` (Create)

*   **Type / Scope**: Atomic `TLP:CLEAR` Static Directory Publisher & Purger
*   **Proposed Changes**: Implement `publish_static_clear_release(static_dir: Path, slice_store: SliceStore, clear_pkg_ids: list[str], key_path: Path, generation: int, config: dict) -> Path` (staging `releases/<gen>/` by extracting/hardlinking active `TLP:CLEAR` dataset slices, writing root `.gitattributes` + `index.md` with `trust_policy: "signed-required"` + `tlp_ceiling: "TLP:CLEAR"`, signing `index.sig.json` + `snapshot.sig.json` + `.odkn/manifest.json`, and atomically replacing symlink `current -> releases/<gen>`), `purge_dataset_from_static(static_dir: Path, dataset_id: str, ...)` (immediately staging `releases/<gen>/` without `dataset_id`, re-signing `index.sig.json` + `snapshot.sig.json`, and flipping `current`), and `reconcile_static_clear(...)`.

#### 11. `tests/unit/test_filestore_and_static.py` (Create)

*   **Type / Scope**: Phase 2 Unit Tests
*   **Proposed Changes**: Test deterministic `slice.tar.gz` creation, `latest.json` atomic replacement, `O_NOFOLLOW` symlink rejection and `max_bytes` enforcement, `publish_static_clear_release` passing `validate_bundle_dir(..., require_signed=True, check_crosswalk=True)`, immediate `purge_dataset_from_static` removing the dataset and updating `snapshot.sig.json`, and `gc_storage`.
*   **Phase 2 Checkpoint**: `ruff check ckanext tests/unit && mypy ckanext/odkn && pytest tests/unit -v` exits `0`.

---

### Phase 3: CKAN 2.11 Plugin, `IODKNStandard` Adapters, Auth/Actions, Blueprint & RQ Worker

#### 12. `ckanext/odkn/interfaces.py` & `ckanext/odkn/adapters/registry.py` (Create)

*   **Type / Scope**: `IODKNStandard` Interface & Fault-Isolated Registry
*   **Proposed Changes**: Define `IODKNStandard(ckan.plugins.interfaces.Interface)` matching Section 4's typed signatures. In `registry.py`, instantiate built-in adapters first, then iterate `PluginImplementations(IODKNStandard)` so third-party plugins override matching `odkn_standard_id()` entries with a structured `INFO` log, executing each available provider inside an isolated `try/except Exception` boundary logging `adapter_id`, `dataset_id`, `duration_ms`, and `outcome`.

#### 13. `ckanext/odkn/adapters/dcat.py`, `ckanext/odkn/adapters/scheming.py`, `ckanext/odkn/adapters/datastore.py`, `ckanext/odkn/adapters/validation.py`, `ckanext/odkn/adapters/openapi.py` (Create)

*   **Type / Scope**: Built-in `IODKNStandard` Providers
*   **Proposed Changes**:
    *   `dcat.py`: Probes `plugins.plugin_loaded('dcat')`; calls `ckanext.dcat.processors.RDFSerializer().serialize_dataset(pkg_dict, _format='jsonld')` in-process when `snapshot_dcat_jsonld` is enabled and emits `/dataset/<id>.jsonld` + `.ttl` `MetadataLink`s.
    *   `scheming.py`: Probes `plugins.plugin_loaded('scheming_datasets')`; provides unified getter/setter helpers for the 4 scalar ODKN fields (`odkn_tlp`, `odkn_profile`, `odkn_slice_sha256`, `odkn_has_odcs`) reading/writing top-level `pkg_dict` keys under `scheming` or namespaced `extras` entries otherwise.
    *   `datastore.py`: Probes `plugins.plugin_loaded('datastore')`; calls `tk.get_action('datastore_info')({'ignore_auth': True}, {'id': res['id']})` for `datastore_active` resources, strips `_id` and `_full_text`, maps PostgreSQL types + `field.get('info', {})` (`label`, `notes`, `type_override`) into `tableschema/*` `ContractClaim`s, and emits DataStore query `MetadataLink`s for `.odkn/access/` (recording `xloader` provenance when `plugins.plugin_loaded('xloader')`).
    *   `validation.py`: Probes `plugins.plugin_loaded('validation')`; reads dict-valued `res.get('schema')` (ignoring URL strings) and calls `tk.get_action('resource_validation_show')({'ignore_auth': True}, {'resource_id': res['id']})` catching `KeyError` and `tk.ObjectNotFound`.
    *   `openapi.py`: Probes `plugins.plugin_loaded('openapi_view')` (checking `resource_view_list` for `view_type == 'openapi_view'` and inspecting uploaded JSON/YAML `"openapi"`/`"swagger"` keys via `sdk.parse_and_extract_contract`) and `plugins.plugin_loaded('openapi')` (`mjanez/ckanext-openapi`).

#### 14. `ckanext/odkn/logic/auth.py`, `ckanext/odkn/logic/action.py`, `ckanext/odkn/logic/validators.py` (Create)

*   **Type / Scope**: CKAN 2.11 Auth Functions, Actions, `@chained_action` Wrappers & Scheming Validators
*   **Proposed Changes**:
    *   `validators.py`: Register `odkn_tlp_validator` (validating symmetric `private` <-> `TLP` via `domain.tlp.validate_tlp_for_write` and raising `tk.Invalid`) and `odkn_preserve_system_field` (preserving existing system-managed `odkn_slice_sha256` / `odkn_has_odcs` values on web-form `package_update` submissions so editors cannot wipe or spoof hashes).
    *   `auth.py`: Register 1:1 `IAuthFunctions` for `odkn_contract_upsert` (delegating to `tk.check_access('package_update', context, {'id': pkg_id})`), `odkn_contract_show` (`@tk.auth_allow_anonymous_access`, delegating to `tk.check_access('package_show', context, {'id': pkg_id})`), and `odkn_status_show` (`@tk.auth_allow_anonymous_access`, always `{'success': True}`).
    *   `action.py`: Register `odkn_contract_upsert(context, data_dict)` (`package_id`, optional `odcs_yaml` / `odkn_tlp`; enforces symmetric `validate_tlp_for_write` raising `tk.ValidationError` -> HTTP `409` on `/api/3/action/*`, stores `odcs.yaml` attachment/contract, updates scalar fields, and enqueues materialization/purge), `@tk.side_effect_free` `odkn_contract_show`, and `@tk.side_effect_free` `odkn_status_show`. Also register `@tk.chained_action` wrappers for `bulk_update_private`, `bulk_update_public`, `bulk_update_delete`, `datastore_create`, and `datastore_delete` to enqueue `odkn_purge` / deduplicated `odkn_signer` jobs.

#### 15. `ckanext/odkn/blueprints/odkn_api.py` (Create)

*   **Type / Scope**: Flask `IBlueprint` Routes & Payload Schemas
*   **Proposed Changes**: Implement routes under isolated prefixes with structured JSON logging, `Cache-Control: private, no-store`, `Vary: Accept, Authorization`, RFC 8288 `Link` headers, and uniform `404` (`{"error": "not_found"}`) when `tk.check_access('package_show', ...)` raises `NotAuthorized` or `ObjectNotFound`:
    *   `GET /.well-known/odkn.json` (`odkn-manifest.schema.json` + `"x-ckan-odkn": {"status_url": ..., "keys_url": ..., "static_clear_url": ...}`)
    *   `GET /odkn/v1/status` (`{"odkn_sdk_version": str, "schema_version": "0.3", "extension_version": str, "standards": list[str], "active_kids": list[str]}`)
    *   `GET /odkn/v1/keys/public.json` (`{"keys": [{"kid": "ed25519:<hex>", "public_key_pem": str, "roles": ["concept_signer", "bundle_maintainer", "ops_signer"], "not_after": str | null}]}`)
    *   `GET /odkn/v1/bundle-template` (`?ceiling=TLP:CLEAR|TLP:GREEN|TLP:AMBER|TLP:AMBER+STRICT`, returning `application/gzip` root template tarball)
    *   `GET /odkn/v1/catalog/index` (`{"items": [{"id": str, "name": str, "metadata_modified": str, "effective_tlp": str, "slice_sha256": str, "resources": [{"id": str, "url_type": str, "download_url": str, "sha256": str | null, "size": int | null, "format": str}]}], "next_cursor": str | null, "authorized_ids": list[str] | null}`)
    *   `GET /odkn/v1/datasets/<id>/concept` (`text/markdown`) and `GET /odkn/v1/datasets/<id>/slice.tar.gz` (`application/gzip`).

#### 16. `ckanext/odkn/jobs/signer_worker.py` (Create)

*   **Type / Scope**: RQ Background Worker Jobs (`odkn_purge` & `odkn_signer`)
*   **Proposed Changes**: Implement `purge_dataset_clear_job(dataset_id: str, reason: str, run_id: str)` (enqueued on `odkn_purge`) and `materialize_dataset_job(dataset_id: str, run_id: str)` (enqueued on `odkn_signer` with `job_id=f"odkn:materialize:{dataset_id}"`). Verify `signing_key_path` has mode `0400` (owner-read only), advance `PostgresGenerationCounter`, run `IODKNStandard` extraction + 4-level contract merge + cross-TLP/cross-org ref redaction + IPI scrubbing, sign dataset slice via `sdk.sign_dataset_slice`, write `latest.json` + update scalar `odkn_slice_sha256`, and update or purge the static `TLP:CLEAR` release directory.

#### 17. `ckanext/odkn/plugin.py`, `ckanext/odkn/helpers.py`, `ckanext/odkn/cli.py`, `ckanext/odkn/logging_utils.py`, `ckanext/odkn/templates/package/read_base.html` (Create)

*   **Type / Scope**: Main `SingletonPlugin`, Template Override, HTTP `Link` Hook, CLI & Structured Logging
*   **Proposed Changes**:
    *   `plugin.py`: `class ODKNPlugin(plugins.SingletonPlugin)` with `plugins.implements(..., inherit=True)` for `IConfigurer`, `IConfigDeclaration`, `IBlueprint`, `IActions`, `IAuthFunctions`, `IValidators`, `IClick`, `ITemplateHelpers`, `IMiddleware` (attaching Flask `after_request` hook to emit RFC 8288 `Link` header on `/dataset/<id>` responses), `IPackageController` (`after_dataset_create`, `after_dataset_update`, `after_dataset_delete`), and `IResourceController` (`after_resource_create`, `after_resource_update`, `before_resource_delete` capturing `resource['package_id']` in `context['_odkn_deleted_pkg_id']`, and `after_resource_delete`). Whenever `after_dataset_update` resolves `effective_tlp != TLPLevel.CLEAR` (or `after_dataset_delete` fires), enqueue `purge_dataset_clear_job` on `odkn_purge`.
    *   `helpers.py` & `templates/package/read_base.html`: Extend `package/read_base.html` via `{% ckan_extends %}` (`{% block head_extras %}{{ super() }}{{ h.odkn_dataset_alternate_link(pkg) }}{% endblock %}`).
    *   `cli.py`: `ckan odkn` Click group with `doctor --role web|worker` (`web` checks `odkn` SDK version, `pip check`, plugin load order `dcat` before `scheming_datasets` and `odkn` after core providers, FileStore read access, and `public_keys_json`; `worker` additionally checks `0400` `signing_key_path` and FileStore/static write access), `materialize --all | --dataset <id>`, `reconcile-static`, and `gc --keep-generations 3`.
    *   `logging_utils.py`: Standard Python `logging` JSON formatter helper emitting `run_id`, `dataset_id`, `effective_tlp`, `adapter_id`, `signing_kid`, `duration_ms`, and `outcome`.

#### 18. `ckanext/odkn/schemas/presets.json` & `ckanext/odkn/schemas/odkn_dataset_example.json` (Create)

*   **Type / Scope**: `ckanext-scheming` Presets (`ckanext.odkn:schemas/presets.json`) & Example Schema
*   **Proposed Changes**: Define presets `odkn_tlp_select` (using `odkn_tlp_validator`) and hidden/read-only system presets `odkn_system_readonly` (using `odkn_preserve_system_field` for `odkn_profile`, `odkn_slice_sha256`, `odkn_has_odcs`), plus an example dataset schema demonstrating composition alongside `ckanext.dcat.schemas:dcat_ap_3.yaml` (`euro_dcat_ap_scheming`).

#### 19. `test.ini`, `tests/conftest.py`, `tests/integration/test_ckan_plugin.py` (Create)

*   **Type / Scope**: CKAN 2.11 `pytest-ckan` Configuration & Integration Tests
*   **Proposed Changes**: Configure `test.ini` for CKAN 2.11 (`pytest --ckan-ini=test.ini`), register a mock third-party `IODKNStandard` fixture plugin in `tests/conftest.py`, and test symmetric `409`/`422` TLP validation, `scheming` vs. `extras` parity, `odkn_preserve_system_field` form safety, `bulk_update_private` / `bulk_update_delete` / `before_resource_delete` / `datastore_create` hook firing, uniform `404` anti-oracle masking on `/odkn/v1/*`, `<link rel="alternate">` + HTTP `Link` header presence without colliding with `ckanext-dcat`, and `IODKNStandard` fault isolation.
*   **Phase 3 Checkpoint**: In CKAN 2.11 environment, `pip check && pytest --ckan-ini=test.ini tests/integration/test_ckan_plugin.py -v` exits `0`.

---

### Phase 4: Standalone HTTP Mirror CLI (`odkn-ckan-mirror`)

#### 20. `ckanext/odkn/mirror/cli.py` & `ckanext/odkn/mirror/sync.py` (Create)

*   **Type / Scope**: Stateless HTTP Mirror Client (`requests` + `ckanext.odkn.sdk`, Zero `ckan` Imports)
*   **Proposed Changes**: Implement `odkn-ckan-mirror sync --ckan-url <url> [--token-env CKAN_API_TOKEN] (--trusted-pubkey ed25519:<hex> | --trust-config <path>) --out <dir> [--include-data --max-file-bytes 104857600] [--allow-insecure-http]`. Enforce `https://` unless `--allow-insecure-http` is set, verify `/odkn/v1/status`, materialize `trust_providers.yaml` pinned to `--trusted-pubkey`, diff `authorized_ids` against local state to prune deleted/revoked datasets, assemble `releases/<gen>/` from `/odkn/v1/bundle-template` + dataset `slice.tar.gz` archives, stream same-origin FileStore uploads (`url_type == "upload"`) into `.odkn/cache/blobs/sha256/` + run `sdk.profile_csv_bundle` into `.odkn/drift/` when `--include-data` is set, run `sdk.validate_bundle_dir(..., require_signed=True, check_crosswalk=True)`, atomically flip `current -> releases/<gen>`, and write `mirror-status.json` (`{"run_id": str, "generation": int, "datasets_synced": int, "datasets_pruned": int, "status": "ok"|"failed", "errors": list[str]}`).

#### 21. `tests/unit/test_mirror_cli.py` (Create)

*   **Type / Scope**: Phase 4 Unit Tests
*   **Proposed Changes**: Test `odkn-ckan-mirror sync` against mocked HTTP responses using real Ed25519-signed slices: initial sync, incremental cursor + `authorized_ids` pruning on privatization/deletion, `--include-data` CSV caching + `.odkn/drift/` profiling + `--max-file-bytes` truncation without breaking DSSE validation, MITM tampered-slice rejection (`--require-signed`), and failed-validation rollback preserving prior `current` symlink.
*   **Phase 4 Checkpoint**: `pytest tests/unit --cov=ckanext.odkn.domain --cov=ckanext.odkn.storage --cov=ckanext.odkn.mirror --cov-branch --cov-fail-under=85` exits `0`.

---

### Phase 5: Standalone Reference Docker Compose Stack, Documentation & E2E Conformance

#### 22. `deploy/ckan/Dockerfile`, `deploy/ckan/ckan.ini.template`, `deploy/ckan/docker-entrypoint.sh`, `deploy/postgres/init-datastore.sh`, `deploy/nginx/nginx.conf`, `deploy/docker-compose.yml`, `deploy/README.md` (Create)

*   **Type / Scope**: Standalone Reference Deployment Stack
*   **Proposed Changes**:
    *   `Dockerfile`: Base `ckan/ckan-base:2.11` (Python 3.11) installing pinned `odkn>=0.5.0,<0.6.0`, `ckanext-dcat`, `ckanext-scheming`, `ckanext-xloader`, and `ckanext-odkn`, running `pip check` during image build.
    *   `init-datastore.sh`: Provision UTF-8 `datastore` database and `datastore_ro` PostgreSQL role.
    *   `docker-entrypoint.sh` & `ckan.ini.template`: Configure `ckan.plugins = envvars image_view text_view datastore xloader dcat scheming_datasets odkn`, `scheming.presets = ckanext.scheming:presets.json ckanext.dcat.schemas:presets.yaml ckanext.odkn:schemas/presets.json`, run `ckan db upgrade` + `ckan datastore set-permissions`, mint/inject `ckanext.xloader.api_token`, configure PostgreSQL `ckanext.xloader.jobs_db.uri` and `ckanext.xloader.queue_names = xloader`, and generate dev Ed25519 keypair (`0400` private key accessible only to `odkn-worker`; `public_keys.json` shared read-only).
    *   `nginx.conf` & `docker-compose.yml`: Services `postgres:16-alpine`, `ckan/ckan-solr:2.11-solr9`, `redis:7-alpine`, `ckan` (WSGI, no private key volume), `odkn-worker` (`ckan jobs worker odkn_purge odkn_signer`, `0400` key mount), `xloader-worker` (`ckan jobs worker xloader`), and `nginx:1.27-alpine` (serving `/odkn/static/` with `Cache-Control: public, max-age=60, must-revalidate`, and proxying `/.well-known/odkn.json`, `/odkn/v1/`, `/api/`, and `/` to `ckan:5000` with `proxy_cache off` and `Cache-Control: private, no-store` on API/ODKN routes).

#### 23. `README.md` & `docs/IODKNStandard.md` (Create)

*   **Type / Scope**: Operator & Plugin-Author Documentation
*   **Proposed Changes**: Document installation, the `IConfigDeclaration` INI key table, canonical `ckan.plugins` load order, Ed25519 key rotation procedure, `odkn-ckan-mirror` CLI flags, and a complete guide for third-party `IODKNStandard` extensions.

#### 24. `tests/conformance/test_odkn_bundle_e2e.py` (Create)

*   **Type / Scope**: End-to-End Compose & ODKN v0.3 Conformance Suite
*   **Proposed Changes**: Verify `ckan odkn doctor --role web` (in `ckan`) and `--role worker` (in `odkn-worker`), CSV upload -> `xloader` DataStore ingestion -> automatic contract synthesis, static `/odkn/static/current` serving, `< 5 s` static removal upon single `private=True` edit and `bulk_update_private`, uniform `404` anti-oracle responses, and `odkn-ckan-mirror sync` (both public `TLP:CLEAR` and token-scoped `TLP:AMBER` with `--include-data`) passing `odkn validate <bundle> --verify --require-signed --trust-config <path> --no-default-trust-config --check-crosswalk`.

### Verification Plan

*   **Compilation/Build & Dependency Health**: `pip install -e ".[dev]" && pip check` inside `ckan/ckan-base:2.11`; `docker compose -f deploy/docker-compose.yml build` exits `0`.
*   **Unit Tests**: `pytest tests/unit -v` exits `0` without PostgreSQL, Solr, or Redis running.
*   **Static Analysis & Linting**: `ruff check ckanext tests` and `mypy ckanext/odkn` exit `0`.
*   **Test Coverage Requirement**: `pytest tests/unit --cov=ckanext.odkn.domain --cov=ckanext.odkn.storage --cov=ckanext.odkn.mirror --cov-branch --cov-fail-under=85` exits `0`.
*   **E2E/Integration & ODKN Conformance**:
    *   `pytest --ckan-ini=test.ini tests/integration/test_ckan_plugin.py -v` exits `0`.
    *   `ckan odkn doctor --role web` and `ckan odkn doctor --role worker` exit `0` in their respective Compose containers.
    *   `pytest tests/conformance/test_odkn_bundle_e2e.py -v` exits `0`, confirming `odkn validate <bundle> --verify --require-signed --trust-config <path> --no-default-trust-config --check-crosswalk` passes on both static `TLP:CLEAR` and token-scoped `TLP:AMBER` mirrors (with and without `--include-data`), and confirming that single or bulk privatization removes the dataset from `/odkn/static/current` within `5 seconds`.

--------------------------------------------------------------------------------

<!-- Provenance: Indicates initial structural drafting via EGM. -->

*Drafted with EGM*
