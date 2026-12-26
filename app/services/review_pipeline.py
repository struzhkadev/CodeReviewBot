import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.db import Database
from app.services.github_client import GitHubClient
from app.services.llm_reviewer import GeminiReviewer
from app.services.scanners import ScanReport, run_pr_scanners

logger = logging.getLogger(__name__)

TEXT_SCAN_EXTENSIONS = (
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt",
    ".yml", ".yaml", ".json", ".toml", ".env", ".sh", ".sql", ".tf",
)


class PRReviewPipeline:
    def __init__(
        self,
        db: Database,
        github: GitHubClient,
        gemini: GeminiReviewer,
        notify_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._db = db
        self._github = github
        self._gemini = gemini
        self._notify = notify_callback

    async def process_pull_request(
        self,
        repo_full_name: str,
        pr_number: int,
        force: bool = False,
    ) -> dict[str, Any]:
        pr = await self._github.get_pr(repo_full_name, pr_number)
        head_sha = ((pr.get("head") or {}).get("sha")) or ""
        pr_title = pr.get("title") or f"PR #{pr_number}"
        pr_body = pr.get("body") or ""
        pr_url = pr.get("html_url") or f"https://github.com/{repo_full_name}/pull/{pr_number}"

        if not force and head_sha:
            already_done = await self._db.was_pr_sha_reviewed(repo_full_name, pr_number, head_sha)
            if already_done:
                logger.info("PR %s#%d @ %s already reviewed; skipping.", repo_full_name, pr_number, head_sha[:7])
                return {"status": "skipped_duplicate", "pr_url": pr_url}

        # Auto-track repository so team digests pick it up automatically
        await self._db.add_repo(repo_full_name)

        pr_files = await self._github.get_pr_files(repo_full_name, pr_number)

        # Download full contents of modified/added files for Gitleaks, Ruff, and Dockerfile/YAML checks
        full_contents: dict[str, str] = {}
        for f in pr_files:
            if len(full_contents) >= 15:
                break
            if f.get("status") == "removed":
                continue
            filename = f.get("filename", "")
            lower_name = filename.lower().rsplit("/", 1)[-1]
            is_interesting = (
                lower_name.endswith(TEXT_SCAN_EXTENSIONS)
                or lower_name == "dockerfile"
                or lower_name.startswith("dockerfile.")
            )
            if is_interesting:
                content = await self._github.get_file_content(repo_full_name, filename, ref=head_sha or None)
                if content:
                    full_contents[filename] = content

        scan_report = await run_pr_scanners(pr_files, full_contents)
        ai_review_md = await self._gemini.review_pull_request(
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            pr_title=pr_title,
            pr_body=pr_body,
            pr_files=pr_files,
            scan_report=scan_report,
        )

        verdict = _determine_verdict(scan_report)
        comment_body = _format_github_pr_comment(
            pr_number=pr_number,
            head_sha=head_sha,
            scan_report=scan_report,
            ai_review_md=ai_review_md,
            verdict=verdict,
        )

        await self._github.post_pr_comment(repo_full_name, pr_number, comment_body)

        await self._db.record_pr_review(
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            head_sha=head_sha or "manual",
            pr_title=pr_title,
            pr_url=pr_url,
            secrets_found=len(scan_report.secrets),
            lint_issues=len(scan_report.lint_issues),
            verdict=verdict,
        )

        if self._notify is not None:
            tg_msg = (
                f"🔔 <b>Новое авто-ревью PR!</b>\n"
                f"📦 Репо: <code>{repo_full_name}</code>\n"
                f"🔀 PR #{pr_number}: <b>{_escape_html(pr_title)}</b>\n"
                f"🛡 Секреты: <b>{len(scan_report.secrets)}</b> | "
                f"🧹 Линтер: <b>{len(scan_report.lint_issues)}</b>\n"
                f"📌 Статус: <b>{verdict}</b>\n"
                f"🔗 <a href=\"{pr_url}\">Открыть PR и комментарий на GitHub</a>"
            )
            try:
                await self._notify(tg_msg)
            except Exception as exc:
                logger.warning("Failed to send Telegram PR notification: %s", exc)

        return {
            "status": "reviewed",
            "pr_url": pr_url,
            "secrets_found": len(scan_report.secrets),
            "lint_issues": len(scan_report.lint_issues),
            "verdict": verdict,
        }


def _determine_verdict(scan_report: ScanReport) -> str:
    if scan_report.secrets:
        return "🚨 БЛОКЕР: Найдены секреты"
    if len(scan_report.lint_issues) > 0:
        return "⚠️ Есть замечания линтера / ИИ"
    return "✅ Автопроверки пройдены"


def _format_github_pr_comment(
    pr_number: int,
    head_sha: str,
    scan_report: ScanReport,
    ai_review_md: str,
    verdict: str,
) -> str:
    sha_badge = f"`{head_sha[:7]}`" if head_sha else "`latest`"
    tools_used = ["Gemini AI"]
    tools_used.append("Gitleaks + Regex" if scan_report.gitleaks_used else "Regex Secret Scanner")
    if scan_report.ruff_used:
        tools_used.append("Ruff")
    tools_used.append("DevOps Config Lint")

    lines: list[str] = [
        f"## 🤖 AI Code Review Bot — PR #{pr_number} ({sha_badge})",
        f"**Статус автопроверки:** {verdict}  ",
        f"**Инструменты:** {', '.join(f'`{t}`' for t in tools_used)}\n",
        "---",
    ]

    # 1. Secrets block
    if scan_report.secrets:
        lines.append(f"### 🚨 Обнаружены потенциальные секреты ({len(scan_report.secrets)})")
        lines.append("> **Внимание:** немедленно отзови (revoke) скомпрометированные ключи и вынеси их в переменные окружения!\n")
        lines.append("| Файл | Строка | Тип секрета | Превью | Сканер |")
        lines.append("|---|---:|---|---|---|")
        for s in scan_report.secrets:
            lines.append(f"| `{s.file}` | {s.line} | {s.rule} | `{s.masked_preview}` | `{s.source}` |")
        lines.append("")
    else:
        lines.append("### 🛡️ Проверка на секреты\n✅ Утечек токенов, паролей и приватных ключей не обнаружено.\n")

    # 2. Linter & DevOps static checks block
    if scan_report.lint_issues:
        lines.append(f"### 🧹 Линтер и проверка конфигов ({len(scan_report.lint_issues)})")
        for issue in scan_report.lint_issues[:20]:
            lines.append(f"- `{issue.file}:{issue.line}` **[{issue.code}]** ({issue.tool}): {issue.message}")
        if len(scan_report.lint_issues) > 20:
            lines.append(f"- *...и ещё {len(scan_report.lint_issues) - 20} замечаний.*")
        lines.append("")
    else:
        lines.append("### 🧹 Линтеры и статика\n✅ Замечаний от линтеров и валидаторов конфигов нет.\n")

    # 3. LLM review block
    lines.append("---\n### 🧠 Ревью от Gemini AI\n")
    lines.append(ai_review_md)
    lines.append("\n---\n*Сгенерировано автоматически ботом `ai-code-review-bot`*")
    return "\n".join(lines)


def _escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
