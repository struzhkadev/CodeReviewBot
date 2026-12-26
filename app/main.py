import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from aiogram import Bot, Dispatcher
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from app.bot.handlers import BotContext, create_bot_router
from app.config import get_settings
from app.db import Database
from app.services.digest_service import DigestService
from app.services.github_client import GitHubClient, verify_github_signature
from app.services.llm_reviewer import GeminiReviewer
from app.services.review_pipeline import PRReviewPipeline
from app.services.scanners import is_tool_available
from app.services.scheduler import DigestScheduler

settings = get_settings()

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("app.main")


class AppState:
    db: Database
    github: GitHubClient
    gemini: GeminiReviewer
    digest_service: DigestService
    review_pipeline: PRReviewPipeline
    scheduler: DigestScheduler
    bot: Bot
    dp: Dispatcher
    polling_task: asyncio.Task[None] | None = None


state = AppState()


async def broadcast_pr_notification(html_text: str) -> None:
    targets: set[int] = set()
    if settings.telegram_chat_id:
        targets.add(settings.telegram_chat_id)
    subs = await state.db.get_active_digest_subscriptions()
    for s in subs:
        targets.add(int(s["chat_id"]))
    for chat_id in targets:
        try:
            await state.bot.send_message(
                chat_id=chat_id,
                text=html_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning("Could not deliver PR alert to chat %d: %s", chat_id, exc)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    logger.info("Starting AI Code Review Bot service...")

    state.db = Database(settings.normalized_database_url)
    await state.db.connect()

    # Seed default repositories and default Telegram chat if provided in env
    for repo in settings.parsed_default_repos:
        await state.db.add_repo(repo)
    if settings.telegram_chat_id:
        await state.db.ensure_chat_settings(settings.telegram_chat_id)

    state.github = GitHubClient(settings.github_token)
    state.gemini = GeminiReviewer(
        api_key=settings.gemini_api_key,
        model=settings.gemini_model,
    )
    state.digest_service = DigestService(
        db=state.db,
        github=state.github,
        gemini=state.gemini,
    )
    state.review_pipeline = PRReviewPipeline(
        db=state.db,
        github=state.github,
        gemini=state.gemini,
        notify_callback=broadcast_pr_notification,
    )

    state.bot = Bot(token=settings.telegram_bot_token)
    state.dp = Dispatcher()
    bot_ctx = BotContext(
        settings=settings,
        db=state.db,
        github=state.github,
        gemini=state.gemini,
        digest_service=state.digest_service,
        review_pipeline=state.review_pipeline,
    )
    state.dp.include_router(create_bot_router(bot_ctx))

    state.scheduler = DigestScheduler(
        db=state.db,
        digest_service=state.digest_service,
        bot=state.bot,
        digest_hour_utc=settings.digest_hour_utc,
    )
    state.scheduler.start()

    # Delete any stale Telegram webhook and start background long-polling
    try:
        await state.bot.delete_webhook(drop_pending_updates=True)
    except Exception as exc:
        logger.warning("Telegram delete_webhook warning: %s", exc)

    state.polling_task = asyncio.create_task(
        state.dp.start_polling(state.bot, handle_signals=False),
        name="telegram_polling",
    )
    logger.info("Telegram polling and FastAPI webhook server are up.")

    try:
        yield
    finally:
        logger.info("Shutting down AI Code Review Bot...")
        state.scheduler.shutdown()
        if state.polling_task and not state.polling_task.done():
            state.polling_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await state.polling_task
        await state.bot.session.close()
        await state.gemini.close()
        await state.github.close()
        await state.db.close()


app = FastAPI(
    title="AI Code Review & DevOps Assistant",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/")
async def root() -> dict[str, Any]:
    return {
        "service": "ai-code-review-bot",
        "status": "running",
        "endpoints": {
            "health": "/health",
            "github_webhook": "/webhook/github",
        },
    }


@app.get("/health")
async def healthcheck() -> JSONResponse:
    db_healthy = await state.db.ping()
    payload = {
        "status": "ok" if db_healthy else "degraded",
        "postgres": "connected" if db_healthy else "unreachable",
        "scanners": {
            "gitleaks": is_tool_available("gitleaks"),
            "ruff": is_tool_available("ruff"),
        },
        "llm_model": state.gemini.active_model,
    }
    status_code = 200 if db_healthy else 503
    return JSONResponse(content=payload, status_code=status_code)


@app.post("/webhook/github")
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: str | None = Header(default=None, alias="X-GitHub-Event"),
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
) -> JSONResponse:
    raw_body = await request.body()

    if not verify_github_signature(raw_body, x_hub_signature_256, settings.github_webhook_secret):
        logger.warning("Rejected GitHub webhook with invalid HMAC signature.")
        raise HTTPException(status_code=401, detail="Invalid X-Hub-Signature-256")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Malformed JSON payload") from exc

    if x_github_event == "ping":
        repo_name = (payload.get("repository") or {}).get("full_name")
        if repo_name:
            await state.db.add_repo(repo_name)
        return JSONResponse(
            status_code=200,
            content={"message": "pong", "tracked_repo": repo_name},
        )

    if x_github_event == "pull_request":
        action = payload.get("action")
        pr_obj = payload.get("pull_request") or {}
        repo_name = (payload.get("repository") or {}).get("full_name")
        pr_number = payload.get("number") or pr_obj.get("number")

        if action in ("opened", "synchronize", "reopened") and repo_name and pr_number:
            logger.info("Queued PR review for %s#%s (action=%s)", repo_name, pr_number, action)
            background_tasks.add_task(
                _safe_background_pr_review,
                repo_full_name=str(repo_name),
                pr_number=int(pr_number),
            )
            return JSONResponse(
                status_code=202,
                content={
                    "status": "accepted",
                    "repo": repo_name,
                    "pr_number": pr_number,
                    "action": action,
                },
            )

        return JSONResponse(
            status_code=200,
            content={"status": "ignored", "reason": f"Unhandled PR action: {action}"},
        )

    return JSONResponse(
        status_code=200,
        content={"status": "ignored", "event": x_github_event},
    )


async def _safe_background_pr_review(repo_full_name: str, pr_number: int) -> None:
    try:
        await state.review_pipeline.process_pull_request(repo_full_name, pr_number)
    except Exception:
        logger.exception("Background PR review failed for %s#%d", repo_full_name, pr_number)
