"""All runtime configuration, read from environment variables (or a .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    # --- Local model (Ollama or vLLM; both expose an OpenAI-compatible /v1 API) ---
    local_base_url: str = field(default_factory=lambda: _env("LOCAL_LLM_BASE_URL", "http://localhost:11434/v1"))
    local_model: str = field(default_factory=lambda: _env("LOCAL_LLM_MODEL", "llama3.1:8b"))
    local_timeout_s: float = field(default_factory=lambda: _float("LOCAL_LLM_TIMEOUT_S", 120))
    # What one GPU-hour costs you (electricity + amortised hardware, or a rented GPU's hourly rate).
    local_gpu_cost_per_hour_gbp: float = field(default_factory=lambda: _float("LOCAL_GPU_COST_PER_HOUR_GBP", 0.05))

    # --- Hosted fallback (Anthropic Claude) ---
    hosted_enabled: bool = field(default_factory=lambda: _env("HOSTED_FALLBACK_ENABLED", "true").lower() == "true")
    hosted_model: str = field(default_factory=lambda: _env("HOSTED_MODEL", "claude-opus-5-5"))

    # --- Storage ---
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", str(ROOT / "data"))))
    crm_database_url: str = field(default_factory=lambda: _env("CRM_DATABASE_URL", ""))  # postgres://... or blank for SQLite
    sheets_spreadsheet_id: str = field(default_factory=lambda: _env("GOOGLE_SHEETS_SPREADSHEET_ID", ""))
    google_service_account_file: str = field(default_factory=lambda: _env("GOOGLE_SERVICE_ACCOUNT_FILE", ""))

    # --- Email ---
    imap_host: str = field(default_factory=lambda: _env("IMAP_HOST"))
    imap_user: str = field(default_factory=lambda: _env("IMAP_USER"))
    imap_password: str = field(default_factory=lambda: _env("IMAP_PASSWORD"))
    smtp_host: str = field(default_factory=lambda: _env("SMTP_HOST"))
    smtp_port: int = field(default_factory=lambda: int(_env("SMTP_PORT", "587")))
    smtp_user: str = field(default_factory=lambda: _env("SMTP_USER"))
    smtp_password: str = field(default_factory=lambda: _env("SMTP_PASSWORD"))
    from_address: str = field(default_factory=lambda: _env("FROM_ADDRESS", "partnerships@example.com"))
    company_name: str = field(default_factory=lambda: _env("COMPANY_NAME", "Acme Leads"))

    # --- Enrichment (optional, off by default) ---
    enrich_web: bool = field(default_factory=lambda: _env("ENRICH_WEB", "false").lower() == "true")
    companies_house_api_key: str = field(default_factory=lambda: _env("COMPANIES_HOUSE_API_KEY"))

    # --- Measurement ---
    # Minutes a person takes to triage one inbound lead by hand. MEASURE THIS (see README) before quoting results.
    manual_minutes_per_lead: float = field(default_factory=lambda: _float("MANUAL_MINUTES_PER_LEAD", 8.0))

    @property
    def inbox_dir(self) -> Path:
        return self.data_dir / "inbox"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @property
    def state_db(self) -> Path:
        return self.data_dir / "agent_state.sqlite"

    @property
    def crm_url(self) -> str:
        return self.crm_database_url or f"sqlite:///{(self.data_dir / 'crm.sqlite').as_posix()}"


# Hosted price list, USD per million tokens (Anthropic first-party rates).
HOSTED_PRICES_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}
USD_TO_GBP = 0.79
FX_TO_GBP = {"GBP": 1.0, "USD": USD_TO_GBP, "EUR": 0.85}

settings = Settings()
