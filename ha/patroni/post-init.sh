#!/bin/sh
set -eu
if psql -U postgres -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='ai_business_os'" | grep -q 1; then
  exit 0
fi
# Patroni runs post_init BEFORE it creates the bootstrap.users accounts, so the owner role does not exist yet.
# Create it here without a password; Patroni then finds it and sets the password/options from bootstrap.users
# (it ALTERs an existing role). Found by the live TLS verification: 'role "aurora" does not exist' aborted bootstrap.
psql -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aurora') THEN
    CREATE ROLE aurora LOGIN CREATEROLE CREATEDB;
  END IF;
END $$;
SQL
psql -v ON_ERROR_STOP=1 -U postgres -d postgres -c 'CREATE DATABASE ai_business_os OWNER aurora'
