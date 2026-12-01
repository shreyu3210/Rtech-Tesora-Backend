"""
app/config.py
─────────────
Loads every env-var the application needs from the .env file (or the real
environment).  pydantic-settings validates types at startup so a missing
required variable raises a clear error immediately.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # ── Database ───────────────────────────────────────────────────────────
    DATABASE_URL: str  # mysql+pymysql://user:pass@host:port/dbname

    # ── JWT ───────────────────────────────────────────────────────────────
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440  # 24 h

    # ── CORS / Frontend ───────────────────────────────────────────────────
    # Comma-separated list so we can allow multiple origins in production
    # e.g. "https://rtechtesora.com,https://www.rtechtesora.com"
    FRONTEND_ORIGIN: str = "http://localhost:3000"

    # ── SMTP (Transactional Email) ────────────────────────────────────────
    SMTP_HOST: str = "smtp.hostinger.com"
    SMTP_PORT: int = 587
    SMTP_USER: str = "noreply@rtechtesora.com"
    SMTP_PASSWORD: str = ""
    SMTP_FROM_NAME: str = "Rtech Tesora"
    SMTP_TLS: bool = True       # STARTTLS on port 587
    SMTP_SSL: bool = False      # SSL/TLS on port 465
    ORDER_INQUIRY_TO_EMAIL: str = "sales@rtechtesora.com"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",          # ignore unknown vars in .env
    )

    # ── Computed helpers ──────────────────────────────────────────────────
    @property
    def allowed_origins(self) -> list[str]:
        """Return a Python list from the comma-separated FRONTEND_ORIGIN."""
        return [o.strip() for o in self.FRONTEND_ORIGIN.split(",") if o.strip()]


settings = Settings()
