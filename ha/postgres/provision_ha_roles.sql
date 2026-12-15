-- Idempotent HA role provisioning. Run as the cluster SUPERUSER (postgres) against the write endpoint
-- (HAProxy -> Patroni leader) by provision-roles.sh. Nothing secret is in this file or on argv, and (V6-18) no
-- plaintext password ever appears in a statement: provision-roles.sh passes pre-computed SCRAM-SHA-256 VERIFIERS
-- in AURORA_MONITOR_DB_VERIFIER / AURORA_BACKUP_DB_VERIFIER (read with \getenv); the server stores a verifier as-is.
--
--   aurora_monitor  postgres_exporter. LOGIN, member of pg_monitor only. NOSUPERUSER NOBYPASSRLS: it can read
--                   statistics but NOT application tables (pg_monitor does not grant SELECT on user tables).
--   aurora_backup   pg_dump for scheduled backups. LOGIN, BYPASSRLS (pg_dump sets row_security=off, which errors on
--                   FORCE ROW LEVEL SECURITY tables unless the role is a superuser or has BYPASSRLS) plus the NARROWEST
--                   grants pg_dump of the application schema needs (V6-04): USAGE on schema public, SELECT on its
--                   tables and sequences, and default privileges so tables created later by the owner role are
--                   covered. It is deliberately NOT a member of pg_read_all_data: that predefined role also grants
--                   SELECT on pg_authid, i.e. every role's password verifier, and the dump never needs it.
--                   WRITE PROTECTION relies on the ABSENCE of any write grant to this role (and to PUBLIC), not on
--                   default_transaction_read_only below, which the role can simply SET off. Do not GRANT it more.
-- The application role (aurora_app, backend/db/provision_app_role.sql) is untouched and stays NOBYPASSRLS.
--
-- Optional environment: AURORA_DB_NAME (default ai_business_os), AURORA_DB_OWNER (default aurora: the role that
-- runs Alembic and therefore owns the tables; default privileges are attached to it).
\set ON_ERROR_STOP on
\getenv monitor_user AURORA_MONITOR_DB_USER
\getenv monitor_verifier AURORA_MONITOR_DB_VERIFIER
\getenv backup_user AURORA_BACKUP_DB_USER
\getenv backup_verifier AURORA_BACKUP_DB_VERIFIER
\getenv app_database AURORA_DB_NAME
\getenv table_owner AURORA_DB_OWNER
\if :{?monitor_user}
\else
  \set monitor_user aurora_monitor
\endif
\if :{?backup_user}
\else
  \set backup_user aurora_backup
\endif
\if :{?app_database}
\else
  \set app_database ai_business_os
\endif
\if :{?table_owner}
\else
  \set table_owner aurora
\endif
\if :{?monitor_verifier}
\else
  \echo 'AURORA_MONITOR_DB_VERIFIER is not set (run provision-roles.sh, not psql directly); refusing to provision'
  \quit 3
\endif
\if :{?backup_verifier}
\else
  \echo 'AURORA_BACKUP_DB_VERIFIER is not set (run provision-roles.sh, not psql directly); refusing to provision'
  \quit 3
\endif
-- only names and the (non-secret, salted) verifiers are ever interpolated into statements below
SELECT (:'monitor_verifier' NOT LIKE 'SCRAM-SHA-256$%' OR :'backup_verifier' NOT LIKE 'SCRAM-SHA-256$%'
        OR :'monitor_verifier' = :'backup_verifier' OR :'monitor_user' = :'backup_user'
        OR :'monitor_user' IN ('postgres', 'aurora', 'replicator') OR :'backup_user' IN ('postgres', 'aurora', 'replicator')) AS bad \gset
\if :bad
  \echo 'not a SCRAM verifier, identical monitor/backup roles, or a reserved role name; refusing'
  \quit 3
\endif
SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'app_database') AS db_exists \gset
\if :db_exists
\else
  \echo 'application database does not exist yet (Patroni post-init creates it); re-run once the cluster is bootstrapped'
  \quit 3
\endif

-- keep the verifiers (and the role statements) out of the server log whatever log_statement says
SET log_statement = 'none';

SELECT format('CREATE ROLE %I LOGIN', :'monitor_user')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'monitor_user') \gexec
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION CONNECTION LIMIT 5',
              :'monitor_user', :'monitor_verifier') \gexec
SELECT format('GRANT pg_monitor TO %I', :'monitor_user') \gexec

SELECT format('CREATE ROLE %I LOGIN', :'backup_user')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'backup_user') \gexec
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION CONNECTION LIMIT 3',
              :'backup_user', :'backup_verifier') \gexec
-- earlier versions of this script granted pg_read_all_data (readable pg_authid): take it away on existing clusters
SELECT format('REVOKE pg_read_all_data FROM %I', :'backup_user')
 WHERE pg_has_role(:'backup_user', 'pg_read_all_data', 'MEMBER') \gexec
-- defence in depth only (the role can SET this off): the real protection is that no write grant exists
SELECT format('ALTER ROLE %I SET default_transaction_read_only = on', :'backup_user') \gexec

-- grants are per database: switch to the application database (the role/password changes above are cluster-wide)
\connect :app_database
SET log_statement = 'none';
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'backup_user') \gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'backup_user') \gexec
SELECT format('GRANT SELECT ON ALL TABLES IN SCHEMA public TO %I', :'backup_user') \gexec
SELECT format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', :'backup_user') \gexec
-- tables/sequences created later by the owner role (Alembic) are readable by the backup role automatically
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT ON TABLES TO %I', :'table_owner', :'backup_user')
 WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'table_owner') \gexec
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT ON SEQUENCES TO %I', :'table_owner', :'backup_user')
 WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'table_owner') \gexec

-- summary (no secrets)
SELECT rolname, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolreplication, rolconnlimit,
       pg_has_role(rolname, 'pg_read_all_data', 'MEMBER') AS pg_read_all_data
  FROM pg_roles WHERE rolname IN (:'monitor_user', :'backup_user') ORDER BY rolname;
