"""Read-only Neon candidate source.

Security guard: sets `default_transaction_read_only = on` on the session and
wraps the single SELECT in a read-only transaction. Only SELECT statements are
issued; this module never writes to production Neon.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .models import Candidate


@dataclass
class CandidateFetch:
    candidates: list[Candidate]
    window: str  # "recent" or "all_fallback"
    recent_days: int
    rows_returned: int
    rows_scanned_all_image_cached: int = 0
    notes: list[str] = field(default_factory=list)


BASE_COLUMNS = """
  id::text, platform::text AS platform, source_url, media_url, cached_url,
  media_type::text AS media_type, title, ocr_text, description, tags,
  like_count, share_count, comment_count, trending_score, fetched_at,
  width, height, phash
"""


class NeonReadOnlySource:
    def __init__(self, url: str | None = None, *, max_rows: int = 5000):
        self.url = url or os.environ.get("NEON_DATABASE_URL") or os.environ.get("SOCIAL_NEON_URL")
        self.max_rows = max_rows

    def _require_url(self) -> str:
        if not self.url:
            raise RuntimeError(
                "NEON_DATABASE_URL is not set (expected in env or scraper/.env); value not printed"
            )
        return self.url

    async def fetch_candidates(self, recent_days: int = 30) -> CandidateFetch:
        try:
            import asyncpg
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("asyncpg is required for Neon reads; run with scraper/.venv Python") from e

        conn = await asyncpg.connect(self._require_url(), statement_cache_size=0)
        try:
            await conn.execute("SET default_transaction_read_only = on")
            readonly = await conn.fetchval("SHOW default_transaction_read_only")
            if str(readonly).lower() != "on":
                raise RuntimeError("failed to enforce read-only Neon session")
            async with conn.transaction(readonly=True):
                total = await conn.fetchval(
                    """
                    SELECT count(*) FROM public.memes
                    WHERE media_type = 'image'
                      AND cached_url IS NOT NULL AND btrim(cached_url) <> ''
                    """
                )
                rows = await conn.fetch(
                    f"""
                    SELECT {BASE_COLUMNS}
                    FROM public.memes
                    WHERE media_type = 'image'
                      AND cached_url IS NOT NULL AND btrim(cached_url) <> ''
                      AND fetched_at >= now() - make_interval(days => $1)
                    ORDER BY fetched_at DESC
                    LIMIT $2
                    """,
                    recent_days, self.max_rows,
                )
                window = "recent"
                notes: list[str] = []
                if not rows:
                    window = "all_fallback"
                    rows = await conn.fetch(
                        f"""
                        SELECT {BASE_COLUMNS}
                        FROM public.memes
                        WHERE media_type = 'image'
                          AND cached_url IS NOT NULL AND btrim(cached_url) <> ''
                        ORDER BY fetched_at DESC
                        LIMIT $1
                        """,
                        self.max_rows,
                    )
                    notes.append(
                        f"no image+cached rows in last {recent_days} days; fell back to all-time window"
                    )
        finally:
            await conn.close()

        return CandidateFetch(
            candidates=[Candidate.from_row(r) for r in rows],
            window=window,
            recent_days=recent_days,
            rows_returned=len(rows),
            rows_scanned_all_image_cached=int(total or 0),
            notes=notes,
        )
