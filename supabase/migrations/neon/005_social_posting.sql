-- ============================================================
-- TWmeme social posting queue (migration 005)
--
-- NOT APPLIED to production yet. Kept as a local migration file so the
-- platform/posting queue can move from local SQLite to Neon later.
--
-- Design notes:
--   - One row per (platform, meme_id); unique constraint prevents reposting
--     the same meme to the same platform.
--   - Partial unique index enforces at most one active/consumed slot per
--     platform per local run_date, except rejected rows (replacement).
--   - `idempotency_key` is stable per platform+meme for client-side guards.
--   - Attempts are recorded separately for retry summaries.
--   - Only the scraper role gets DML; web_anon receives no grants.
-- ============================================================

CREATE TABLE IF NOT EXISTS public.social_posts (
  id                    uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
  platform              text NOT NULL CHECK (platform IN ('threads', 'instagram', 'facebook')),
  meme_id               uuid NOT NULL REFERENCES public.memes(id),
  meme_phash            text NOT NULL,
  source_platform       text,
  run_date              date NOT NULL,
  status                text NOT NULL DEFAULT 'pending_review' CHECK (status IN (
                          'pending_review', 'approved', 'publishing', 'posted',
                          'retry_wait', 'failed', 'rejected', 'skipped', 'verify_required'
                        )),
  caption               text NOT NULL,
  image_url             text NOT NULL,
  target_url            text NOT NULL,
  idempotency_key       text NOT NULL UNIQUE,
  score                 double precision NOT NULL DEFAULT 0,
  labels                jsonb NOT NULL DEFAULT '{}'::jsonb,
  missing_fields        text[] NOT NULL DEFAULT '{}',
  reason                text NOT NULL DEFAULT '',
  scheduled_for         timestamptz,
  attempts              integer NOT NULL DEFAULT 0,
  max_attempts          integer NOT NULL DEFAULT 3,
  next_attempt_at       timestamptz,
  remote_container_id   text,
  remote_post_id        text,
  last_error            text,
  meta                  jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  posted_at             timestamptz,
  UNIQUE (platform, meme_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_social_posts_active_slot
  ON public.social_posts (platform, run_date)
  WHERE status IN ('pending_review', 'approved', 'publishing', 'posted',
                   'retry_wait', 'verify_required', 'failed');

CREATE INDEX IF NOT EXISTS idx_social_posts_status
  ON public.social_posts (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_social_posts_platform_phash
  ON public.social_posts (platform, meme_phash);

CREATE TABLE IF NOT EXISTS public.social_post_attempts (
  id            bigserial PRIMARY KEY,
  post_id       uuid NOT NULL REFERENCES public.social_posts(id) ON DELETE CASCADE,
  attempt_no    integer NOT NULL,
  status        text NOT NULL,
  http_status   integer,
  error         text,
  started_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.social_runs (
  id            bigserial PRIMARY KEY,
  run_date      date NOT NULL,
  platform      text NOT NULL,
  started_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz,
  dry_run       boolean NOT NULL DEFAULT true,
  summary       jsonb NOT NULL DEFAULT '{}'::jsonb
);

GRANT SELECT, INSERT, UPDATE, DELETE ON public.social_posts TO scraper;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.social_post_attempts TO scraper;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.social_runs TO scraper;
GRANT USAGE, SELECT ON SEQUENCE public.social_post_attempts_id_seq TO scraper;
GRANT USAGE, SELECT ON SEQUENCE public.social_runs_id_seq TO scraper;
