"""
Application Configuration Module
Primary Maintainer: Anshika Sharma (Deployment Manager & Backend Dev 1)
Updated for Phase 3: Production Security Hardening, Mandi Caching, and Governance
"""

import os
from typing import Optional, List
from pydantic import model_validator
from pydantic_settings import BaseSettings

INSECURE_DEV_SECRETS = {
    "dev-secret-change-me",
    "change-this-to-a-secure-random-secret-key-in-production",
    "secret",
    "default",
    "changeme",
    "insecure-secret-key",
}


class Settings(BaseSettings):
    # Environment & Deployment Mode
    environment: str = "development"  # "development" | "staging" | "production" | "test"

    # Default to local SQLite database if not overridden by .env or environment variable
    database_url: str = "sqlite:///./farmcart.db"
    auto_create_tables: bool = False  # Controlled schema creation; use Alembic in production
    secret_key: str = "dev-secret-change-me"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440
    platform_fee_percent: float = 8.0
    logistics_share_percent: float = 15.0

    # CORS Allowed Origins (Comma-separated string or list)
    cors_allowed_origins: str = "http://localhost:3000,http://localhost:8000,http://127.0.0.1:8000,http://127.0.0.1:5500"
    render_external_url: Optional[str] = None

    # Phase 2: Payment Gateway & Settlement Configuration
    payment_provider: str = "mock"  # "mock" | "razorpay"
    payment_mode: str = "sandbox"   # "sandbox" | "live"
    payment_key_id: str = "rzp_test_placeholder"
    payment_key_secret: str = "rzp_secret_placeholder"
    payment_webhook_secret: str = "rzp_webhook_secret_placeholder"
    payment_callback_url: str = "http://localhost:8000/payments/callback"
    payment_webhook_url: str = "http://localhost:8000/payments/webhooks/razorpay"
    payment_live_enabled: bool = False

    # Phase 2: Timing, Windows & Upload Buffers
    buyer_confirmation_period_hours: float = 24.0
    dispute_window_hours: float = 24.0
    upload_dir: str = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "uploads", "disputes")
    max_upload_size_mb: int = 5

    # Phase 4/5: Automatic Escrow Release Background Processor
    escrow_auto_release_enabled: bool = True
    escrow_auto_release_interval_seconds: int = 60
    escrow_claim_lease_seconds: int = 300
    escrow_max_release_attempts: int = 10
    escrow_retry_base_seconds: int = 30
    escrow_worker_id: Optional[str] = None

    # Phase 2: Batching & Scheduling Configuration Defaults
    default_min_batch_threshold_kg: float = 25.0
    default_max_batch_weight_kg: float = 1000.0
    default_max_batch_orders: int = 50
    default_prep_buffer_hours: float = 4.0
    default_dispatch_buffer_hours: float = 2.0

    # Phase 3: Mandi Price Intelligence & OGD Configuration
    ogd_api_key: Optional[str] = None
    ogd_resource_uuid: str = "9ef84268-d588-465a-a308-a864a43d0070"
    ogd_base_url: str = "https://api.data.gov.in/resource"
    mandi_cache_ttl_hours: float = 6.0
    mandi_history_days: int = 90
    ogd_request_timeout_seconds: float = 10.0
    mandi_failure_cooldown_minutes: float = 5.0
    mandi_csv_max_size_mb: int = 5
    mandi_csv_max_rows: int = 5000

    @property
    def is_sqlite(self) -> bool:
        return (self.database_url or "").strip().lower().startswith("sqlite")

    @property
    def is_postgres(self) -> bool:
        url = (self.database_url or "").strip().lower()
        return url.startswith("postgresql") or url.startswith("postgres")

    @property
    def allowed_cors_origins(self) -> List[str]:
        """Parse comma-separated origins, include hosted URL if set, and strip whitespace."""
        origins = [orig.strip() for orig in (self.cors_allowed_origins or "").split(",") if orig.strip()]
        ext = (self.render_external_url or "").strip().rstrip("/")
        if ext and ext not in origins:
            origins.append(ext)
        return origins or ["http://localhost:8000"]

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        """Enforce strict production security: reject default secrets and require strong entropy."""
        env_lower = (self.environment or "").strip().lower()
        if env_lower in ("production", "prod"):
            secret = (self.secret_key or "").strip()
            if secret in INSECURE_DEV_SECRETS:
                raise ValueError(
                    "Production deployment rejected: A secure, non-default SECRET_KEY must be provided via environment variables. "
                    "Known development secrets are forbidden in production."
                )
            if len(secret) < 32:
                raise ValueError(
                    f"Production deployment rejected: SECRET_KEY must contain at least 32 characters for HS256 security. "
                    f"Current length is {len(secret)} characters."
                )
        return self

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


settings = Settings()

