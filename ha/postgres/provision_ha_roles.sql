-- Idempotent HA role provisioning. Run as the cluster SUPERUSER (postgres) against the write endpoint
-- (HAProxy -> Patroni leader). Passwords come from the environment (\getenv): nothing on argv, nothing in this file.
--
--   aurora_monitor  postgres_exporter. LOGIN, member of pg_monitor only. NOSUPERUSER NOBYPASSRLS: it can read
--                   statistics but NOT application tables (pg_monitor does not grant SELECT on user tables).
--   aurora_backup   pg_dump for scheduled backups. LOGIN, BYPASSRLS + pg_read_all_data. pg_dump sets
--                   row_security=off, which errors on FORCE ROW LEVEL SECURITY tables unless the role is a
--                   superuser or has BYPASSRLS. This role is read-only (no write/DDL, no superuser).
-- The application role (aurora_app, backend/db/provision_app_role.sql) is untouched and stays NOBYPASSRLS.
\set ON_ERROR_STOP on
\getenv monitor_user AURORA_MONITOR_DB_USER
\getenv monitor_password AURORA_MONITOR_DB_PASSWORD
\getenv backup_user AURORA_BACKUP_DB_USER
\getenv backup_password AURORA_BACKUP_DB_PASSWORD
\if :{?monitor_user}
\else
  \set monitor_user aurora_monitor
\endif
\if :{?backup_user}
\else
  \set backup_user aurora_backup
\endif
\if :{?monitor_password}
\else
  \echo 'AURORA_MONITOR_DB_PASSWORD is not set; refusing to provision'
  \quit 3
\endif
\if :{?backup_password}
\else
  \echo 'AURORA_BACKUP_DB_PASSWORD is not set; refusing to provision'
  \quit 3
\endif
SELECT (:'monitor_password' = '' OR :'backup_password' = '' OR :'monitor_user' = :'backup_user'
        OR :'monitor_user' IN ('postgres', 'aurora', 'replicator') OR :'backup_user' IN ('postgres', 'aurora', 'replicator')) AS bad \gset
\if :bad
  \echo 'empty password, identical monitor/backup role names, or a reserved role name; refusing'
  \quit 3
\endif

SELECT format('CREATE ROLE %I LOGIN', :'monitor_user')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'monitor_user') \gexec
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION CONNECTION LIMIT 5',
              :'monitor_user', :'monitor_password') \gexec
SELECT format('GRANT pg_monitor TO %I', :'monitor_user') \gexec

SELECT format('CREATE ROLE %I LOGIN', :'backup_user')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'backup_user') \gexec
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION CONNECTION LIMIT 3',
              :'backup_user', :'backup_password') \gexec
SELECT format('GRANT pg_read_all_data TO %I', :'backup_user') \gexec
-- a backup session must never write, even by mistake
SELECT format('ALTER ROLE %I SET default_transaction_read_only = on', :'backup_user') \gexec

-- summary (no secrets)
SELECT rolname, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolreplication, rolconnlimit
  FROM pg_roles WHERE rolname IN (:'monitor_user', :'backup_user') ORDER BY rolname;
