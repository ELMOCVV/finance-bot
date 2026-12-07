from pydantic_settings import BaseSettings
from pydantic import field_validator
from functools import lru_cache


class Settings(BaseSettings):
    # Telegram (порожній рядок = бот не запускається, але API стартує)
    TELEGRAM_BOT_TOKEN: str = ""
    WEBHOOK_URL: str = ""

    # Публічна база для вхідних webhook-ів банків (Monobank).
    # Наприклад: https://money-deck.up.railway.app
    # Якщо порожньо — використовується WEBHOOK_URL.
    WEBHOOK_BASE_URL: str = ""

    # Ключ шифрування банківських токенів (Fernet). Будь-який рядок —
    # якщо це не валідний Fernet-ключ, з нього деривується 32-байтний ключ.
    TOKEN_ENCRYPTION_KEY: str = ""

    # Базовий URL Monobank Open API
    MONOBANK_API_URL: str = "https://api.monobank.ua"

    # Apple Wallet webhook (iOS «Команди» → POST /api/wallet-tx).
    # Секрет із заголовка X-Token; порожньо = ендпоінт завжди відповідає 403.
    WALLET_WEBHOOK_SECRET: str = ""
    # Telegram ID власника, на якого записуються витрати з Wallet.
    WALLET_OWNER_TG_ID: str = ""

    # Окремий бот-фінансовий асистент (Money Deck Advisor)
    ADVISOR_BOT_TOKEN: str = ""
    # Базовий URL бекенд-API (Advisor виконує дії через нього).
    # Локально — сам себе; у Railway — внутрішній URL сервісу api.
    BACKEND_URL: str = "http://localhost:8000"
    # Спільний секрет для викликів API від внутрішніх сервісів (Advisor →
    # заголовок X-Internal-Token). Порожньо = такі виклики заборонені.
    INTERNAL_API_TOKEN: str = ""

    # Публічний URL Mini App (фронтенд). Якщо задано — бот ставить кнопку
    # меню «Приложение», що відкриває його.
    MINI_APP_URL: str = ""

    # Anthropic Claude (порожній рядок = AI-виклики повернуть помилку gracefully)
    ANTHROPIC_API_KEY: str = ""

    # База даних
    DATABASE_URL: str = "sqlite+aiosqlite:///./finance.db"

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def fix_async_driver(cls, v: str) -> str:
        # Railway передає postgres:// або postgresql:// — замінюємо на asyncpg-драйвер
        if v.startswith("postgres://"):
            v = v.replace("postgres://", "postgresql+asyncpg://", 1)
        elif v.startswith("postgresql://"):
            v = v.replace("postgresql://", "postgresql+asyncpg://", 1)
        return v

    # Обмінні курси
    NBU_API_URL: str = "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange"
    COINGECKO_API_URL: str = "https://api.coingecko.com/api/v3"

    # CORS
    CORS_ORIGINS: list[str] = ["http://localhost:5173", "http://localhost:3000"]

    # Кеш курсів (секунди)
    EXCHANGE_RATE_CACHE_TTL: int = 3600

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
