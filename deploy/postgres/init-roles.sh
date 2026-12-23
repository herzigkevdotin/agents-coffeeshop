#!/bin/bash
# Runs once when the database is created. The owner is coffee_owner (migrations only).
#   coffee_app     reads and writes rows, no DDL; in the audit log only read and append
#   coffee_backup  read only
set -euo pipefail
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v app_password="$(cat /run/secrets/db_app_password)" \
  -v backup_password="$(cat /run/secrets/db_backup_password)" <<'SQL'
CREATE ROLE coffee_app LOGIN PASSWORD :'app_password' NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 60;
CREATE ROLE coffee_backup LOGIN PASSWORD :'backup_password' NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 3;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON DATABASE coffeeshop FROM PUBLIC;
GRANT CONNECT ON DATABASE coffeeshop TO coffee_app, coffee_backup;
GRANT USAGE ON SCHEMA public TO coffee_app, coffee_backup;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO coffee_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO coffee_backup;
SQL
