"""Application settings with safe handling of local secrets."""

from datetime import datetime
from typing import Literal, Optional

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from patient_ops_agent.db import is_sqlite_url, is_supabase_url, normalize_database_url


class Settings(BaseSettings):
    """Runtime configuration.

    The default provider is ``fake`` so deterministic tests and the local
    domain slice do not require a DeepSeek key. Real LLM mode must explicitly
    set ``LLM_PROVIDER=deepseek`` and ``DEEPSEEK_MODEL``.
    """

    app_env: Literal["development", "test", "demo", "production"] = "development"
    log_level: str = "INFO"

    # SQLite is the default local-development profile. Docker Compose overrides
    # all three URLs with PostgreSQL URLs for deployment-like verification.
    # Supabase uses the same PostgreSQL profile with the project's three schemas.
    agent_database_url: str = "sqlite:///./var/patient_ops/agent_ops.db"
    patient_ops_database_url: str = "sqlite:///./var/patient_ops/patient_ops.db"
    clinic_core_database_url: str = "sqlite:///./var/patient_ops/clinic_core.db"
    # Only needed by the one-off `patient-ops-supabase-setup` provisioning command.
    supabase_admin_database_url: Optional[str] = None

    patient_ops_base_url: str = "http://localhost:8001"
    clinic_core_base_url: str = "http://localhost:8002"

    llm_provider: Literal["fake", "deepseek"] = "fake"
    deepseek_api_key: Optional[SecretStr] = None
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: Optional[str] = None
    llm_timeout_seconds: float = 30.0
    llm_max_attempts: int = 1
    # A paid model on a public endpoint needs a deterministic escape hatch: the
    # workflow turns an understanding exception into a human handoff, so without
    # a fallback every transient model error would create operator work.
    llm_fallback_enabled: bool = True
    llm_failure_threshold: int = 3
    llm_recovery_timeout_seconds: float = 60.0
    demo_business_clock: Optional[datetime] = datetime.fromisoformat("2026-08-14T09:00:00+08:00")
    dynamic_demo: bool = False

    confirmation_ttl_seconds: int = 300
    max_retry_attempts: int = 3
    outbox_batch_size: int = 20
    outbox_poll_interval_seconds: float = 1.0
    outbox_lease_seconds: int = 60
    recovery_delay_seconds: int = 30
    recovery_lease_seconds: int = 60
    lark_synthetic_sync_enabled: bool = False
    lark_base_token: Optional[str] = None
    lark_table_id: Optional[str] = None
    actor_token_signing_secret: SecretStr = SecretStr("change-me-in-development-only")

    # Demo controls are opt-in.  Production profiles never expose the
    # scenario controller, even if an environment accidentally enables it.
    enable_demo_scenarios: bool = False

    # --- Public-surface abuse and cost guard ---
    # The demo login password is published in the README and every patient
    # message costs one billed model call. Limits are enforced per API replica;
    # a multi-replica deployment needs a shared counter store.
    rate_limit_enabled: bool = True
    rate_limit_login_per_minute: int = 10
    rate_limit_message_per_minute: int = 30

    # --- Integration reliability ---
    # Gateway-level timeout (seconds) for external system HTTP calls.
    gateway_timeout_seconds: float = 10.0
    # Circuit breaker thresholds per external system.
    circuit_failure_threshold: int = 5
    circuit_recovery_timeout_seconds: float = 30.0

    # --- Fault injection (deterministic, off by default) ---
    # These allow demonstrating failure scenarios without random CI flakiness.
    # Set MOCK_*_LATENCY_MS > 0 to simulate slow responses.
    # Set MOCK_*_FAILURE_RATE to 1.0 for deterministic failure (use with
    # the explicit fault hooks in ClinicCoreData for precise test control).
    mock_clinic_core_latency_ms: int = 0
    mock_clinic_core_failure_rate: float = 0.0
    mock_patient_ops_latency_ms: int = 0
    mock_patient_ops_failure_rate: float = 0.0

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    def validate_llm_configuration(self) -> None:
        """Fail only when real DeepSeek mode is explicitly selected."""

        if self.llm_provider == "deepseek":
            if self.deepseek_api_key is None or not self.deepseek_api_key.get_secret_value():
                raise ValueError("DEEPSEEK_API_KEY is required when LLM_PROVIDER=deepseek")
            if not self.deepseek_model:
                raise ValueError("DEEPSEEK_MODEL is required when LLM_PROVIDER=deepseek")

    @property
    def uses_sqlite(self) -> bool:
        return is_sqlite_url(self.agent_database_url)

    @property
    def uses_supabase(self) -> bool:
        return any(
            is_supabase_url(url)
            for url in (
                self.agent_database_url,
                self.patient_ops_database_url,
                self.clinic_core_database_url,
            )
        )

    def validate_storage_configuration(self) -> None:
        urls = (self.agent_database_url, self.patient_ops_database_url, self.clinic_core_database_url)
        sqlite_flags = [is_sqlite_url(url) for url in urls]
        if any(sqlite_flags) and not all(sqlite_flags):
            raise ValueError("all database URLs must use the same SQLite or PostgreSQL profile")
        if all(sqlite_flags):
            return
        for url in urls:
            normalize_database_url(url)
        supabase_flags = [is_supabase_url(url) for url in urls]
        if any(supabase_flags) and not all(supabase_flags):
            raise ValueError(
                "all database URLs must point to Supabase or all use generic PostgreSQL"
            )

    def validate_dynamic_demo_configuration(self) -> None:
        """Reject rolling synthetic slots only where they are actually unsafe.

        The real constraint is a single Clinic Core writer, because the mock
        saves its whole document and no database transaction protects two
        writers from clobbering each other. That invariant is structural rather
        than engine-specific: it holds for the SQLite embedded profile (one
        `patient-ops-agent` process) and for the PostgreSQL profile (exactly one
        `clinic-core-mock` replica owning the `clinic_core` schema), and it is
        broken by scaling either out rather than by choosing PostgreSQL.

        Production stays excluded for a correctness reason, not a deployment
        one: expired-slot filtering only runs in this mode, so a real-clock
        deployment without it would offer past slots as bookable.
        """

        if self.dynamic_demo and self.app_env == "production":
            raise ValueError("DYNAMIC_DEMO is unavailable in production")

    def validate_lark_configuration(self) -> None:
        if self.lark_synthetic_sync_enabled:
            if self.app_env == "production":
                raise ValueError("Feishu synthetic sync is unavailable in production")
            if not self.lark_base_token or not self.lark_table_id:
                raise ValueError("LARK_BASE_TOKEN and LARK_TABLE_ID are required for Feishu sync")
