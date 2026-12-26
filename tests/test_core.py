import hashlib
import hmac
from datetime import UTC, datetime, timedelta

import pytest

from app.config import Settings
from app.services.github_client import verify_github_signature
from app.services.scanners import mask_secret, run_pr_scanners
from app.services.scheduler import _is_due


def test_database_url_normalization() -> None:
    s = Settings(
        TELEGRAM_BOT_TOKEN="123:ABC",
        GITHUB_TOKEN="ghp_test",
        GEMINI_API_KEY="AIza_test",
        DATABASE_URL="postgres://user:pass@dpg-host.render.com/mydb",
    )
    assert s.normalized_database_url == "postgresql://user:pass@dpg-host.render.com/mydb"

    s2 = Settings(
        TELEGRAM_BOT_TOKEN="123:ABC",
        GITHUB_TOKEN="ghp_test",
        GEMINI_API_KEY="AIza_test",
        DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/mydb",
    )
    assert s2.normalized_database_url == "postgresql://user:pass@localhost:5432/mydb"


def test_github_hmac_signature_verification() -> None:
    secret = "super_secret_webhook_key"
    payload = b'{"action": "opened", "number": 1}'
    valid_sig = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

    assert verify_github_signature(payload, valid_sig, secret) is True
    assert verify_github_signature(payload, "sha256=deadbeef", secret) is False
    assert verify_github_signature(b"tampered", valid_sig, secret) is False
    assert verify_github_signature(payload, None, secret) is False


@pytest.mark.asyncio
async def test_secret_and_dockerfile_scanners() -> None:
    fake_gh_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    pr_files = [
        {
            "filename": "app/settings.py",
            "status": "modified",
            "patch": f"@@ -1,2 +1,3 @@\n DEBUG = False\n+TOKEN = '{fake_gh_token}'\n",
        },
        {
            "filename": ".env.example",
            "status": "added",
            "patch": f"@@ -0,0 +1,1 @@\n+TOKEN={fake_gh_token}\n",
        },
    ]
    full_contents = {
        "Dockerfile": "FROM python:latest\nADD . /app\nCMD [\"python\", \"main.py\"]\n",
        "broken.yaml": "key: [unclosed_list\n",
    }

    report = await run_pr_scanners(pr_files, full_contents)

    # Leaked token in app/settings.py must be caught, while .env.example must be ignored
    assert len(report.secrets) >= 1
    assert any(s.file == "app/settings.py" for s in report.secrets)
    assert not any(s.file == ".env.example" for s in report.secrets)

    # Masked preview should never expose full token
    masked = mask_secret(fake_gh_token)
    assert fake_gh_token not in masked
    assert masked.startswith("ghp_")

    # Dockerfile & YAML issues must be detected
    codes = {issue.code for issue in report.lint_issues}
    assert "DOCKER-LATEST" in codes
    assert "DOCKER-ROOT" in codes
    assert "DOCKER-ADD" in codes
    assert "YAML-SYNTAX" in codes


def test_digest_schedule_due_logic() -> None:
    monday = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)  # Monday
    tuesday = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)  # Tuesday

    # Never sent before: daily runs any day, weekly runs on Monday
    assert _is_due(tuesday, None, "daily") is True
    assert _is_due(tuesday, None, "weekly") is False
    assert _is_due(monday, None, "weekly") is True

    # Sent 2 hours ago today -> not due
    assert _is_due(tuesday, tuesday - timedelta(hours=2), "daily") is False

    # Sent 24 hours ago -> due for daily, not due for weekly
    assert _is_due(tuesday, tuesday - timedelta(days=1), "daily") is True
    assert _is_due(tuesday, tuesday - timedelta(days=1), "weekly") is False

    # Sent 7 days ago -> due for weekly
    assert _is_due(tuesday, tuesday - timedelta(days=7), "weekly") is True
