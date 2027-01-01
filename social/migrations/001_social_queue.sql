-- TWmeme social posting queue (SQLite local store, migration 001).
-- Applied automatically by social/store.py on a local database file.
-- The Neon Postgres equivalent lives at
-- supabase/migrations/neon/005_social_posting.sql (not applied to production).

CREATE TABLE IF NOT EXISTS social_posts (
  id                    TEXT PRIMARY KEY,
  platform              TEXT NOT NULL CHECK (platform IN ('threads', 'instagram', 'facebook')),
  meme_id               TEXT NOT NULL,
  meme_phash            TEXT NOT NULL,
  source_platform       TEXT,
  run_date              TEXT NOT NULL,
  status                TEXT NOT NULL CHECK (status IN (
                          'pending_review', 'approved', 'publishing', 'posted',
                          'retry_wait', 'failed', 'rejected', 'skipped', 'verify_required'
                        )),
  caption               TEXT NOT NULL,
  image_url             TEXT NOT NULL,
  target_url            TEXT NOT NULL,
  idempotency_key       TEXT NOT NULL UNIQUE,
  score                 REAL NOT NULL DEFAULT 0,
  labels_json           TEXT NOT NULL DEFAULT '{}',
  missing_fields_json   TEXT NOT NULL DEFAULT '[]',
  reason                TEXT NOT NULL DEFAULT '',
  scheduled_for         TEXT,
  attempts              INTEGER NOT NULL DEFAULT 0,
  max_attempts          INTEGER NOT NULL DEFAULT 3,
  next_attempt_at       TEXT,
  remote_container_id   TEXT,
  remote_post_id        TEXT,
  fb_comment_id         TEXT,
  fb_comment_error      TEXT,
  last_error            TEXT,
  meta_json             TEXT NOT NULL DEFAULT '{}',
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL,
  posted_at             TEXT,
  UNIQUE (platform, meme_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_social_posts_active_slot
  ON social_posts (platform, run_date)
  WHERE status IN ('pending_review', 'approved', 'publishing', 'posted',
                   'retry_wait', 'verify_required', 'failed');

CREATE INDEX IF NOT EXISTS idx_social_posts_status
  ON social_posts (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_social_posts_platform_phash
  ON social_posts (platform, meme_phash);

CREATE TABLE IF NOT EXISTS social_post_attempts (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  post_id       TEXT NOT NULL REFERENCES social_posts(id) ON DELETE CASCADE,
  attempt_no    INTEGER NOT NULL,
  status        TEXT NOT NULL,
  http_status   INTEGER,
  error         TEXT,
  started_at    TEXT NOT NULL,
  finished_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS social_runs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  run_date      TEXT NOT NULL,
  platform      TEXT NOT NULL,
  started_at    TEXT NOT NULL,
  finished_at   TEXT,
  dry_run       INTEGER NOT NULL DEFAULT 1,
  summary_json  TEXT NOT NULL DEFAULT '{}'
);
