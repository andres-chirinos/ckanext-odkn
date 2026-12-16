# Standalone Reference Deployment (`deploy/`)

This directory provides a standalone Docker Compose reference stack for CKAN 2.11 (Python 3.11) + `ckanext-odkn` + `ckanext-dcat` + `ckanext-scheming` + `ckanext-datastore` + `ckanext-xloader` behind an Nginx static reverse proxy.

## Security Architecture

- **`ckan` (WSGI web tier):** Serves `/odkn/v1/*`, `/.well-known/odkn.json`, `/api/*`, and the CKAN web UI. Has **zero** access to the `odkn_private_keys` volume.
- **`odkn-worker` (RQ worker):** Runs `ckan jobs worker odkn_purge odkn_signer` (dequeuing `odkn_purge` strictly ahead of `odkn_signer`) and holds the `0400` Ed25519 private signing key.
- **`nginx`:** Serves `/odkn/static/*` directly from the shared static `TLP:CLEAR` volume with `Cache-Control: public, max-age=60, must-revalidate` while proxying authenticated `/odkn/v1/*` and `/api/*` routes with `proxy_cache off` and `Cache-Control: private, no-store`.

## Quickstart

```bash
docker compose -f deploy/docker-compose.yml up --build -d
```

## Opt-in `odkn_ingest` Profile (`--profile ingest`)

To enable selective mirroring of external ODKN catalogs (such as `datos-bo`) with an isolated `odkn-ingest-worker` (zero access to `odkn_private_keys` or `ckan_storage` / `SliceStore`):

```bash
ODKN_EXTRA_PLUGINS=odkn_ingest docker compose -f deploy/docker-compose.yml --profile ingest up --build -d
```

Trigger periodic polling via host cron / Kubernetes CronJob or persistent loop:

```bash
docker compose -f deploy/docker-compose.yml exec odkn-ingest-worker ckan -c /srv/app/ckan.ini odkn ingest tick
```
