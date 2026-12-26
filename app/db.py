import asyncio
import logging
from datetime import datetime
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tracked_repos (
    id SERIAL PRIMARY KEY,
    full_name TEXT UNIQUE NOT NULL,
    added_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS digest_settings (
    chat_id BIGINT PRIMARY KEY,
    frequency TEXT NOT NULL DEFAULT 'daily' CHECK (frequency IN ('daily', 'weekly')),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    last_sent_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS review_history (
    id SERIAL PRIMARY KEY,
    repo_full_name TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    pr_title TEXT,
    pr_url TEXT,
    secrets_found INTEGER NOT NULL DEFAULT 0,
    lint_issues INTEGER NOT NULL DEFAULT 0,
    verdict TEXT NOT NULL DEFAULT 'reviewed',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (repo_full_name, pr_number, head_sha)
);
"""


class Database:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def connect(self, retries: int = 6, delay: float = 2.5) -> None:
        last_exc: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                self._pool = await asyncpg.create_pool(
                    dsn=self._dsn,
                    min_size=1,
                    max_size=5,
                    command_timeout=30,
                )
                async with self._pool.acquire() as conn:
                    await conn.execute(SCHEMA_SQL)
                logger.info("PostgreSQL pool initialized and schema verified.")
                return
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "PostgreSQL connection attempt %d/%d failed: %s",
                    attempt,
                    retries,
                    exc,
                )
                if attempt < retries:
                    await asyncio.sleep(delay)
        raise RuntimeError(f"Could not connect to PostgreSQL after {retries} attempts") from last_exc

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
            logger.info("PostgreSQL pool closed.")

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("Database pool is not initialized")
        return self._pool

    async def ping(self) -> bool:
        if self._pool is None:
            return False
        try:
            async with self._pool.acquire() as conn:
                val = await conn.fetchval("SELECT 1")
                return val == 1
        except Exception as exc:
            logger.error("Database ping failed: %s", exc)
            return False

    # --- Tracked repositories ---
    async def add_repo(self, full_name: str, added_by: int | None = None) -> bool:
        normalized = full_name.strip().strip("/")
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                """
                INSERT INTO tracked_repos (full_name, added_by)
                VALUES ($1, $2)
                ON CONFLICT (full_name) DO NOTHING
                """,
                normalized,
                added_by,
            )
            return result.endswith("1")

    async def remove_repo(self, full_name: str) -> bool:
        normalized = full_name.strip().strip("/")
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM tracked_repos WHERE LOWER(full_name) = LOWER($1)",
                normalized,
            )
            return not result.endswith("0")

    async def list_repos(self) -> list[str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT full_name FROM tracked_repos ORDER BY created_at ASC")
            return [row["full_name"] for row in rows]

    # --- Digest settings ---
    async def ensure_chat_settings(
        self,
        chat_id: int,
        default_frequency: str = "daily",
    ) -> dict[str, Any]:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO digest_settings (chat_id, frequency, enabled)
                VALUES ($1, $2, TRUE)
                ON CONFLICT (chat_id) DO NOTHING
                """,
                chat_id,
                default_frequency,
            )
            row = await conn.fetchrow(
                "SELECT chat_id, frequency, enabled, last_sent_at FROM digest_settings WHERE chat_id = $1",
                chat_id,
            )
            return dict(row) if row else {}

    async def update_digest_schedule(
        self,
        chat_id: int,
        frequency: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        await self.ensure_chat_settings(chat_id)
        async with self.pool.acquire() as conn:
            if frequency is not None:
                await conn.execute(
                    "UPDATE digest_settings SET frequency = $2, updated_at = NOW() WHERE chat_id = $1",
                    chat_id,
                    frequency,
                )
            if enabled is not None:
                await conn.execute(
                    "UPDATE digest_settings SET enabled = $2, updated_at = NOW() WHERE chat_id = $1",
                    chat_id,
                    enabled,
                )
            row = await conn.fetchrow(
                "SELECT chat_id, frequency, enabled, last_sent_at FROM digest_settings WHERE chat_id = $1",
                chat_id,
            )
            return dict(row) if row else {}

    async def mark_digest_sent(self, chat_id: int, sent_at: datetime) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE digest_settings SET last_sent_at = $2, updated_at = NOW() WHERE chat_id = $1",
                chat_id,
                sent_at,
            )

    async def get_active_digest_subscriptions(self) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT chat_id, frequency, enabled, last_sent_at FROM digest_settings WHERE enabled = TRUE"
            )
            return [dict(r) for r in rows]

    # --- PR Review history ---
    async def was_pr_sha_reviewed(self, repo_full_name: str, pr_number: int, head_sha: str) -> bool:
        async with self.pool.acquire() as conn:
            val = await conn.fetchval(
                """
                SELECT 1 FROM review_history
                WHERE repo_full_name = $1 AND pr_number = $2 AND head_sha = $3
                """,
                repo_full_name,
                pr_number,
                head_sha,
            )
            return val == 1

    async def record_pr_review(
        self,
        repo_full_name: str,
        pr_number: int,
        head_sha: str,
        pr_title: str,
        pr_url: str,
        secrets_found: int,
        lint_issues: int,
        verdict: str,
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO review_history (
                    repo_full_name, pr_number, head_sha, pr_title, pr_url,
                    secrets_found, lint_issues, verdict
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                ON CONFLICT (repo_full_name, pr_number, head_sha) DO UPDATE
                SET secrets_found = EXCLUDED.secrets_found,
                    lint_issues = EXCLUDED.lint_issues,
                    verdict = EXCLUDED.verdict
                """,
                repo_full_name,
                pr_number,
                head_sha,
                pr_title,
                pr_url,
                secrets_found,
                lint_issues,
                verdict,
            )

    async def get_recent_reviews(self, limit: int = 5) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT repo_full_name, pr_number, pr_title, pr_url,
                       secrets_found, lint_issues, verdict, created_at
                FROM review_history
                ORDER BY created_at DESC
                LIMIT $1
                """,
                limit,
            )
            return [dict(r) for r in rows]
