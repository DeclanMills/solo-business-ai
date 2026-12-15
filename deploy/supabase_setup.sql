-- Solo Business AI: one-time Supabase setup (run in Supabase SQL Editor).
--
-- Run it AFTER the first deploy has applied the migrations (the API container
-- runs `alembic upgrade head` on start using MIGRATION_DATABASE_URL), then run
-- it again after any later migration that adds tables (it is idempotent).
--
-- What it does:
--   1. Creates `solo_app`: a LOGIN role that is NOT a superuser and has
--      NOBYPASSRLS, so PostgreSQL Row-Level Security always applies to the app.
--   2. Grants it data access (no DDL) on the platform tables.
--   3. Removes Supabase's `anon` / `authenticated` API roles from the platform
--      tables, so the public Supabase REST/GraphQL API cannot reach them.
--   4. Creates the PRIVATE Storage bucket for product files.
--
-- BEFORE RUNNING: replace CHANGE_ME_STRONG_PASSWORD below with a long random
-- password (e.g. from a password manager). Never commit the real value.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'solo_app') THEN
    CREATE ROLE solo_app LOGIN PASSWORD 'CHANGE_ME_STRONG_PASSWORD'
      NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;
  END IF;
END $$;

ALTER ROLE solo_app NOSUPERUSER NOBYPASSRLS;

GRANT USAGE ON SCHEMA public TO solo_app;

-- Regular tables: full DML for the app (RLS policies still decide which rows).
GRANT SELECT, INSERT, UPDATE, DELETE ON
  businesses, products, tasks, approvals, financial_entries, ai_usage_costs,
  agent_runs, deliverables, business_memory,
  storefront_listings, storefront_routes, orders, download_grants,
  stripe_events, external_actions,
  website_versions, business_domains, website_routes
TO solo_app;

-- Append-only / system tables (triggers also block changes).
GRANT SELECT, INSERT ON audit_logs TO solo_app;
GRANT SELECT, UPDATE ON system_state TO solo_app;
GRANT SELECT ON alembic_version TO solo_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO solo_app;

-- Keep the platform tables off the public Supabase Data API.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon, authenticated;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM anon, authenticated;

-- Private bucket for deliverables (buyers only ever get short-lived signed URLs).
INSERT INTO storage.buckets (id, name, public)
VALUES ('deliverables', 'deliverables', false)
ON CONFLICT (id) DO UPDATE SET public = false;

-- Check: should return solo_app | f | f
SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'solo_app';
