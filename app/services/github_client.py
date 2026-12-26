import base64
import hashlib
import hmac
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"

PRIORITY_FILENAMES = {
    "readme.md",
    "dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "pyproject.toml",
    "requirements.txt",
    "package.json",
    "go.mod",
    "cargo.toml",
    "makefile",
    ".gitignore",
    "render.yaml",
}

SKIP_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp",
    ".pdf", ".zip", ".tar", ".gz", ".exe", ".dll", ".so", ".bin",
    ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".mp3", ".lock",
    ".pyc", ".min.js", ".min.css", ".map",
}

SKIP_DIRS = {
    "node_modules/", ".git/", "vendor/", "dist/", "build/",
    ".venv/", "venv/", "__pycache__/", ".next/", "coverage/",
}


def verify_github_signature(payload: bytes, signature_header: str | None, secret: str) -> bool:
    """Verify GitHub X-Hub-Signature-256 HMAC signature."""
    if not secret:
        logger.warning("GITHUB_WEBHOOK_SECRET is empty; skipping signature check.")
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        payload,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)


class GitHubClient:
    def __init__(self, token: str) -> None:
        self._headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-code-review-bot/1.0",
        }
        self._client = httpx.AsyncClient(
            base_url=GITHUB_API_BASE,
            headers=self._headers,
            timeout=30.0,
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def get_repo_info(self, repo_full_name: str) -> dict[str, Any]:
        resp = await self._client.get(f"/repos/{repo_full_name}")
        resp.raise_for_status()
        return resp.json()

    async def get_pr(self, repo_full_name: str, pr_number: int) -> dict[str, Any]:
        resp = await self._client.get(f"/repos/{repo_full_name}/pulls/{pr_number}")
        resp.raise_for_status()
        return resp.json()

    async def get_pr_files(self, repo_full_name: str, pr_number: int) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        page = 1
        while page <= 3:
            resp = await self._client.get(
                f"/repos/{repo_full_name}/pulls/{pr_number}/files",
                params={"per_page": 100, "page": page},
            )
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            files.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return files

    async def get_file_content(
        self,
        repo_full_name: str,
        path: str,
        ref: str | None = None,
    ) -> str | None:
        params = {"ref": ref} if ref else None
        resp = await self._client.get(f"/repos/{repo_full_name}/contents/{path}", params=params)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        if data.get("size", 0) > 120_000:
            return None
        encoded = data.get("content", "")
        if data.get("encoding") == "base64" and encoded:
            try:
                return base64.b64decode(encoded).decode("utf-8", errors="replace")
            except Exception:
                return None
        return None

    async def post_pr_comment(self, repo_full_name: str, pr_number: int, body: str) -> dict[str, Any]:
        resp = await self._client.post(
            f"/repos/{repo_full_name}/issues/{pr_number}/comments",
            json={"body": body},
        )
        resp.raise_for_status()
        return resp.json()

    async def collect_repo_digest_data(self, repo_full_name: str, since: datetime) -> dict[str, Any]:
        """Collect PR metrics AND fallback commit/branch/issue metrics when there are no PRs."""
        repo_info = await self.get_repo_info(repo_full_name)
        default_branch = repo_info.get("default_branch", "main")

        # 1. Fetch recent PRs (all states, sorted by updated desc)
        prs_resp = await self._client.get(
            f"/repos/{repo_full_name}/pulls",
            params={"state": "all", "sort": "updated", "direction": "desc", "per_page": 40},
        )
        prs_resp.raise_for_status()
        all_prs = prs_resp.json()

        opened_prs: list[dict[str, Any]] = []
        merged_prs: list[dict[str, Any]] = []
        closed_unmerged_prs: list[dict[str, Any]] = []
        stale_open_prs: list[dict[str, Any]] = []

        now = datetime.now(UTC)
        stale_threshold = now - timedelta(days=3)

        for pr in all_prs:
            created_at = _parse_gh_dt(pr.get("created_at"))
            updated_at = _parse_gh_dt(pr.get("updated_at"))
            merged_at = _parse_gh_dt(pr.get("merged_at"))
            closed_at = _parse_gh_dt(pr.get("closed_at"))
            state = pr.get("state")

            if state == "open" and created_at and created_at < stale_threshold:
                stale_open_prs.append(pr)

            if merged_at and merged_at >= since:
                merged_prs.append(pr)
            elif state == "open" and ((created_at and created_at >= since) or (updated_at and updated_at >= since)):
                opened_prs.append(pr)
            elif state == "closed" and not merged_at and closed_at and closed_at >= since:
                closed_unmerged_prs.append(pr)

        # 2. Fetch commits since `since` (essential when team works without PRs or PRs = 0)
        commits_resp = await self._client.get(
            f"/repos/{repo_full_name}/commits",
            params={"since": since.isoformat(), "per_page": 50},
        )
        commits: list[dict[str, Any]] = []
        if commits_resp.status_code == 200:
            commits = commits_resp.json()

        author_counts: Counter[str] = Counter()
        recent_commit_messages: list[str] = []
        for c in commits:
            author = (
                (c.get("author") or {}).get("login")
                or ((c.get("commit") or {}).get("author") or {}).get("name")
                or "unknown"
            )
            author_counts[author] += 1
            if len(recent_commit_messages) < 5:
                raw_msg = ((c.get("commit") or {}).get("message") or "").splitlines()[0]
                sha_short = (c.get("sha") or "")[:7]
                recent_commit_messages.append(f"`{sha_short}` {raw_msg[:80]} ({author})")

        # If 0 new commits in period, grab latest commit on default branch so digest isn't blank
        last_repo_commit: str | None = None
        if not commits:
            latest_resp = await self._client.get(
                f"/repos/{repo_full_name}/commits",
                params={"sha": default_branch, "per_page": 1},
            )
            if latest_resp.status_code == 200 and latest_resp.json():
                lc = latest_resp.json()[0]
                lc_msg = ((lc.get("commit") or {}).get("message") or "").splitlines()[0][:70]
                lc_date = (((lc.get("commit") or {}).get("author") or {}).get("date") or "")[:10]
                lc_sha = (lc.get("sha") or "")[:7]
                last_repo_commit = f"`{lc_sha}` {lc_msg} ({lc_date})"

        # 3. Branches count
        branches_resp = await self._client.get(
            f"/repos/{repo_full_name}/branches",
            params={"per_page": 50},
        )
        branches_count = len(branches_resp.json()) if branches_resp.status_code == 200 else 1

        return {
            "repo": repo_full_name,
            "html_url": repo_info.get("html_url", f"https://github.com/{repo_full_name}"),
            "default_branch": default_branch,
            "language": repo_info.get("language") or "N/A",
            "open_issues_count": max(
                0,
                int(repo_info.get("open_issues_count", 0)) - len([p for p in all_prs if p.get("state") == "open"]),
            ),
            "stars": repo_info.get("stargazers_count", 0),
            "branches_count": branches_count,
            "opened_prs": opened_prs,
            "merged_prs": merged_prs,
            "closed_unmerged_prs": closed_unmerged_prs,
            "stale_open_prs": stale_open_prs,
            "commits_count": len(commits),
            "top_authors": author_counts.most_common(5),
            "recent_commits": recent_commit_messages,
            "last_repo_commit": last_repo_commit,
        }

    async def fetch_repo_snapshot_for_audit(self, repo_full_name: str) -> dict[str, Any]:
        """Download repository metadata, directory tree, and key source/config files for full LLM audit."""
        repo_info = await self.get_repo_info(repo_full_name)
        default_branch = repo_info.get("default_branch", "main")

        langs_resp = await self._client.get(f"/repos/{repo_full_name}/languages")
        languages = langs_resp.json() if langs_resp.status_code == 200 else {}

        tree_resp = await self._client.get(
            f"/repos/{repo_full_name}/git/trees/{default_branch}",
            params={"recursive": "1"},
        )
        if tree_resp.status_code in (404, 409):
            return {
                "full_name": repo_full_name,
                "description": repo_info.get("description") or "Пустой репозиторий (нет коммитов)",
                "default_branch": default_branch,
                "languages": languages,
                "stars": repo_info.get("stargazers_count", 0),
                "open_issues": repo_info.get("open_issues_count", 0),
                "total_files_count": 0,
                "file_tree": [],
                "sampled_files": [],
            }
        tree_resp.raise_for_status()
        tree_items = tree_resp.json().get("tree", [])

        all_files = [
            item["path"]
            for item in tree_items
            if item.get("type") == "blob"
        ]

        selected_paths = _select_files_for_audit(tree_items, max_files=18)
        fetched_files: list[dict[str, str]] = []
        total_chars = 0
        max_total_chars = 65_000

        for path in selected_paths:
            if total_chars >= max_total_chars:
                break
            content = await self.get_file_content(repo_full_name, path, ref=default_branch)
            if not content:
                continue
            snippet = content[:8_000]
            fetched_files.append({"path": path, "content": snippet})
            total_chars += len(snippet)

        return {
            "full_name": repo_full_name,
            "description": repo_info.get("description") or "Нет описания",
            "default_branch": default_branch,
            "languages": languages,
            "stars": repo_info.get("stargazers_count", 0),
            "open_issues": repo_info.get("open_issues_count", 0),
            "total_files_count": len(all_files),
            "file_tree": all_files[:200],
            "sampled_files": fetched_files,
        }


def _parse_gh_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _select_files_for_audit(tree_items: list[dict[str, Any]], max_files: int = 18) -> list[str]:
    priority: list[str] = []
    workflows: list[str] = []
    source_files: list[str] = []

    for item in tree_items:
        if item.get("type") != "blob":
            continue
        path: str = item.get("path", "")
        size: int = item.get("size", 0)
        lower_path = path.lower()
        filename = lower_path.rsplit("/", 1)[-1]

        if size > 90_000 or size == 0:
            continue
        if any(lower_path.startswith(d) or f"/{d}" in lower_path for d in SKIP_DIRS):
            continue
        if any(lower_path.endswith(ext) for ext in SKIP_EXTENSIONS):
            continue

        if filename in PRIORITY_FILENAMES or filename.startswith("dockerfile"):
            priority.append(path)
        elif lower_path.startswith(".github/workflows/"):
            workflows.append(path)
        else:
            source_files.append(path)

    # Sort source files so shallower/core entrypoints come first
    source_files.sort(key=lambda p: (p.count("/"), len(p)))
    combined = priority + workflows[:3] + source_files
    return combined[:max_files]
