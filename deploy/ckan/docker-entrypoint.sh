#!/usr/bin/env bash
set -euo pipefail

ROLE="${ODKN_ROLE:-web}"
INI_PATH="${CKAN_INI:-/srv/app/ckan.ini}"

export ODKN_EXTRA_PLUGINS="${ODKN_EXTRA_PLUGINS:-}"
export ODKN_INGEST_ALLOW_INSECURE_HTTP="${ODKN_INGEST_ALLOW_INSECURE_HTTP:-false}"

envsubst < /srv/app/ckan.ini.template > "$INI_PATH"

has_ingest_plugin() {
  echo " ${ODKN_EXTRA_PLUGINS} " | grep -q " odkn_ingest "
}

if [ "$ROLE" = "worker" ]; then
  if [ -n "${ODKN_SIGNING_KEY_PATH:-}" ] && [ ! -f "$ODKN_SIGNING_KEY_PATH" ]; then
    python3 -c "
import json, os, pathlib
from ckanext.odkn.sdk import generate_ed25519_keypair
priv_pem, pub_pem, kid = generate_ed25519_keypair()
priv_path = pathlib.Path(os.environ['ODKN_SIGNING_KEY_PATH'])
priv_path.parent.mkdir(parents=True, exist_ok=True)
priv_path.write_bytes(priv_pem)
os.chmod(priv_path, 0o400)
pub_json = pathlib.Path(os.environ['ODKN_PUBLIC_KEYS_JSON'])
pub_json.parent.mkdir(parents=True, exist_ok=True)
pub_json.write_text(json.dumps({'keys': [{'kid': kid, 'public_key_pem': pub_pem.decode(), 'roles': ['concept_signer', 'bundle_maintainer', 'ops_signer', 'governance_signer'], 'not_after': None}]}, indent=2) + '\n')
"
  fi
  ckan -c "$INI_PATH" odkn doctor --role worker
  ckan -c "$INI_PATH" odkn reconcile-static || true
  exec ckan -c "$INI_PATH" odkn worker
elif [ "$ROLE" = "ingest" ]; then
  mkdir -p "${CKAN_STORAGE_PATH:-/tmp/ckan-ingest-storage}"
  ckan -c "$INI_PATH" db upgrade -p odkn_ingest
  ckan -c "$INI_PATH" odkn doctor --role ingest --skip-pip-check
  exec ckan -c "$INI_PATH" odkn ingest worker
elif [ "$ROLE" = "xloader" ]; then
  exec ckan -c "$INI_PATH" jobs worker xloader
else
  ckan -c "$INI_PATH" db init
  if has_ingest_plugin; then
    ckan -c "$INI_PATH" db upgrade -p odkn_ingest
  fi
  ckan -c "$INI_PATH" datastore set-permissions | psql "$CKAN_DATASTORE_WRITE_URL"
  if [ -n "${ODKN_PUBLIC_KEYS_JSON:-}" ]; then
    for _ in $(seq 1 30); do
      [ -s "$ODKN_PUBLIC_KEYS_JSON" ] && break
      sleep 1
    done
  fi
  ckan -c "$INI_PATH" odkn doctor --role web
  exec "$@"
fi
