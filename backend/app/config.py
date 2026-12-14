"""Настройки приложения. Все секреты приходят из окружения (.env), не из кода (SEC-02)."""
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # test — синтетические данные, вход выбором пользователя, имитаторы интеграций.
    # production — только OIDC/пароли родителей, реальные адаптеры.
    app_mode: str = "test"
    base_url: str = "http://localhost:8000"
    secret_key: str = "change-me-dev-only"
    timezone: str = "Asia/Almaty"

    database_url: str = "postgresql+psycopg://postgres@localhost:5432/sham"
    # Медицинские данные — отдельная БД с отдельной технической ролью и ключом (ARCH-01, CARE-01).
    care_database_url: str = "postgresql+psycopg://postgres@localhost:5432/sham_care"
    care_encryption_key: str = ""  # Fernet key; пусто в test → генерируется детерминированно из secret_key
    file_storage_dir: str = "./storage/files"
    care_storage_dir: str = "./storage/care"

    # IAM-01: школьный провайдер идентификации (OpenID Connect)
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_require_mfa: bool = True  # IAM-03: требовать amr=mfa для сотрудников
    session_hours: int = 12
    reauth_minutes: int = 5

    # GATE/HR: проектные цели в секундах (PASS-03, HR-02)
    incident_notify_seconds: int = 60
    incident_escalate_seconds: int = 300
    revocation_escalate_seconds: int = 300
    gate_offline_seconds: int = 120

    # Google Calendar (CAL-03). Пусто → тестовый адаптер.
    google_calendar_mode: str = "fake"  # fake | google
    google_service_account_json: str = ""
    google_events_calendar_id: str = ""
    google_pavilion_calendar_id: str = ""

    # Telegram (TG-04). Пусто → тестовый адаптер.
    telegram_mode: str = "fake"  # fake | telegram
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = "dev-webhook-secret"
    telegram_bot_username: str = "sham_admin_bot"

    # EVT-02: порог анонимности для отчётов по обратной связи
    feedback_min_group: int = 3

    worker_interval_seconds: int = 10

    @field_validator("database_url", "care_database_url")
    @classmethod
    def _psycopg_driver(cls, v: str) -> str:
        """Адрес можно вставить как его выдаёт хостинг БД (postgres:// или postgresql://)."""
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+psycopg://" + v[len(prefix):]
        return v

    @property
    def is_test_mode(self) -> bool:
        return self.app_mode in ("test", "dev")


@lru_cache
def get_settings() -> Settings:
    return Settings()
