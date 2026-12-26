from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: str = Field(..., alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: int | None = Field(default=None, alias="TELEGRAM_CHAT_ID")

    github_token: str = Field(..., alias="GITHUB_TOKEN")
    github_webhook_secret: str = Field(default="", alias="GITHUB_WEBHOOK_SECRET")

    gemini_api_key: str = Field(
        ...,
        validation_alias=AliasChoices("GEMINI_API_KEY", "LLM_API_KEY"),
    )
    gemini_model: str = Field(default="gemini-flash-latest", alias="GEMINI_MODEL")

    database_url: str = Field(
        default="postgresql://postgres:postgres@localhost:5432/codereview",
        alias="DATABASE_URL",
    )

    default_repos: str = Field(default="", alias="DEFAULT_REPOS")
    digest_hour_utc: int = Field(default=9, ge=0, le=23, alias="DIGEST_HOUR_UTC")
    port: int = Field(default=8000, alias="PORT")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @property
    def normalized_database_url(self) -> str:
        """Normalize Postgres URL from Render/Neon/SQLAlchemy formats for asyncpg."""
        url = self.database_url.strip()
        if url.startswith("postgresql+asyncpg://"):
            return "postgresql://" + url.removeprefix("postgresql+asyncpg://")
        if url.startswith("postgres://"):
            return "postgresql://" + url.removeprefix("postgres://")
        return url

    @property
    def parsed_default_repos(self) -> list[str]:
        if not self.default_repos.strip():
            return []
        repos = []
        for item in self.default_repos.split(","):
            cleaned = item.strip().strip("/")
            if "/" in cleaned and len(cleaned.split("/")) == 2:
                repos.append(cleaned)
        return repos


def get_settings() -> Settings:
    return Settings()
