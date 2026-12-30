-- =================================================================
-- v2p migration: wear_events -- the stylist learns from what the
-- user actually wore, skipped, loved or disliked.
-- Apply in Supabase Dashboard -> SQL Editor (idempotent).
-- =================================================================

CREATE TABLE IF NOT EXISTS wear_events (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  item_ids    UUID[] NOT NULL DEFAULT '{}',
  event       TEXT NOT NULL CHECK (event IN ('wore','skipped','loved','disliked')),
  source      TEXT NOT NULL DEFAULT 'stylist_chat',
  -- Keep the fact even if the outfit is deleted later.
  outfit_id   UUID REFERENCES outfits(id) ON DELETE SET NULL,
  note        TEXT,
  created_at  TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS wear_events_user_created_idx
  ON wear_events (user_id, created_at DESC);

-- Append-only: no UPDATE / DELETE policies on purpose.
-- RLS policies are Supabase-only (they reference auth.uid() and the
-- `authenticated` role); on a plain Postgres (Aurora fallback) only the
-- table itself is created, since the app connects as the table owner.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
    ALTER TABLE wear_events ENABLE ROW LEVEL SECURITY;
    DROP POLICY IF EXISTS "wear_events_read_own"   ON wear_events;
    DROP POLICY IF EXISTS "wear_events_insert_own" ON wear_events;
    CREATE POLICY "wear_events_read_own"   ON wear_events FOR SELECT TO authenticated
      USING (auth.uid() = user_id);
    CREATE POLICY "wear_events_insert_own" ON wear_events FOR INSERT TO authenticated
      WITH CHECK (auth.uid() = user_id);
  ELSE
    RAISE NOTICE 'Skipping RLS policies: no authenticated role on this database.';
  END IF;
END
$$;
