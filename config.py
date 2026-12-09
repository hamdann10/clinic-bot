from functools import lru_cache
import re
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    CLINIC_NAME: str = "Dero Skin Clinic"
    MISSED_CALL_WEBHOOK_SECRET: str = "missed_call_secret_2026"
    TEMPLATE_MISSED_CALL: str = "clinic_missed_call_deflect"

    CLINIC_MAPS_URL: str = "https://maps.google.com"

    # App
    APP_ENV: str = "production"
    TIMEZONE: str = "Asia/Kolkata"
    LOG_LEVEL: str = "INFO"
    SESSION_DB_PATH: str = "clinic_sessions.db"

    # Meta WhatsApp Cloud API
    WHATSAPP_VERIFY_TOKEN: str = "clinic_secret_2026"
    WHATSAPP_ACCESS_TOKEN: str
    WHATSAPP_PHONE_NUMBER_ID: str
    WHATSAPP_API_VERSION: str = "v21.0"

    # Google Services
    GOOGLE_SERVICE_ACCOUNT_FILE: str = "service_account.json"
    GOOGLE_SERVICE_ACCOUNT_JSON: str = ""
    GOOGLE_SPREADSHEET_ID: str
    GOOGLE_CALENDAR_ID: str

    # Clinic Controls, Reminders & Reputation
    DOCTOR_PHONE: str = ""
    CLINIC_EMERGENCY_PHONE: str = "+91-98470-00000"
    GOOGLE_REVIEW_URL: str = "https://g.page/r/YOUR_CLINIC_REVIEW_LINK/review"
    SCHEDULER_INTERVAL_SECONDS: int = 300
    USE_WHATSAPP_TEMPLATES: bool = False
    TEMPLATE_REMINDER_24H: str = "clinic_reminder_24h"
    TEMPLATE_FOLLOWUP_CHECKIN: str = "clinic_followup_checkin"

    # Sprint 1: AI enquiry (Groq)
    ai_enquiry_enabled: bool = True
    groq_api_key: SecretStr = SecretStr("")
    groq_model: str = "openai/gpt-oss-120b"
    groq_reasoning_effort: Literal["low", "medium", "high"] = "low"
    groq_timeout_s: float = Field(8.0, ge=1.0, le=30.0)
    groq_max_completion_tokens: int = Field(1024, ge=256, le=4096)
    groq_strict_schema: bool = True
    ai_max_calls_per_phone_per_hour: int = Field(20, ge=1, le=200)
    reception_alert_phone: str = ""

    # Sprint 2: abandoned-enquiry nudge
    nudge_enabled: bool = True
    nudge_delay_minutes: int = Field(15, ge=1, le=1379)
    consultation_fee_label: str = ""

    # Sprint 3: clinic identity (blank = safe default, never a fake placeholder)
    clinic_display_name: str = ""
    clinic_helpline: str = ""
    clinic_maps_url: str = ""

    # Sprint 3 Milestone 4: native WhatsApp Flow ("Other Date & Time")
    WHATSAPP_FLOW_ID: str = ""
    WHATSAPP_FLOW_PRIVATE_KEY: str = ""
    WHATSAPP_FLOW_MODE: str = "draft"

    # Single-Writer Internal API (clinic-voice-agent)
    # Blank disables every /internal/* route (they answer HTTP 503).
    INTERNAL_API_KEY: str = ""

    # Production hardening
    META_APP_SECRET: str = ""
    # Optional dedicated secret for the WhatsApp Flow endpoint (falls back to META_APP_SECRET).
    APP_SECRET: str = ""
    ENV: str = "development"
    AI_RATE_LIMIT_MAX: int = Field(10, ge=1, le=1000)
    AI_RATE_LIMIT_WINDOW_SECONDS: int = Field(300, ge=1, le=86_400)
    SHEETS_CACHE_TTL_SECONDS: int = Field(300, ge=0, le=86_400)

    @field_validator("reception_alert_phone")
    @classmethod
    def _clean_reception_alert_phone(cls, value: str) -> str:
        digits = "".join(ch for ch in str(value).strip() if ch.isdigit())
        return digits

    @field_validator("consultation_fee_label")
    @classmethod
    def _clean_consultation_fee_label(cls, value: str) -> str:
        value = str(value).strip()
        if len(value) > 24:
            raise ValueError("consultation_fee_label_too_long")
        return value

    @field_validator("clinic_display_name")
    @classmethod
    def _clean_clinic_display_name(cls, value: str) -> str:
        value = str(value).strip()
        if len(value) > 60:
            raise ValueError("clinic_display_name_too_long")
        return value

    @field_validator("clinic_helpline")
    @classmethod
    def _clean_clinic_helpline(cls, value: str) -> str:
        value = str(value).strip()
        if not value:
            return ""
        if not re.fullmatch(r"^\+?[0-9][0-9 \-]{5,18}[0-9]$", value):
            raise ValueError("invalid_clinic_helpline")
        return value

    @field_validator("clinic_maps_url")
    @classmethod
    def _clean_clinic_maps_url(cls, value: str) -> str:
        value = str(value).strip()
        if not value:
            return ""
        if len(value) > 300:
            raise ValueError("clinic_maps_url_too_long")
        if not value.startswith("https://"):
            raise ValueError("invalid_clinic_maps_url")
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.TIMEZONE)

    @property
    def whatsapp_messages_url(self) -> str:
        return (
            f"https://graph.facebook.com/{self.WHATSAPP_API_VERSION}/"
            f"{self.WHATSAPP_PHONE_NUMBER_ID}/messages"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()