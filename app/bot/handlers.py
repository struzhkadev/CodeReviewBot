import html
import logging
from dataclasses import dataclass

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.config import Settings
from app.db import Database
from app.services.digest_service import DigestService
from app.services.github_client import GitHubClient
from app.services.llm_reviewer import GeminiReviewer
from app.services.review_pipeline import PRReviewPipeline
from app.services.scanners import is_tool_available

logger = logging.getLogger(__name__)


@dataclass
class BotContext:
    settings: Settings
    db: Database
    github: GitHubClient
    gemini: GeminiReviewer
    digest_service: DigestService
    review_pipeline: PRReviewPipeline


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Дайджест (24ч)", callback_data="digest:daily"),
                InlineKeyboardButton(text="📅 Дайджест (7д)", callback_data="digest:weekly"),
            ],
            [
                InlineKeyboardButton(text="⏰ Расписание дайджеста", callback_data="menu:schedule"),
                InlineKeyboardButton(text="📦 Репозитории", callback_data="menu:repos"),
            ],
            [
                InlineKeyboardButton(text="🔍 Аудит репо (ИИ)", callback_data="menu:audit"),
                InlineKeyboardButton(text="🩺 Статус системы", callback_data="menu:status"),
            ],
        ]
    )


def schedule_kb(current_freq: str, enabled: bool) -> InlineKeyboardMarkup:
    daily_label = "✅ Раз в день" if (enabled and current_freq == "daily") else "Раз в день"
    weekly_label = "✅ Раз в неделю" if (enabled and current_freq == "weekly") else "Раз в неделю"
    off_label = "✅ Отключён" if not enabled else "🔕 Отключить"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=daily_label, callback_data="sched:daily"),
                InlineKeyboardButton(text=weekly_label, callback_data="sched:weekly"),
            ],
            [InlineKeyboardButton(text=off_label, callback_data="sched:off")],
            [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:home")],
        ]
    )


def create_bot_router(ctx: BotContext) -> Router:
    router = Router(name="main_router")

    @router.message(Command("start", "help"))
    async def cmd_start(message: Message) -> None:
        chat_id = message.chat.id
        sched = await ctx.db.ensure_chat_settings(chat_id)
        freq_ru = "раз в день" if sched.get("frequency") == "daily" else "раз в неделю"
        state_ru = f"включён ({freq_ru})" if sched.get("enabled", True) else "отключён"

        text = (
            "🤖 <b>AI Code Review &amp; DevOps Assistant</b>\n\n"
            "Я автоматически проверяю Pull Request'ы по GitHub Webhooks "
            "(поиск секретов <code>gitleaks</code>, линтер <code>ruff</code>, проверка Dockerfile/YAML и ревью от Gemini AI), "
            "умею проводить полный аудит репозиториев и присылать дайджесты команды.\n\n"
            f"⏰ Автодайджест для этого чата: <b>{state_ru}</b>\n\n"
            "<b>Основные команды:</b>\n"
            "• <code>/add owner/repo</code> — добавить репо в отслеживание\n"
            "• <code>/remove owner/repo</code> — убрать репо\n"
            "• <code>/repos</code> — список отслеживаемых репозиториев\n"
            "• <code>/analyze owner/repo</code> — полный ИИ-аудит проекта, багов и оптимизаций\n"
            "• <code>/review owner/repo 1</code> — запустить ревью конкретного PR вручную\n"
            "• <code>/digest</code> — получить сводку прямо сейчас\n"
            "• <code>/schedule</code> — выбрать частоту дайджеста (день / неделя)\n"
            "• <code>/status</code> — DevOps-статус контейнера и БД"
        )
        await message.answer(text, parse_mode="HTML", reply_markup=main_menu_kb())

    @router.message(Command("add"))
    async def cmd_add_repo(message: Message) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or "/" not in parts[1].strip():
            await message.answer(
                "Укажи репозиторий в формате <code>/add owner/repo</code>\n"
                "Пример: <code>/add tiangolo/fastapi</code>",
                parse_mode="HTML",
            )
            return

        repo_name = _clean_repo_arg(parts[1])
        wait_msg = await message.answer(f"🔎 Проверяю доступ к <code>{html.escape(repo_name)}</code>...", parse_mode="HTML")
        try:
            info = await ctx.github.get_repo_info(repo_name)
            canonical_name = info.get("full_name", repo_name)
            added = await ctx.db.add_repo(canonical_name, added_by=message.chat.id)
            await ctx.db.ensure_chat_settings(message.chat.id)
            if added:
                await wait_msg.edit_text(
                    f"✅ Репозиторий <b>{html.escape(canonical_name)}</b> добавлен в дайджест!\n"
                    f"Хочешь сразу провести полный ИИ-аудит кода? Жми:\n"
                    f"<code>/analyze {html.escape(canonical_name)}</code>",
                    parse_mode="HTML",
                    reply_markup=main_menu_kb(),
                )
            else:
                await wait_msg.edit_text(
                    f"ℹ️ Репозиторий <b>{html.escape(canonical_name)}</b> уже есть в списке.",
                    parse_mode="HTML",
                    reply_markup=main_menu_kb(),
                )
        except Exception as exc:
            logger.warning("Repo check failed for %s: %s", repo_name, exc)
            await wait_msg.edit_text(
                f"❌ Не удалось найти репозиторий <code>{html.escape(repo_name)}</code>.\n"
                "Проверь правильность названия и права <code>GITHUB_TOKEN</code> (scope <code>repo</code>).",
                parse_mode="HTML",
            )

    @router.message(Command("remove"))
    async def cmd_remove_repo(message: Message) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2:
            await message.answer("Формат: <code>/remove owner/repo</code>", parse_mode="HTML")
            return
        repo_name = _clean_repo_arg(parts[1])
        removed = await ctx.db.remove_repo(repo_name)
        if removed:
            await message.answer(f"🗑 Репозиторий <code>{html.escape(repo_name)}</code> удалён из списка.", parse_mode="HTML")
        else:
            await message.answer(f"ℹ️ Репозиторий <code>{html.escape(repo_name)}</code> не найден в отслеживаемых.", parse_mode="HTML")

    @router.message(Command("repos"))
    async def cmd_repos(message: Message) -> None:
        text, kb = await _build_repos_view(ctx)
        await message.answer(text, parse_mode="HTML", reply_markup=kb)

    @router.message(Command("schedule"))
    async def cmd_schedule(message: Message) -> None:
        sched = await ctx.db.ensure_chat_settings(message.chat.id)
        text = _format_schedule_text(sched, ctx.settings.digest_hour_utc)
        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=schedule_kb(sched.get("frequency", "daily"), sched.get("enabled", True)),
        )

    @router.message(Command("digest"))
    async def cmd_digest(message: Message) -> None:
        sched = await ctx.db.ensure_chat_settings(message.chat.id)
        freq = sched.get("frequency", "daily")
        wait_msg = await message.answer("⏳ Собираю статистику по репозиториям и коммитам из GitHub...")
        digest_html = await ctx.digest_service.build_digest_html(frequency=freq)
        await wait_msg.delete()
        await _send_chunked_html(message, digest_html, reply_markup=main_menu_kb())

    @router.message(Command("analyze"))
    async def cmd_analyze(message: Message) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or "/" not in parts[1]:
            repos = await ctx.db.list_repos()
            hint = (
                "Укажи репозиторий: <code>/analyze owner/repo</code>\n"
                "Бот изучит структуру файлов, определит что за проект, найдёт мелкие и крупные ошибки в коде и даст советы по оптимизации."
            )
            kb = _audit_repos_kb(repos) if repos else main_menu_kb()
            await message.answer(hint, parse_mode="HTML", reply_markup=kb)
            return

        repo_name = _clean_repo_arg(parts[1])
        await _execute_repo_audit(message, ctx, repo_name)

    @router.message(Command("review"))
    async def cmd_manual_review(message: Message) -> None:
        parts = (message.text or "").split()
        if len(parts) < 3 or not parts[2].lstrip("#").isdigit():
            await message.answer(
                "Формат ручного запуска ревью PR:\n<code>/review owner/repo 12</code>",
                parse_mode="HTML",
            )
            return
        repo_name = _clean_repo_arg(parts[1])
        pr_number = int(parts[2].lstrip("#"))
        wait_msg = await message.answer(
            f"🔍 Запускаю проверку <b>{html.escape(repo_name)}#{pr_number}</b> "
            "(секреты + линтер + Gemini AI)...",
            parse_mode="HTML",
        )
        try:
            res = await ctx.review_pipeline.process_pull_request(repo_name, pr_number, force=True)
            await wait_msg.edit_text(
                f"✅ Ревью опубликовано в PR!\n"
                f"📌 Вердикт: <b>{html.escape(res.get('verdict', ''))}</b>\n"
                f"🛡 Секреты: <b>{res.get('secrets_found', 0)}</b> | "
                f"🧹 Линтер: <b>{res.get('lint_issues', 0)}</b>\n"
                f"🔗 <a href=\"{res['pr_url']}\">Открыть комментарий на GitHub</a>",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.exception("Manual PR review failed")
            await wait_msg.edit_text(
                f"❌ Ошибка при проверке PR: <code>{html.escape(str(exc))}</code>",
                parse_mode="HTML",
            )

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        status_html = await _build_status_html(ctx, message.chat.id)
        await message.answer(status_html, parse_mode="HTML", reply_markup=main_menu_kb())

    # --- Inline button callbacks ---
    @router.callback_query(F.data == "menu:home")
    async def cb_home(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(
                "🤖 <b>Главное меню AI Code Review Bot</b>\nВыбери действие:",
                parse_mode="HTML",
                reply_markup=main_menu_kb(),
            )

    @router.callback_query(F.data == "menu:repos")
    async def cb_repos(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            text, kb = await _build_repos_view(ctx)
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)

    @router.callback_query(F.data == "menu:audit")
    async def cb_audit_menu(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            repos = await ctx.db.list_repos()
            if repos:
                await callback.message.edit_text(
                    "🔍 <b>Выбери репозиторий для полного ИИ-аудита</b>\n"
                    "(или отправь <code>/analyze owner/repo</code> для любого другого репо):",
                    parse_mode="HTML",
                    reply_markup=_audit_repos_kb(repos),
                )
            else:
                await callback.message.edit_text(
                    "🔍 Отправь команду <code>/analyze owner/repo</code> для оценки любого репозитория,\n"
                    "или сначала добавь репо через <code>/add owner/repo</code>.",
                    parse_mode="HTML",
                    reply_markup=main_menu_kb(),
                )

    @router.callback_query(F.data.startswith("audit:"))
    async def cb_run_audit(callback: CallbackQuery) -> None:
        await callback.answer("Запускаю аудит репозитория...")
        repo_name = (callback.data or "").removeprefix("audit:")
        if callback.message and repo_name:
            await _execute_repo_audit(callback.message, ctx, repo_name)

    @router.callback_query(F.data == "menu:schedule")
    async def cb_schedule_menu(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            sched = await ctx.db.ensure_chat_settings(callback.message.chat.id)
            text = _format_schedule_text(sched, ctx.settings.digest_hour_utc)
            await callback.message.edit_text(
                text,
                parse_mode="HTML",
                reply_markup=schedule_kb(sched.get("frequency", "daily"), sched.get("enabled", True)),
            )

    @router.callback_query(F.data.startswith("sched:"))
    async def cb_update_schedule(callback: CallbackQuery) -> None:
        action = (callback.data or "").removeprefix("sched:")
        if not callback.message:
            return
        chat_id = callback.message.chat.id
        if action == "off":
            sched = await ctx.db.update_digest_schedule(chat_id, enabled=False)
            await callback.answer("Автодайджест отключён")
        elif action in ("daily", "weekly"):
            sched = await ctx.db.update_digest_schedule(chat_id, frequency=action, enabled=True)
            label = "Раз в день" if action == "daily" else "Раз в неделю"
            await callback.answer(f"Установлено: {label}")
        else:
            await callback.answer()
            return

        text = _format_schedule_text(sched, ctx.settings.digest_hour_utc)
        await callback.message.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=schedule_kb(sched.get("frequency", "daily"), sched.get("enabled", True)),
        )

    @router.callback_query(F.data.startswith("digest:"))
    async def cb_run_digest(callback: CallbackQuery) -> None:
        freq = (callback.data or "").removeprefix("digest:")
        if freq not in ("daily", "weekly"):
            freq = "daily"
        await callback.answer("Собираю дайджест...")
        if callback.message:
            wait_msg = await callback.message.answer("⏳ Собираю статистику PR и коммитов из GitHub...")
            digest_html = await ctx.digest_service.build_digest_html(frequency=freq)
            await wait_msg.delete()
            await _send_chunked_html(callback.message, digest_html, reply_markup=main_menu_kb())

    @router.callback_query(F.data == "menu:status")
    async def cb_status(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            status_html = await _build_status_html(ctx, callback.message.chat.id)
            await callback.message.edit_text(status_html, parse_mode="HTML", reply_markup=main_menu_kb())

    return router


async def _execute_repo_audit(message: Message, ctx: BotContext, repo_name: str) -> None:
    wait_msg = await message.answer(
        f"🧠 Сканирую дерево файлов и исходный код <b>{html.escape(repo_name)}</b>...\n"
        "<i>Обычно это занимает 15–30 секунд.</i>",
        parse_mode="HTML",
    )
    try:
        snapshot = await ctx.github.fetch_repo_snapshot_for_audit(repo_name)
        report_md = await ctx.gemini.analyze_repository(snapshot)
        await wait_msg.delete()

        header = (
            f"🔍 <b>Полный аудит репозитория: {html.escape(snapshot['full_name'])}</b>\n"
            f"📂 Проанализировано ключевых файлов: <b>{len(snapshot['sampled_files'])}</b> "
            f"(всего в репо: {snapshot['total_files_count']})\n"
            "────────────────────\n\n"
        )
        full_text = header + html.escape(report_md)
        await _send_chunked_html(message, full_text, reply_markup=main_menu_kb())
    except Exception as exc:
        logger.exception("Repository audit failed for %s", repo_name)
        await wait_msg.edit_text(
            f"❌ Не удалось выполнить аудит <code>{html.escape(repo_name)}</code>:\n"
            f"<code>{html.escape(str(exc))}</code>",
            parse_mode="HTML",
        )


async def _build_repos_view(ctx: BotContext) -> tuple[str, InlineKeyboardMarkup]:
    repos = await ctx.db.list_repos()
    if not repos:
        text = (
            "📦 <b>Отслеживаемые репозитории</b>\n\n"
            "Список пока пуст.\n"
            "Добавь репозиторий командой:\n"
            "<code>/add owner/repo</code>\n\n"
            "<i>Также репозитории добавляются автоматически, когда от них приходит первый GitHub Webhook.</i>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:home")]]
        )
        return text, kb

    lines = ["📦 <b>Отслеживаемые репозитории:</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    for idx, r in enumerate(repos, start=1):
        lines.append(f"{idx}. <code>{html.escape(r)}</code>")
        if len(r.encode("utf-8")) <= 55:
            buttons.append([InlineKeyboardButton(text=f"🔍 Аудит {r}", callback_data=f"audit:{r}")])
    lines.append("\nДобавить: <code>/add owner/repo</code>\nУдалить: <code>/remove owner/repo</code>")
    buttons.append([InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def _audit_repos_kb(repos: list[str]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for r in repos[:8]:
        if len(r.encode("utf-8")) <= 55:
            rows.append([InlineKeyboardButton(text=f"🔍 {r}", callback_data=f"audit:{r}")])
    rows.append([InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_schedule_text(sched: dict, hour_utc: int) -> str:
    enabled = sched.get("enabled", True)
    freq = sched.get("frequency", "daily")
    freq_label = "Раз в день (за 24 часа)" if freq == "daily" else "Раз в неделю (за 7 дней)"
    status_str = f"🟢 Включён — <b>{freq_label}</b>" if enabled else "🔴 Отключён"
    msk_hour = (hour_utc + 3) % 24
    return (
        "⏰ <b>Настройка регулярного дайджеста в Telegram</b>\n\n"
        f"Текущий режим: {status_str}\n"
        f"Время рассылки: ~<code>{hour_utc:02d}:00 UTC</code> (<code>{msk_hour:02d}:00 МСК</code>)\n\n"
        "<i>Если за выбранный период в репо не было PR, бот автоматически пришлёт сводку по коммитам, авторам и веткам.</i>"
    )


async def _build_status_html(ctx: BotContext, chat_id: int) -> str:
    db_ok = await ctx.db.ping()
    repos = await ctx.db.list_repos()
    sched = await ctx.db.ensure_chat_settings(chat_id)
    recent = await ctx.db.get_recent_reviews(limit=5)
    gitleaks_ok = is_tool_available("gitleaks")
    ruff_ok = is_tool_available("ruff")

    freq_str = (
        ("раз в день" if sched.get("frequency") == "daily" else "раз в неделю")
        if sched.get("enabled", True)
        else "выключен"
    )

    lines = [
        "🩺 <b>DevOps-статус сервиса</b>\n",
        f"🗄 PostgreSQL: {'🟢 Connected' if db_ok else '🔴 Error'}",
        f"🛡 Gitleaks binary: {'🟢 Installed' if gitleaks_ok else '🟡 Fallback (Regex)'}",
        f"🧹 Ruff linter: {'🟢 Installed' if ruff_ok else '🟡 Not in PATH'}",
        f"🧠 LLM: <code>{html.escape(ctx.settings.gemini_model)}</code>",
        f"📦 Отслеживаемых репо: <b>{len(repos)}</b>",
        f"⏰ Дайджест чата: <b>{freq_str}</b>\n",
    ]
    if recent:
        lines.append("<b>Последние проверенные PR:</b>")
        for r in recent:
            lines.append(
                f"• <a href=\"{html.escape(r['pr_url'] or '')}\">"
                f"{html.escape(r['repo_full_name'])}#{r['pr_number']}</a> — {html.escape(r['verdict'])}"
            )
    else:
        lines.append("<i>Проверенных PR в истории пока нет.</i>")

    return "\n".join(lines)


def _clean_repo_arg(raw: str) -> str:
    val = raw.strip()
    val = val.removeprefix("https://github.com/").removeprefix("http://github.com/")
    if val.endswith(".git"):
        val = val[:-4]
    return val.strip().strip("/")


async def _send_chunked_html(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    chunk_size: int = 3800,
) -> None:
    if len(text) <= chunk_size:
        await message.answer(text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=reply_markup)
        return

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for line in text.splitlines(keepends=True):
        if current_len + len(line) > chunk_size and current:
            chunks.append("".join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += len(line)
    if current:
        chunks.append("".join(current))

    for idx, chunk in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        await message.answer(
            chunk,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=reply_markup if is_last else None,
        )
