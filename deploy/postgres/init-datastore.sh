#!/usr/bin/env bash
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
    DO \$\$
    BEGIN
        IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'datastore_ro') THEN
            CREATE ROLE datastore_ro NOSUPERUSER NOCREATEDB NOCREATEROLE LOGIN PASSWORD '${DATASTORE_RO_PASSWORD:-datastore_ro_pass}';
        END IF;
    END
    \$\$;
    SELECT 'CREATE DATABASE datastore OWNER "' || '$POSTGRES_USER' || '" ENCODING ''utf-8'''
    WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'datastore')\gexec
    GRANT ALL PRIVILEGES ON DATABASE datastore TO "$POSTGRES_USER";
EOSQL
