"""Local SQLite queue/state store for social posts."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from .models import ACTIVE_SLOT_STATUSES, SocialPost

MIGRATION_PATH = Path(__file__).parent / "migrations" / "001_social_queue.sql"

_UPDATABLE = {
    "status", "caption", "image_url", "target_url", "score", "reason",
    "scheduled_for", "attempts", "max_attempts", "next_attempt_at",
    "remote_container_id", "remote_post_id", "fb_comment_id", "fb_comment_error",
    "last_error", "posted_at", "updated_at", "run_date", "labels_json",
    "missing_fields_json", "meta_json",
}

# Columns added after the first release. SQLite cannot add them via the
# idempotent CREATE TABLE, so migrate() ALTERs old databases in place.
_ADDED_COLUMNS = {
    "social_posts": (
        ("fb_comment_id", "TEXT"),
        ("fb_comment_error", "TEXT"),
    ),
}
_BACKLOG_STATUSES = (
    "pending_review", "approved", "publishing", "retry_wait", "verify_required",
)


def _iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            from datetime import timezone
            value = value.astimezone(timezone.utc)
        # Fixed-width microseconds keep lexical ordering aligned with time
        # ordering (claim_for_publish compares ISO strings in SQLite).
        return value.isoformat(timespec="microseconds")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _dt(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


class QueueStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 10000")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
        self.migrate()

    def migrate(self) -> None:
        sql = MIGRATION_PATH.read_text(encoding="utf-8")
        self.conn.executescript(sql)
        # Backfill columns added after the initial release so old queue files
        # (e.g. the VM's social_state.db) keep working without a manual step.
        for table, columns in _ADDED_COLUMNS.items():
            existing = {
                r["name"] for r in self.conn.execute(
                    f"PRAGMA table_info({table})"
                ).fetchall()
            }
            for col, decl in columns:
                if col not in existing:
                    self.conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {col} {decl}"
                    )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- helpers ----------------------------------------------------
    @staticmethod
    def _row_to_post(row) -> SocialPost | None:
        if row is None:
            return None
        d = dict(row)
        return SocialPost(
            id=d["id"],
            platform=d["platform"],
            meme_id=d["meme_id"],
            meme_phash=d["meme_phash"],
            run_date=date.fromisoformat(d["run_date"]),
            status=d["status"],
            caption=d["caption"],
            image_url=d["image_url"],
            target_url=d["target_url"],
            idempotency_key=d["idempotency_key"],
            score=float(d.get("score") or 0),
            labels=json.loads(d.get("labels_json") or "{}"),
            missing_fields=json.loads(d.get("missing_fields_json") or "[]"),
            reason=d.get("reason") or "",
            scheduled_for=_dt(d.get("scheduled_for")),
            attempts=int(d.get("attempts") or 0),
            max_attempts=int(d.get("max_attempts") or 3),
            next_attempt_at=_dt(d.get("next_attempt_at")),
            remote_container_id=d.get("remote_container_id"),
            remote_post_id=d.get("remote_post_id"),
            fb_comment_id=d.get("fb_comment_id"),
            fb_comment_error=d.get("fb_comment_error"),
            last_error=d.get("last_error"),
            meta=json.loads(d.get("meta_json") or "{}"),
            created_at=_dt(d.get("created_at")),
            updated_at=_dt(d.get("updated_at")),
            posted_at=_dt(d.get("posted_at")),
        )

    # ---- writes -----------------------------------------------------
    def add_post(self, post: SocialPost) -> bool:
        """Insert a post. Returns False on duplicate meme/platform/slot."""
        now = _iso(post.created_at or datetime.now().astimezone())
        try:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO social_posts (
                      id, platform, meme_id, meme_phash, source_platform, run_date,
                      status, caption, image_url, target_url, idempotency_key, score,
                      labels_json, missing_fields_json, reason, scheduled_for,
                      attempts, max_attempts, next_attempt_at, remote_container_id,
                      remote_post_id, fb_comment_id, fb_comment_error, last_error,
                      meta_json, created_at, updated_at, posted_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        post.id, post.platform, post.meme_id, post.meme_phash,
                        str(post.meta.get("source_platform") or ""), _iso(post.run_date),
                        post.status, post.caption, post.image_url, post.target_url,
                        post.idempotency_key, post.score,
                        json.dumps(post.labels, ensure_ascii=False, sort_keys=True),
                        json.dumps(post.missing_fields, ensure_ascii=False),
                        post.reason, _iso(post.scheduled_for), post.attempts, post.max_attempts,
                        _iso(post.next_attempt_at), post.remote_container_id,
                        post.remote_post_id, post.fb_comment_id, post.fb_comment_error,
                        post.last_error,
                        json.dumps(post.meta, ensure_ascii=False, sort_keys=True, default=str),
                        now, _iso(post.updated_at or post.created_at or datetime.now().astimezone()),
                        _iso(post.posted_at),
                    ),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def update_post(self, post_id: str, **fields) -> SocialPost | None:
        updates: dict[str, object] = {}
        for key, value in fields.items():
            if key not in _UPDATABLE:
                raise ValueError(f"column not updatable: {key}")
            if key in ("labels_json", "missing_fields_json", "meta_json"):
                value = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
            elif key in ("scheduled_for", "next_attempt_at", "posted_at", "updated_at", "run_date"):
                value = _iso(value)
            updates[key] = value
        updates.setdefault("updated_at", _iso(datetime.now().astimezone()))
        cols = ", ".join(f"{k} = ?" for k in updates)
        with self.conn:
            self.conn.execute(
                f"UPDATE social_posts SET {cols} WHERE id = ?",
                (*updates.values(), post_id),
            )
        return self.get_post(post_id)

    def claim_for_publish(self, post_id: str, now: datetime) -> bool:
        """Atomically move an approved or due retry_wait row to publishing."""
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE social_posts
                   SET status = 'publishing', updated_at = ?
                 WHERE id = ?
                   AND (status = 'approved' OR (status = 'retry_wait' AND (next_attempt_at IS NULL OR next_attempt_at <= ?)))
                """,
                (_iso(now), post_id, _iso(now)),
            )
            return cur.rowcount == 1

    def record_attempt(self, post_id: str, attempt_no: int, status: str,
                       *, http_status: int | None = None, error: str | None = None,
                       started_at: datetime, finished_at: datetime) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO social_post_attempts
                  (post_id, attempt_no, status, http_status, error, started_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (post_id, attempt_no, status, http_status, error, _iso(started_at), _iso(finished_at)),
            )

    def record_run(self, run_date: date, platform: str, started_at: datetime,
                   finished_at: datetime, dry_run: bool, summary: dict) -> int:
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO social_runs (run_date, platform, started_at, finished_at, dry_run, summary_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (_iso(run_date), platform, _iso(started_at), _iso(finished_at),
                 1 if dry_run else 0, json.dumps(summary, ensure_ascii=False, default=str)),
            )
            return int(cur.lastrowid)

    # ---- reads ------------------------------------------------------
    def get_post(self, post_id: str) -> SocialPost | None:
        row = self.conn.execute("SELECT * FROM social_posts WHERE id = ?", (post_id,)).fetchone()
        return self._row_to_post(row)

    def find_post(self, platform: str, meme_id: str) -> SocialPost | None:
        row = self.conn.execute(
            "SELECT * FROM social_posts WHERE platform = ? AND meme_id = ?", (platform, meme_id)
        ).fetchone()
        return self._row_to_post(row)

    def list_posts(self, *, platform: str | None = None, status: str | None = None,
                   run_date: date | str | None = None) -> list[SocialPost]:
        clauses = []
        args: list[object] = []
        if platform:
            clauses.append("platform = ?")
            args.append(platform)
        if status:
            clauses.append("status = ?")
            args.append(status)
        if run_date:
            clauses.append("run_date = ?")
            args.append(_iso(run_date))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM social_posts {where} ORDER BY created_at, id", args
        ).fetchall()
        return [self._row_to_post(r) for r in rows if r is not None]

    def active_slot(self, platform: str, run_date: date | str) -> SocialPost | None:
        placeholders = ",".join("?" for _ in ACTIVE_SLOT_STATUSES)
        row = self.conn.execute(
            f"SELECT * FROM social_posts WHERE platform = ? AND run_date = ? AND status IN ({placeholders}) LIMIT 1",
            (platform, _iso(run_date), *ACTIVE_SLOT_STATUSES),
        ).fetchone()
        return self._row_to_post(row)

    def known_meme_ids(self, platform: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT meme_id FROM social_posts WHERE platform = ?", (platform,)
        ).fetchall()
        return {r["meme_id"] for r in rows}

    def known_phash(self, platform: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT meme_phash FROM social_posts WHERE platform = ?", (platform,)
        ).fetchall()
        return {r["meme_phash"] for r in rows if r["meme_phash"]}

    def memes_used_on_date(self, run_date: date | str) -> set[str]:
        rows = self.conn.execute(
            "SELECT meme_id FROM social_posts WHERE run_date = ? AND status != 'rejected'",
            (_iso(run_date),),
        ).fetchall()
        return {r["meme_id"] for r in rows}

    def due_for_publish(self, now: datetime, platform: str | None = None) -> list[SocialPost]:
        rows = self.conn.execute(
            "SELECT * FROM social_posts WHERE status IN ('approved', 'retry_wait') ORDER BY created_at, id"
        ).fetchall()
        due: list[SocialPost] = []
        for row in rows:
            post = self._row_to_post(row)
            if post is None:
                continue
            if platform and post.platform != platform:
                continue
            if post.status == "retry_wait" and post.next_attempt_at is not None:
                nxt = post.next_attempt_at
                n = now if now.tzinfo else now.astimezone()
                if nxt.tzinfo is None:
                    nxt = nxt.replace(tzinfo=n.tzinfo)
                if nxt > n:
                    continue
            due.append(post)
        return due

    def recover_stale_publishing(self, now: datetime, stale_seconds: int) -> list[str]:
        """Move publishing rows older than stale_seconds to verify_required.

        A crash or disconnected process after claim_for_publish leaves a row in
        `publishing`; the remote side may or may not have accepted the post, so
        it must never be auto-republished. It becomes `verify_required` for a
        human to check the platform.
        """
        from datetime import timedelta, timezone
        current = now
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        cutoff = (current.astimezone(timezone.utc)
                  - timedelta(seconds=int(stale_seconds)))
        rows = self.conn.execute(
            "SELECT id, updated_at FROM social_posts WHERE status = 'publishing'"
        ).fetchall()
        recovered: list[str] = []
        with self.conn:
            for row in rows:
                updated = _dt(row["updated_at"])
                if updated is None:
                    continue
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if updated < cutoff:
                    self.conn.execute(
                        """
                        UPDATE social_posts
                           SET status = 'verify_required',
                               next_attempt_at = NULL,
                               last_error = ?,
                               updated_at = ?
                         WHERE id = ? AND status = 'publishing'
                        """,
                        (
                            "stale_publishing_recovered: worker crashed or lost connection; "
                            "check the platform before any manual retry",
                            _iso(now),
                            row["id"],
                        ),
                    )
                    recovered.append(row["id"])
        return recovered

    def posted_count_on(self, platform: str, day: date, tz=None) -> int:
        """Count successfully posted rows whose posted_at local date == day."""
        rows = self.conn.execute(
            "SELECT posted_at FROM social_posts WHERE platform = ? AND status = 'posted' "
            "AND posted_at IS NOT NULL",
            (platform,),
        ).fetchall()
        count = 0
        for row in rows:
            posted = _dt(row["posted_at"])
            if posted is None:
                continue
            if posted.tzinfo is not None and tz is not None:
                posted = posted.astimezone(tz)
            if posted.date() == day:
                count += 1
        return count

    def has_backlog(self, platform: str, before_date: date | str) -> bool:
        """True when older unfinished posts exist for this platform."""
        placeholders = ",".join("?" for _ in _BACKLOG_STATUSES)
        row = self.conn.execute(
            f"SELECT 1 FROM social_posts WHERE platform = ? AND run_date < ? "
            f"AND status IN ({placeholders}) LIMIT 1",
            (platform, _iso(before_date), *_BACKLOG_STATUSES),
        ).fetchone()
        return row is not None

    def fb_posts_missing_comment(self, *, limit: int = 20) -> list[SocialPost]:
        """Posted FB rows whose first comment is still missing (for backfill)."""
        rows = self.conn.execute(
            "SELECT * FROM social_posts WHERE platform = 'facebook' AND status = 'posted' "
            "AND remote_post_id IS NOT NULL AND remote_post_id != '' "
            "AND (fb_comment_id IS NULL OR fb_comment_id = '') "
            "ORDER BY posted_at DESC, id LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [self._row_to_post(r) for r in rows if r is not None]

    def list_runs(self, limit: int = 10) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM social_runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["summary"] = json.loads(d.pop("summary_json") or "{}")
            except json.JSONDecodeError:
                d["summary"] = {}
            out.append(d)
        return out

    def attempts_for(self, post_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM social_post_attempts WHERE post_id = ? ORDER BY attempt_no, id",
            (post_id,),
        ).fetchall()
        return [dict(r) for r in rows]
