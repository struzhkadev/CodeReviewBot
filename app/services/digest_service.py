import html
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.db import Database
from app.services.github_client import GitHubClient
from app.services.llm_reviewer import GeminiReviewer

logger = logging.getLogger(__name__)


class DigestService:
    def __init__(
        self,
        db: Database,
        github: GitHubClient,
        gemini: GeminiReviewer,
    ) -> None:
        self._db = db
        self._github = github
        self._gemini = gemini

    async def build_digest_html(self, frequency: str = "daily") -> str:
        repos = await self._db.list_repos()
        if not repos:
            return (
                "📭 <b>Список отслеживаемых репозиториев пуст.</b>\n"
                "Добавь репозиторий командой:\n"
                "<code>/add owner/repo</code>"
            )

        now = datetime.now(UTC)
        if frequency == "weekly":
            since = now - timedelta(days=7)
            period_label = "за последние 7 дней (еженедельный)"
        else:
            since = now - timedelta(days=1)
            period_label = "за последние 24 часа (ежедневный)"

        sections: list[str] = [
            f"📊 <b>Дайджест репозиториев {period_label}</b>",
            f"🕒 Сформирован: <code>{now.strftime('%d.%m.%Y %H:%M UTC')}</code>\n",
        ]

        plain_summary_for_llm: list[str] = []

        for repo in repos:
            try:
                stats = await self._github.collect_repo_digest_data(repo, since=since)
                sections.append(_format_single_repo_digest(stats))
                plain_summary_for_llm.append(_format_plain_stats_for_llm(stats))
            except Exception as exc:
                logger.warning("Failed to collect digest for %s: %s", repo, exc)
                sections.append(
                    f"📦 <b>{html.escape(repo)}</b>\n"
                    f"   ⚠️ Ошибка получения данных из GitHub API (проверь название репо и права токена).\n"
                )

        if plain_summary_for_llm:
            ai_note = await self._gemini.summarize_digest(
                period_label=period_label,
                raw_digest_text="\n".join(plain_summary_for_llm),
            )
            sections.append(f"💡 <b>Комментарий ИИ:</b>\n{html.escape(ai_note)}")

        return "\n".join(sections)


def _format_single_repo_digest(stats: dict[str, Any]) -> str:
    repo = html.escape(stats["repo"])
    url = html.escape(stats["html_url"])
    opened_prs = stats["opened_prs"]
    merged_prs = stats["merged_prs"]
    closed_prs = stats["closed_unmerged_prs"]
    stale_prs = stats["stale_open_prs"]

    has_any_pr_activity = bool(opened_prs or merged_prs or closed_prs or stale_prs)

    lines: list[str] = [
        f"📦 <a href=\"{url}\"><b>{repo}</b></a> (<code>{html.escape(stats['language'])}</code>)"
    ]

    if has_any_pr_activity:
        lines.append(
            f"   🔀 <b>Pull Requests:</b> открыто/обновлено: <b>{len(opened_prs)}</b> | "
            f"влито (merged): <b>{len(merged_prs)}</b> | закрыто: <b>{len(closed_prs)}</b>"
        )
        for pr in merged_prs[:4]:
            title = html.escape(pr.get("title", ""))
            user = html.escape((pr.get("user") or {}).get("login", "dev"))
            lines.append(f"      ✅ <a href=\"{pr['html_url']}\">#{pr['number']}</a> {title} (<i>{user}</i>)")
        for pr in opened_prs[:4]:
            title = html.escape(pr.get("title", ""))
            user = html.escape((pr.get("user") or {}).get("login", "dev"))
            lines.append(f"      🟢 <a href=\"{pr['html_url']}\">#{pr['number']}</a> {title} (<i>{user}</i>)")
        if stale_prs:
            lines.append(f"   ⏳ <b>Зависшие PR (&gt;3 дней без мержа): {len(stale_prs)}</b>")
            for pr in stale_prs[:3]:
                title = html.escape(pr.get("title", ""))
                lines.append(f"      ⚠️ <a href=\"{pr['html_url']}\">#{pr['number']}</a> {title}")

        # Brief commit counter alongside PRs
        lines.append(f"   📝 Новых коммитов за период: <b>{stats['commits_count']}</b>")
    else:
        # Clean PR board -> fallback to rich commit/branch/issue repository statistics!
        lines.append("   ✨ <b>По PR всё чисто</b> (новых и зависших Pull Request'ов нет)")
        commits_count = stats["commits_count"]
        lines.append(
            f"   📈 <b>Активность репо:</b> новых коммитов: <b>{commits_count}</b> | "
            f"веток: <b>{stats['branches_count']}</b> | открытых Issues: <b>{stats['open_issues_count']}</b>"
        )
        if commits_count > 0:
            authors_str = ", ".join(
                f"{html.escape(name)} ({cnt})" for name, cnt in stats["top_authors"]
            )
            lines.append(f"   👩‍💻 Авторы коммитов: {authors_str}")
            lines.append("   🧾 Последние коммиты:")
            for c_msg in stats["recent_commits"][:4]:
                lines.append(f"      • {html.escape(c_msg)}")
        elif stats.get("last_repo_commit"):
            lines.append(f"   💤 Новых коммитов не было. Последний в <code>{html.escape(stats['default_branch'])}</code>:")
            lines.append(f"      • {html.escape(stats['last_repo_commit'])}")

    lines.append("")
    return "\n".join(lines)


def _format_plain_stats_for_llm(stats: dict[str, Any]) -> str:
    return (
        f"Repo {stats['repo']}: opened_prs={len(stats['opened_prs'])}, "
        f"merged_prs={len(stats['merged_prs'])}, stale_prs={len(stats['stale_open_prs'])}, "
        f"new_commits={stats['commits_count']}, branches={stats['branches_count']}, "
        f"open_issues={stats['open_issues_count']}"
    )
