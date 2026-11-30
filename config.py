import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    bot_token: str
    schedule_url: str
    check_interval_minutes: int
    weekly_day: str
    weekly_hour: int
    weekly_minute: int
    timezone: str
    db_path: str
    admin_chat_id: int | None = None


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token or token == "your_telegram_bot_token_here":
        raise RuntimeError(
            "BOT_TOKEN не задан. Скопируйте .env.example в .env и укажите токен бота."
        )

    schedule_url = os.getenv(
        "SCHEDULE_URL",
        "https://site.mstimetables.ru/01a00f53d32773b5b396bf3eb6f57ce2",
    ).rstrip("/")

    admin_chat_id_raw = os.getenv("ADMIN_CHAT_ID", "").strip()
    admin_chat_id = int(admin_chat_id_raw) if admin_chat_id_raw else None

    return Config(
        bot_token=token,
        schedule_url=schedule_url,
        check_interval_minutes=int(os.getenv("CHECK_INTERVAL_MINUTES", "15")),
        weekly_day=os.getenv("WEEKLY_DAY", "mon").strip().lower(),
        weekly_hour=int(os.getenv("WEEKLY_HOUR", "7")),
        weekly_minute=int(os.getenv("WEEKLY_MINUTE", "30")),
        timezone=os.getenv("TIMEZONE", "Europe/Moscow").strip(),
        db_path=os.getenv("DB_PATH", "bot_data.db").strip(),
        admin_chat_id=admin_chat_id,
    )
