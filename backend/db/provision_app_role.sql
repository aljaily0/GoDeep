-- Idempotent application-role provisioning (increment 4). Run by the OWNER role (the one that runs Alembic),
-- AFTER `alembic upgrade head`, every deploy:  psql -v ON_ERROR_STOP=1 -f db/provision_app_role.sql
-- Connection comes from the standard PG* env vars; the app role name/password come from the environment
-- (AURORA_APP_DB_USER, AURORA_APP_DB_PASSWORD) so no secret is ever written to this file or to argv.
--
-- Result: a NOSUPERUSER NOBYPASSRLS role with DML + sequence grants only, so the Row-Level Security policies
-- (migrations 0024/0025/0027) are actually enforced for the application. UPDATE/DELETE/TRUNCATE are revoked on
-- the audit event table (append-only); the audit head table keeps UPDATE (the head advances on every append) but
-- loses DELETE/TRUNCATE. Safe to re-run; also the upgrade path for databases initialised with a superuser app role.
\set ON_ERROR_STOP on
\getenv app_user AURORA_APP_DB_USER
\getenv app_password AURORA_APP_DB_PASSWORD
\if :{?app_user}
\else
  \set app_user aurora_app
\endif
\if :{?app_password}
\else
  \echo 'AURORA_APP_DB_PASSWORD is not set; refusing to provision the application role'
  \quit 3
\endif
SELECT (:'app_user' = '' OR :'app_password' = '' OR :'app_user' = current_user) AS bad \gset
\if :bad
  \echo 'AURORA_APP_DB_USER/PASSWORD empty, or app role equals the owner role; refusing'
  \quit 3
\endif

SELECT format('CREATE ROLE %I LOGIN', :'app_user')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user') \gexec
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION',
              :'app_user', :'app_password') \gexec

SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'app_user') \gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'app_user') \gexec
SELECT format('REVOKE CREATE ON SCHEMA public FROM %I', :'app_user') \gexec
SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I', :'app_user') \gexec
SELECT format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', :'app_user') \gexec
-- tables/sequences created by future migrations (run by this owner) are usable by the app role automatically
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
              current_user, :'app_user') \gexec
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %I',
              current_user, :'app_user') \gexec

-- audit trail is append-only for the application
SELECT format('REVOKE UPDATE, DELETE, TRUNCATE ON %I FROM %I', t, :'app_user')
  FROM (VALUES ('enterprise_audit_events')) v(t) WHERE to_regclass('public.' || t) IS NOT NULL \gexec
SELECT format('REVOKE DELETE, TRUNCATE ON %I FROM %I', t, :'app_user')
  FROM (VALUES ('enterprise_audit_heads')) v(t) WHERE to_regclass('public.' || t) IS NOT NULL \gexec
-- the migration bookkeeping table is owner-only
SELECT format('REVOKE ALL ON alembic_version FROM %I', :'app_user') WHERE to_regclass('public.alembic_version') IS NOT NULL \gexec

SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :'app_user';
