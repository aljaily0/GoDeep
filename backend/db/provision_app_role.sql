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
-- psql 16 ignores the exit status of \quit, so every refusal below raises an SQL error instead: with ON_ERROR_STOP the
-- psql process then exits 3 (a plain \quit 3 would exit 0 and let the one-shot service look successful).
\getenv app_user AURORA_APP_DB_USER
\getenv app_password AURORA_APP_DB_PASSWORD
-- Optional (V6-18; generate with `python db/scram_verifier.py AURORA_APP_DB_PASSWORD`, stdlib only, password read from
-- the environment): a precomputed SCRAM verifier ('SCRAM-SHA-256$4096:salt$stored:server') in
-- AURORA_APP_DB_PASSWORD_SCRAM replaces the clear password in the ALTER ROLE statement, so nothing reusable appears in
-- pg_stat_activity / the server log. Generate it offline on a scratch PostgreSQL (SET password_encryption =
-- 'scram-sha-256'; CREATE ROLE tmp PASSWORD '<pw>'; SELECT rolpassword FROM pg_authid WHERE rolname = 'tmp'), or with
-- any SCRAM-SHA-256 implementation. AURORA_APP_DB_PASSWORD must still be set (non-empty) and is then ignored here.
\getenv app_scram AURORA_APP_DB_PASSWORD_SCRAM
\if :{?app_user}
\else
  \set app_user aurora_app
\endif
\if :{?app_password}
\else
  \echo 'AURORA_APP_DB_PASSWORD is not set; refusing to provision the application role'
  DO $$ BEGIN RAISE EXCEPTION 'AURORA_APP_DB_PASSWORD is not set; refusing to provision the application role'; END $$;
\endif
-- V6-18: keep the password out of the server log. log_statement / log_min_error_statement are superuser-only
-- settings, so this is best effort: applied when the provisioning role is a superuser, skipped otherwise (then use the
-- SCRAM verifier above, or make sure log_statement is not 'ddl'/'all' for the run).
SELECT 'SET log_statement = ''none''' WHERE (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) \gexec
SELECT 'SET log_min_error_statement = ''panic''' WHERE (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) \gexec
\if :{?app_scram}
  SELECT (:'app_scram' LIKE 'SCRAM-SHA-256$%') AS scram_ok \gset
  \if :scram_ok
    \set app_password :app_scram
  \else
    \echo 'AURORA_APP_DB_PASSWORD_SCRAM is not a SCRAM-SHA-256 verifier; refusing'
    DO $$ BEGIN RAISE EXCEPTION 'AURORA_APP_DB_PASSWORD_SCRAM is not a SCRAM-SHA-256 verifier; refusing'; END $$;
  \endif
\endif

SELECT (:'app_user' = '' OR :'app_password' = '' OR :'app_user' = current_user) AS bad \gset
\if :bad
  \echo 'AURORA_APP_DB_USER/PASSWORD empty, or app role equals the owner role; refusing'
  DO $$ BEGIN RAISE EXCEPTION 'AURORA_APP_DB_USER/PASSWORD empty, or app role equals the owner role; refusing'; END $$;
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
