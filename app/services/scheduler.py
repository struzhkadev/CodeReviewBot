import logging
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.db import Database
from app.services.digest_service import DigestService

logger = logging.getLogger(__name__)


class DigestScheduler:
    """PostgreSQL-backed digest scheduler resilient to container restarts on Render."""

    def __init__(
        self,
        db: Database,
        digest_service: DigestService,
        bot: Bot,
        digest_hour_utc: int = 9,
    ) -> None:
        self._db = db
        self._digest_service = digest_service
        self._bot = bot
        self._digest_hour_utc = digest_hour_utc
        self._scheduler = AsyncIOScheduler(timezone=UTC)

    def start(self) -> None:
        self._scheduler.add_job(
            self.check_and_dispatch_digests,
            trigger="interval",
            minutes=20,
            id="digest_dispatcher",
            replace_existing=True,
            max_instances=1,
        )
        self._scheduler.start()
        logger.info(
            "Digest scheduler started (target hour >= %02d:00 UTC).",
            self._digest_hour_utc,
        )

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    async def check_and_dispatch_digests(self) -> None:
        now = datetime.now(UTC)
        if now.hour < self._digest_hour_utc:
            return

        repos = await self._db.list_repos()
        if not repos:
            return

        subscriptions = await self._db.get_active_digest_subscriptions()
        if not subscriptions:
            return

        cached_digests: dict[str, str] = {}

        for sub in subscriptions:
            chat_id = int(sub["chat_id"])
            frequency = sub.get("frequency", "daily")
            last_sent: datetime | None = sub.get("last_sent_at")

            if not _is_due(now, last_sent, frequency):
                continue

            try:
                if frequency not in cached_digests:
                    cached_digests[frequency] = await self._digest_service.build_digest_html(
                        frequency=frequency
                    )
                await _send_bot_html(self._bot, chat_id, cached_digests[frequency])
                await self._db.mark_digest_sent(chat_id, now)
                logger.info("Sent %s digest to chat_id=%d", frequency, chat_id)
            except Exception as exc:
                logger.error("Failed to send scheduled digest to %d: %s", chat_id, exc)


def _is_due(now: datetime, last_sent: datetime | None, frequency: str) -> bool:
    if last_sent is None:
        # First scheduled run: send daily today, or weekly on Mondays (weekday == 0)
        if frequency == "weekly":
            return now.weekday() == 0
        return True

    if last_sent.tzinfo is None:
        last_sent = last_sent.replace(tzinfo=UTC)

    # Never send twice on the same UTC calendar day
    if last_sent.date() == now.date():
        return False

    if frequency == "weekly":
        return (now - last_sent) >= timedelta(days=6, hours=20)

    # daily
    return (now - last_sent) >= timedelta(hours=20)


async def _send_bot_html(bot: Bot, chat_id: int, text: str, chunk_size: int = 3800) -> None:
    if len(text) <= chunk_size:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", disable_web_page_preview=True)
        return

    current: list[str] = []
    current_len = 0
    for line in text.splitlines(keepends=True):
        if current_len + len(line) > chunk_size and current:
            await bot.send_message(
                chat_id=chat_id,
                text="".join(current),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            current = []
            current_len = 0
        current.append(line)
        current_len += len(line)
    if current:
        await bot.send_message(
            chat_id=chat_id,
            text="".join(current),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
