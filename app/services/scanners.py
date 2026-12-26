import asyncio
import json
import logging
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GitHub Personal Access Token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9_]{30,255}|github_pat_[A-Za-z0-9_]{22,255})\b")),
    ("Google / Gemini API Key", re.compile(r"\b(AIza[0-9A-Za-z\-_]{35})\b")),
    ("Telegram Bot Token", re.compile(r"\b(\d{8,11}:AA[A-Za-z0-9_-]{32,36})\b")),
    ("AWS Access Key ID", re.compile(r"\b(AKIA[0-9A-Z]{16})\b")),
    ("OpenAI / Groq Secret Key", re.compile(r"\b(sk-[A-Za-z0-9_-]{24,200}|gsk_[A-Za-z0-9]{24,200})\b")),
    ("Private SSH/TLS Key", re.compile(r"(-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----)")),
    ("Database URL with Password", re.compile(r"\b(postgres(?:ql)?://[^:\s]+:[^@\s]{4,}@(?!localhost|postgres|127\.0\.0\.1)[^\s\"']+)"))
]

PLACEHOLDER_HINTS = ("your_", "example", "placeholder", "xxx", "changeme", "dummy", "<token>", "test_token")


@dataclass
class SecretFinding:
    file: str
    line: int
    rule: str
    masked_preview: str
    source: str = "regex"


@dataclass
class LintFinding:
    file: str
    line: int
    code: str
    message: str
    tool: str


@dataclass
class ScanReport:
    secrets: list[SecretFinding] = field(default_factory=list)
    lint_issues: list[LintFinding] = field(default_factory=list)
    gitleaks_used: bool = False
    ruff_used: bool = False


def mask_secret(val: str) -> str:
    val = val.strip()
    if len(val) <= 8:
        return "****"
    return f"{val[:4]}...{val[-3:]}"


def is_tool_available(binary_name: str) -> bool:
    return shutil.which(binary_name) is not None


async def run_pr_scanners(
    pr_files: list[dict[str, Any]],
    full_contents: dict[str, str],
) -> ScanReport:
    """Run Gitleaks + regex secret checks + Ruff + DevOps static checks (Dockerfile/YAML/JSON)."""
    report = ScanReport()
    seen_secrets: set[tuple[str, int, str]] = set()

    # 1. Built-in regex secret scan on added lines in unified patches
    for f in pr_files:
        filename = f.get("filename", "")
        lower_name = filename.lower()
        if lower_name.endswith(".example") or lower_name.endswith(".sample"):
            continue
        patch = f.get("patch") or ""
        added_lines = _extract_added_lines_with_numbers(patch)
        for line_no, line_text in added_lines:
            lower_line = line_text.lower()
            if any(hint in lower_line for hint in PLACEHOLDER_HINTS):
                continue
            for rule_name, pattern in SECRET_PATTERNS:
                match = pattern.search(line_text)
                if match:
                    key = (filename, line_no, rule_name)
                    if key not in seen_secrets:
                        seen_secrets.add(key)
                        report.secrets.append(
                            SecretFinding(
                                file=filename,
                                line=line_no,
                                rule=rule_name,
                                masked_preview=mask_secret(match.group(1)),
                                source="regex",
                            )
                        )

            # Check leftover conflict markers
            if line_text.startswith(("<<<<<<<", ">>>>>>>")):
                report.lint_issues.append(
                    LintFinding(
                        file=filename,
                        line=line_no,
                        code="CONFLICT",
                        message="Остались неразрешённые маркеры git merge-конфликта",
                        tool="static-check",
                    )
                )

    # 2. Write fetched changed files into an isolated temp dir to run Gitleaks & Ruff & config validators
    if full_contents:
        with tempfile.TemporaryDirectory(prefix="pr_scan_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            py_files: list[Path] = []

            for rel_path, content in full_contents.items():
                safe_rel = Path(rel_path)
                if safe_rel.is_absolute() or ".." in safe_rel.parts:
                    continue
                target = tmp_root / safe_rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

                if rel_path.endswith(".py"):
                    py_files.append(target)

                # DevOps static checks: Dockerfile, YAML, JSON
                _check_config_and_devops_files(rel_path, content, report)

            # 2a. Gitleaks binary scan (if installed in container/host)
            if is_tool_available("gitleaks"):
                report.gitleaks_used = True
                await _run_gitleaks(tmp_root, report, seen_secrets)

            # 2b. Ruff linter for Python files
            if py_files and is_tool_available("ruff"):
                report.ruff_used = True
                await _run_ruff(tmp_root, report)

    return report


async def _run_gitleaks(
    tmp_root: Path,
    report: ScanReport,
    seen_secrets: set[tuple[str, int, str]],
) -> None:
    report_file = tmp_root / "_gitleaks_report.json"
    try:
        proc = await asyncio.create_subprocess_exec(
            "gitleaks",
            "detect",
            "--no-git",
            "--source",
            str(tmp_root),
            "--report-format",
            "json",
            "--report-path",
            str(report_file),
            "--exit-code",
            "0",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=20.0)
        if report_file.exists():
            findings = json.loads(report_file.read_text(encoding="utf-8") or "[]")
            for item in findings:
                raw_file = str(item.get("File", ""))
                try:
                    rel_file = Path(raw_file).resolve().relative_to(tmp_root.resolve()).as_posix()
                except Exception:
                    rel_file = raw_file.replace(str(tmp_root), "").lstrip("/\\")
                if rel_file == "_gitleaks_report.json" or rel_file.endswith(".example"):
                    continue
                line_no = int(item.get("StartLine", 1))
                rule_id = str(item.get("Description") or item.get("RuleID") or "Secret detected")
                secret_val = str(item.get("Secret") or "")
                if any(h in secret_val.lower() for h in PLACEHOLDER_HINTS):
                    continue
                key = (rel_file, line_no, rule_id)
                if key not in seen_secrets:
                    seen_secrets.add(key)
                    report.secrets.append(
                        SecretFinding(
                            file=rel_file,
                            line=line_no,
                            rule=rule_id,
                            masked_preview=mask_secret(secret_val),
                            source="gitleaks",
                        )
                    )
    except Exception as exc:
        logger.warning("Gitleaks execution failed: %s", exc)


async def _run_ruff(tmp_root: Path, report: ScanReport) -> None:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ruff",
            "check",
            "--output-format",
            "json",
            "--select",
            "E,F,B,S,UP",
            "--ignore",
            "E501",
            str(tmp_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        if stdout:
            items = json.loads(stdout.decode("utf-8", errors="replace"))
            for item in items[:25]:
                raw_file = str(item.get("filename", ""))
                try:
                    rel_file = Path(raw_file).resolve().relative_to(tmp_root.resolve()).as_posix()
                except Exception:
                    rel_file = Path(raw_file).name
                loc = item.get("location") or {}
                report.lint_issues.append(
                    LintFinding(
                        file=rel_file,
                        line=int(loc.get("row", 1)),
                        code=str(item.get("code", "RUFF")),
                        message=str(item.get("message", "")),
                        tool="ruff",
                    )
                )
    except Exception as exc:
        logger.warning("Ruff execution failed: %s", exc)


def _check_config_and_devops_files(rel_path: str, content: str, report: ScanReport) -> None:
    lower_name = rel_path.lower().rsplit("/", 1)[-1]

    # YAML syntax validation
    if lower_name.endswith((".yml", ".yaml")):
        try:
            list(yaml.safe_load_all(content))
        except yaml.YAMLError as exc:
            line = getattr(getattr(exc, "problem_mark", None), "line", 0) + 1
            report.lint_issues.append(
                LintFinding(
                    file=rel_path,
                    line=line,
                    code="YAML-SYNTAX",
                    message=f"Ошибка синтаксиса YAML: {exc}",
                    tool="yaml-check",
                )
            )

    # JSON syntax validation
    elif lower_name.endswith(".json"):
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            report.lint_issues.append(
                LintFinding(
                    file=rel_path,
                    line=exc.lineno,
                    code="JSON-SYNTAX",
                    message=f"Ошибка синтаксиса JSON: {exc.msg}",
                    tool="json-check",
                )
            )

    # Dockerfile best-practices check
    elif lower_name == "dockerfile" or lower_name.startswith("dockerfile."):
        has_user = False
        for idx, raw_line in enumerate(content.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            upper = stripped.upper()
            if upper.startswith("USER ") and not upper.startswith("USER ROOT"):
                has_user = True
            if upper.startswith("FROM ") and ":LATEST" in upper:
                report.lint_issues.append(
                    LintFinding(
                        file=rel_path,
                        line=idx,
                        code="DOCKER-LATEST",
                        message="Использование тега `:latest` делает сборки невоспроизводимыми — зафиксируй версию образа",
                        tool="dockerfile-lint",
                    )
                )
            if upper.startswith("ADD ") and "http" not in stripped.lower() and ".tar" not in stripped.lower():
                report.lint_issues.append(
                    LintFinding(
                        file=rel_path,
                        line=idx,
                        code="DOCKER-ADD",
                        message="Предпочтительнее использовать `COPY` вместо `ADD` для обычных файлов",
                        tool="dockerfile-lint",
                    )
                )
        if not has_user:
            report.lint_issues.append(
                LintFinding(
                    file=rel_path,
                    line=1,
                    code="DOCKER-ROOT",
                    message="В Dockerfile не задан non-root пользователь (`USER`) — контейнер будет работать от `root`",
                    tool="dockerfile-lint",
                )
            )


def _extract_added_lines_with_numbers(patch: str) -> list[tuple[int, str]]:
    """Parse unified git diff patch and return (new_file_line_number, line_content) for added lines."""
    added: list[tuple[int, str]] = []
    current_new_line = 0
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

    for raw_line in patch.splitlines():
        if raw_line.startswith("@@"):
            m = hunk_re.match(raw_line)
            if m:
                current_new_line = int(m.group(1))
            continue
        if raw_line.startswith("+++") or raw_line.startswith("---"):
            continue
        if raw_line.startswith("+"):
            added.append((current_new_line, raw_line[1:]))
            current_new_line += 1
        elif raw_line.startswith("-"):
            continue
        else:
            current_new_line += 1

    return added
