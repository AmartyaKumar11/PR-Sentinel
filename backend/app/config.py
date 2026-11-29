from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    GITHUB_WEBHOOK_SECRET: str = "dev_secret_change_in_prod"
    GITHUB_TOKEN: str = ""

    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"
    LLM_MODEL: str = "deepseek-v4-flash"
    LLM_MAX_TOKENS: int = 4096
    LLM_TEMPERATURE: float = 0.1

    # Jev (TypeSafe AI) — TYPESAFE_API_KEY preferred; JEV_API_KEY accepted as alias
    TYPESAFE_API_KEY: str = ""
    JEV_API_KEY: str = ""
    JEV_MODEL: str = "jev-1.13.0"

    APP_PORT: int = 8000
    FRONTEND_URL: str = "http://localhost:5173"
    ALLOWED_ORIGINS: str = "http://localhost:5173,http://localhost:3000"
    DATABASE_PATH: str = "./sentinel.db"
    LOG_LEVEL: str = "debug"

    DISCORD_BOT_TOKEN: str = ""
    DISCORD_CHANNEL_ID: str = ""
    DISCORD_GUILD_ID: str = ""
    DISCORD_OWNER_ID: str = ""

    CURSOR_API_KEY: str = ""
    CURSOR_DEFAULT_MODEL: str = "auto"

    # cursor (default) keeps today's Cloud Agent path. treefleet posts to a local board.
    PR_SENTINEL_BACKEND: str = "cursor"
    TREEFLEET_BASE_URL: str = "http://127.0.0.1:8765"
    TREEFLEET_TOKEN_FILE: str = "/var/lib/treefleet/ui.token"
    TREEFLEET_UI_TOKEN: str = ""

    # Autopilot for TreeFleet-origin PRs only. Both default OFF.
    AUTOPILOT_ANALYZE: bool = False
    AUTOPILOT_APPROVE_FIX: bool = False
    # Global cap on concurrent full analyses. Assumes ONE uvicorn worker: the
    # semaphore and the merge locks are in-process.
    MAX_CONCURRENT_REVIEWS: int = 2
    GRAPH_MAX_FILE_BYTES: int = 200_000
    GRAPH_FETCH_CONCURRENCY: int = 5
    # Local runs only: skip the startup checks on the webhook secret and token.
    ALLOW_INSECURE_DEV: bool = False

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.ALLOWED_ORIGINS.split(",") if o.strip()]

    @property
    def typesafe_api_key(self) -> str:
        return self.TYPESAFE_API_KEY or self.JEV_API_KEY


DEFAULT_WEBHOOK_SECRET = "dev_secret_change_in_prod"
_TOKEN_PREFIXES = ("ghp_", "github_pat_", "gho_")


def validate_startup(cfg: "Settings | None" = None) -> None:
    """Refuse to start with a forgeable webhook or an unusable GitHub token."""
    cfg = cfg or settings
    if cfg.ALLOW_INSECURE_DEV:
        return
    problems = []
    secret = (cfg.GITHUB_WEBHOOK_SECRET or "").strip()
    if not secret or secret == DEFAULT_WEBHOOK_SECRET:
        problems.append("GITHUB_WEBHOOK_SECRET is empty or the default dev value")
    if not (cfg.GITHUB_TOKEN or "").startswith(_TOKEN_PREFIXES):
        problems.append("GITHUB_TOKEN must start with ghp_, github_pat_ or gho_")
    if problems:
        raise RuntimeError(
            "Refusing to start: " + "; ".join(problems) + ". Set ALLOW_INSECURE_DEV=true for local runs only."
        )


settings = Settings()
