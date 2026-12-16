# `ckanext-odkn` — CKAN 2.11 Extension for Open Data Knowledge Network (ODKN v0.3)

`ckanext-odkn` is a CKAN 2.11 extension (Python 3.11+) built on [`odkn`](https://pypi.org/project/odkn/) (`>=0.5.0,<0.6.0`, ODKN `SCHEMA_VERSION == "0.3"`) that publishes cryptographically verified Open Data Knowledge Network (ODKN v0.3) bundles over Open Knowledge Format (OKF v0.3).

## Core Capabilities

1. **In-CKAN Data-Contract Authority:** Resolves dataset schemas using a deterministic 4-level precedence chain (`odkn_contract_upsert` / `odcs.yaml` > `datapackage.json` > optional `ckanext-validation` Table Schema > `ckanext-datastore` `data_dictionary`) with structured drift diagnostics and FileStore-only synthesis (zero outbound HTTP fetches).
2. **Unified `IODKNStandard` Discovery & Routing:** Combines built-in providers (`dcat`, `scheming`, `datastore`, plus optional `validation` and `openapi`) with a CKAN plugin interface (`IODKNStandard`) for third-party extensions (`spatial`, `csvtocsvw`, `harvest`, custom plugins) under isolated `/odkn/v1/*` and `/.well-known/odkn.json` routes.
3. **Symmetric CKAN-to-TLP Visibility & Key Isolation:** Enforces symmetric `private` <-> `TLP` validation (`private=False` <-> `TLP:CLEAR`|`TLP:GREEN`; `private=True` <-> `TLP:AMBER`|`TLP:AMBER+STRICT`), delegates caller RBAC 100% to CKAN's `tk.check_access`, masks unauthorized lookups with uniform `404` responses, keeps Ed25519 private keys strictly inside `odkn-worker` (`ckan jobs worker odkn_purge odkn_signer`), and purges static `TLP:CLEAR` exposure within `< 5 s` on single or bulk privatization.
4. **Stateless HTTP Mirror CLI (`odkn-ckan-mirror`):** Mirrors public or token-scoped datasets incrementally (`releases/<gen> -> current`), optionally caches FileStore CSVs (`--include-data`) and profiles distributions into `.odkn/drift/`, and gates promotion on `odkn validate --verify --require-signed --trust-config ... --no-default-trust-config --check-crosswalk`.

## Installation & Canonical `ckan.plugins` Order

```bash
pip install -e .
```

Configure `ckan.plugins` in `ckan.ini` so `dcat` loads before `scheming_datasets` and `odkn` loads after core providers (with any third-party `IODKNStandard` plugins after `odkn`):

```ini
ckan.plugins = envvars image_view text_view datastore xloader dcat dcat_json_interface scheming_datasets odkn
scheming.presets = ckanext.scheming:presets.json ckanext.odkn:schemas/presets.json
```

## Configuration Keys (`IConfigDeclaration`)

| INI Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `ckanext.odkn.base_uri` | `str` | `<ckan.site_url>/odkn/` | Root `x-odkn.base_uri` in `index.md` templates |
| `ckanext.odkn.portal_prefix` | `str` | `portal` | Compact CURIE prefix mapped to `base_uri` |
| `ckanext.odkn.did` | `str` | `""` | Optional `did:webvh:...` identifier |
| `ckanext.odkn.storage_dir` | `str` | `<ckan.storage_path>/odkn` | Shared POSIX directory for immutable dataset slices |
| `ckanext.odkn.static_clear_dir` | `str` | `<ckan.storage_path>/odkn_static` | Shared POSIX directory for static `TLP:CLEAR` releases |
| `ckanext.odkn.static_base_url` | `str` | `<ckan.site_url>/odkn/static/current` | Public URL advertised in `/.well-known/odkn.json` |
| `ckanext.odkn.signing_key_path` | `str` | `""` | `0400` Ed25519 PEM private key path (`odkn-worker` only) |
| `ckanext.odkn.public_keys_json` | `str` | `""` | JSON file listing active + grace-period `ed25519:<pub_hex>` public keys |
| `ckanext.odkn.max_contract_bytes` | `int` | `4194304` | Max byte size for FileStore contract files |
| `ckanext.odkn.snapshot_dcat_jsonld` | `bool` | `true` | Snapshot in-process `ckanext-dcat` JSON-LD into slices |

## CLI Commands

### Portal Administration (`ckan odkn`)

```bash
ckan -c ckan.ini odkn doctor --role web
ckan -c ckan.ini odkn doctor --role worker
ckan -c ckan.ini odkn materialize --all
ckan -c ckan.ini odkn reconcile-static
ckan -c ckan.ini odkn gc --keep-generations 3
```

### Standalone HTTP Mirror Client (`odkn-ckan-mirror`)

```bash
# Public TLP:CLEAR mirror
odkn-ckan-mirror sync \
  --ckan-url https://portal.example.bo \
  --trusted-pubkey ed25519:<64-hex> \
  --out ./public-mirror

# Authenticated entity mirror (TLP:AMBER / TLP:AMBER+STRICT) + CSV data caching & profiling
export CKAN_API_TOKEN="<user_or_entity_api_token>"
odkn-ckan-mirror sync \
  --ckan-url https://portal.example.bo \
  --token-env CKAN_API_TOKEN \
  --trusted-pubkey ed25519:<64-hex> \
  --include-data \
  --out ./entity-mirror
```

## Zero-Downtime Ed25519 Key Rotation

1. Generate a new Ed25519 keypair (`0400` permissions on the private key).
2. Append the new `ed25519:<pub_hex>` public key entry to `public_keys_json` while keeping the previous key with a `not_after` grace-period timestamp.
3. Point `odkn-worker`'s `ckanext.odkn.signing_key_path` to the new private key, restart `odkn-worker`, and run `ckan -c ckan.ini odkn materialize --all`.
4. After downstream mirrors refresh `trust_providers.yaml` past the grace window, remove the retired key from `public_keys_json`.

## Opt-in Selective Mirroring & Forking (`odkn_ingest`)

`ckanext-odkn` ships an opt-in sibling plugin (`odkn_ingest`) for selectively mirroring external ODKN v0.3 `odkn catalog export` catalogs (such as [`https://www.andreschirinos.com/datos-bo`](https://www.andreschirinos.com/datos-bo)) into CKAN as read-only `tracked` datasets or independently editable & signable `forked` datasets with frozen `x-odkn.lineage[]`.

### Activation & Canonical Plugin Order

Add `odkn_ingest` **after** `odkn` (and `xloader` when enabled) and run its Alembic migration:

```ini
ckan.plugins = envvars image_view text_view datastore xloader dcat dcat_json_interface scheming_datasets odkn odkn_ingest
```

```bash
ckan -c ckan.ini db upgrade -p odkn_ingest
ckan -c ckan.ini odkn doctor --role ingest
ckan -c ckan.ini odkn ingest worker
```

### Ingest CLI & Periodic Sync

```bash
ckan -c ckan.ini odkn ingest refresh-index datos-bo
ckan -c ckan.ini odkn ingest preview datos-bo --limit 50
ckan -c ckan.ini odkn ingest sync datos-bo
ckan -c ckan.ini odkn ingest tick                   # cron / Kubernetes CronJob
ckan -c ckan.ini odkn ingest tick --loop-seconds 60 # persistent scheduler loop
ckan -c ckan.ini odkn ingest fork <package_id> --standard dbt/1.8 --engine duckdb
ckan -c ckan.ini odkn ingest status
ckan -c ckan.ini odkn ingest gc --keep-runs 50
```

Admin UI: `/ckan-admin/odkn-ingest/` (sysadmin only, CSRF-protected, `Cache-Control: private, no-store`).

### Safe Rollback

```bash
ckan -c ckan.ini odkn ingest purge-catalog datos-bo --yes  # purges tracked; preserves forked packages & frozen odkn_fork_lineage
# Remove `odkn_ingest` from ckan.plugins, then:
ckan -c ckan.ini db downgrade -p odkn_ingest
```

## Documentation

- Publisher Architecture & Design Specification: [docs/designs/ckanext-odkn.md](docs/designs/ckanext-odkn.md)
- Selective Mirroring & Forking Design Specification: [docs/designs/odkn-ingest.md](docs/designs/odkn-ingest.md)
- Authoring Third-Party Standard Plugins: [docs/IODKNStandard.md](docs/IODKNStandard.md)
- Standalone Docker Compose Stack: [deploy/README.md](deploy/README.md)
