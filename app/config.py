"""Pydantic BaseSettings for Smartex — reads the project-root ``.env`` file.

Everything secrets- or money-related is typed here so no ``FLOAT`` ever touches
the codebase: money is always ``decimal.Decimal``.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- general -------------------------------------------------------
    app_name: str = "Smartex East Africa Systems"
    app_env: str = "dev"
    base_url: str = "http://localhost:8000"
    database_url: str = "postgresql+psycopg://smartex:smartex@localhost:5432/smartex_land_audit"

    # --- Meta WhatsApp Cloud API --------------------------------------
    graph_version: str = "v27.0"  # pinned per spec — do not bump casually
    whatsapp_verify_token: str = "smartex-verify-token"
    whatsapp_app_secret: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""

    # --- Twilio WhatsApp (secondary channel — sandbox / demo) ----------
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""       # validates inbound X-Twilio-Signature
    twilio_api_key_sid: str = ""      # SK... — outbound auth (revocable)
    twilio_api_key_secret: str = ""
    twilio_whatsapp_from: str = ""    # e.g. "whatsapp:+14155238886"

    # --- M-Pesa STK Push (Daraja; Pay Hero compatible callback) --------
    mpesa_provider: str = "daraja"
    mpesa_env: str = "sandbox"
    mpesa_consumer_key: str = ""
    mpesa_consumer_secret: str = ""
    mpesa_passkey: str = ""
    mpesa_shortcode: str = "174379"
    mpesa_callback_url: str = ""  # empty -> {base_url}/mpesa/callback

    # --- product / audit tuning ---------------------------------------
    report_price_kes: Decimal = Field(default=Decimal("200.00"), ge=0)
    audit_party_similarity: float = Field(default=0.45, ge=0.0, le=1.0)
    audit_lr_similarity: float = Field(default=0.55, ge=0.0, le=1.0)
    whatsapp_reply_char_limit: int = 3800

    # --- scraper endpoints ---------------------------------------------
    gazette_base_url: str = "https://new.kenyalaw.org/gazettes"
    causelist_base_url: str = "https://causelist.court.go.ke"
    kenyalaw_search_url: str = "https://new.kenyalaw.org/search/"
    # JSON search endpoint — the HTML search page is Cloudflare-protected, and
    # pykenyalaw currently rejects the payload shape, so the httpx fallback
    # reads this instead (results_html carries the same anchors).
    kenyalaw_api_url: str = "https://kenyalaw.org/search/api/documents/"
    playwright_headless: bool = True
    # kenyalaw.org (Cloudflare) answers 403 to non-browser User-Agents, so the
    # scrapers must present a normal browser string. Verified 2026-12-23:
    #   SmartexLandAudit/1.0 (...)  -> 403
    #   Mozilla/5.0 ... Chrome/131  -> 200 (search + gazettes)
    user_agent: str = (
        "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    http_timeout_seconds: float = 45.0

    # --- derived --------------------------------------------------------
    @property
    def mpesa_result_url(self) -> str:
        """Daraja ResultURL / Pay Hero callBackUrl."""
        if self.mpesa_callback_url:
            return self.mpesa_callback_url
        return f"{self.base_url.rstrip('/')}/mpesa/callback"

    @property
    def mpesa_stkpush_url(self) -> str:
        host = (
            "https://api.safaricom.co.ke"
            if self.mpesa_env == "production"
            else "https://sandbox.safaricom.co.ke"
        )
        return f"{host}/mpesa/stkpush/v1/processrequest"

    @property
    def mpesa_oauth_url(self) -> str:
        host = (
            "https://api.safaricom.co.ke"
            if self.mpesa_env == "production"
            else "https://sandbox.safaricom.co.ke"
        )
        return f"{host}/oauth/v1/generate?grant_type=client_credentials"

    @property
    def is_production(self) -> bool:
        return self.app_env == "prod"

    @field_validator("base_url")
    @classmethod
    def _strip_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
