from pathlib import Path
from pydantic_settings import BaseSettings
from pydantic import Field

BASE_DIR = Path(__file__).parent.parent
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"
USERS_DIR = DATA_DIR / "users"

# Новые папки для стройки
DOWNLOADS_DIR = DATA_DIR / "downloads"
CACHE_DIR = DATA_DIR / "cache"

for directory in [DATA_DIR, LOGS_DIR, USERS_DIR, DOWNLOADS_DIR, CACHE_DIR]:
    directory.mkdir(parents=True, exist_ok=True)


class Settings(BaseSettings):
    # === Основные настройки ===
    telegram_bot_token: str = Field(alias="TELEGRAM_BOT_TOKEN")
    admin_chat_id: str = Field(alias="ADMIN_CHAT_ID")
    yandex_disk_token: str = Field(alias="YANDEX_DISK_TOKEN")

    # === Прокси ===
    proxy_url: str = Field(default="", alias="PROXY_URL")
    telegram_proxy_url: str = Field(default="", alias="TELEGRAM_PROXY_URL")

    # === Общие настройки ===
    timezone: str = Field(default="Europe/Moscow", alias="TIMEZONE")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # === Парсер СТРОЙКА (было СОУТ) ===
    # ОКПД2 для строительных работ: F, 42, 81, 41, 43
    okpd2_codes: str = Field(default="F,42,81,41,43", alias="OKPD2_CODES")
    update_period_days: int = Field(default=14, alias="UPDATE_PERIOD_DAYS")
    max_parse_pages_stroi: int = Field(default=50, alias="MAX_PARSE_PAGES_STROI")
    max_workers_stroi: int = Field(default=5, alias="MAX_WORKERS_STROI")

    # === SMTP для рассылки КП победителям тендеров ===
    # Для стройки: stroi@acesafety.ru (было info@acesafety.ru)
    smtp_host: str = Field(default="smtp.beget.com", alias="SMTP_HOST")
    smtp_port: int = Field(default=2525, alias="SMTP_PORT")
    smtp_login: str = Field(default="stroi@acesafety.ru", alias="SMTP_LOGIN")
    smtp_password: str = Field(default="", alias="SMTP_PASSWORD")
    email_send_enabled: bool = Field(default=False, alias="EMAIL_SEND_ENABLED")
    email_send_delay: int = Field(default=5, alias="EMAIL_SEND_DELAY")
    email_resend_days: int = Field(default=7, alias="EMAIL_RESEND_DAYS")

    # === Яндекс.Диск ===
    yandex_disk_folder: str = Field(default="/stroi/", alias="YANDEX_DISK_FOLDER")

    class Config:
        env_file = BASE_DIR / ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


settings = Settings()
