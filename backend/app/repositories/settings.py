from typing import List

from pydantic import computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Publicly known values: the old code default and the SETUP.md / flake.nix template.
_PLACEHOLDER_SECRET_KEYS = frozenset(
    {"xxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "replace-with-a-long-random-string"}
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    DOMAIN: str = "localhost"

    # database
    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_DB: str
    POSTGRES_HOST: str
    POSTGRES_PORT: int
    DB_LOCK_TIMEOUT_MS: int = 5000  # a write waiting longer for a row gets 503
    BACKUP_DIR: str = "./backups"
    MAX_BACKUPS: int = 50
    BACKUP_RETENTION_DAYS: int = 0  # 0 = disabled

    # scheduler
    SCHEDULER_ENABLED: bool = True
    NAV_UPDATE_SCHEDULE_TIME: str = "05:00"
    NAV_UPDATE_SCHEDULE_TIMEZONE: str = "Europe/London"

    @computed_field
    @property
    def SQLALCHEMY_DATABASE_URL(self) -> str:
        # SQLAlchemy 2.1 defaults "postgresql://" to psycopg (v3); we ship psycopg2.
        return f"postgresql+psycopg2://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"

    ALLOWED_ORIGINS: List[str] = ["http://localhost:5173"]

    # logging
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "console"  # "console" or "json"

    # for jwt
    SECRET_KEY: str  # required: no default, placeholders rejected below
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # users: POST /user/create is refused unless this is true or no user exists yet
    REGISTRATION_ENABLED: bool = False

    @field_validator("SECRET_KEY")
    @classmethod
    def _reject_placeholder_secret_key(cls, value: str) -> str:
        if not value.strip() or value.strip() in _PLACEHOLDER_SECRET_KEYS:
            raise ValueError(
                "SECRET_KEY is empty or a known placeholder. "
                "Generate one with `openssl rand -hex 32` and set it in .env."
            )
        return value


settings = Settings()  # type: ignore
