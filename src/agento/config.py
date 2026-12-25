"""Configuration and model pricing settings for AgentO."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ModelPricing(BaseModel):
    """Per-1M-token pricing in integer microdollars (1 USD = 1_000_000 microusd)."""

    input_per_1m_microusd: int = 0
    cached_input_per_1m_microusd: int = 0
    output_per_1m_microusd: int = 0


# Sensible defaults (microdollars per 1M tokens) — easily overridden via Settings.
DEFAULT_PRICING: dict[str, ModelPricing] = {
    # Gemini 2.5 Flash (~$0.30/1M in, $0.075/1M cached, $2.50/1M out)
    "gemini-2.5-flash": ModelPricing(
        input_per_1m_microusd=300_000,
        cached_input_per_1m_microusd=75_000,
        output_per_1m_microusd=2_500_000,
    ),
    # Gemini 2.5 Flash-Lite (~$0.10/1M in, $0.025/1M cached, $0.40/1M out)
    "gemini-2.5-flash-lite": ModelPricing(
        input_per_1m_microusd=100_000,
        cached_input_per_1m_microusd=25_000,
        output_per_1m_microusd=400_000,
    ),
    # Gemini 2.5 Pro (~$1.25/1M in, $0.3125/1M cached, $10.00/1M out)
    "gemini-2.5-pro": ModelPricing(
        input_per_1m_microusd=1_250_000,
        cached_input_per_1m_microusd=312_500,
        output_per_1m_microusd=10_000_000,
    ),
}


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_prefix="AGENTO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 7777
    allow_unsafe_non_loopback_bind: bool = False

    workspace_dir: Path = Field(default=Path("~/AgentOWorkspace"))
    data_dir: Path = Field(default=Path("~/.agento"))

    # Tier 0: Local Ollama or mlx-lm OpenAI-compatible server
    local_llm_base_url: str = "http://127.0.0.1:11434/v1"
    local_llm_api_key: str = "local-unused"
    tier0_fast_model: str = "qwen3.6:35b-a3b"
    tier0_strong_model: str = "qwen3.8:27b"
    tier0_num_ctx: int = 12288
    local_timeout_seconds: float = 120.0

    # Tier 1 / Tier 2: Google AI Studio (Gemini)
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    tier1_model: str = "gemini-2.5-flash"
    tier2_model: str = "gemini-2.5-pro"
    enable_tier2: bool = False
    cloud_timeout_seconds: float = 60.0

    # Hard cost & reliability guardrails
    default_run_budget_microusd: int = 50_000  # $0.05
    daily_global_budget_microusd: int = 1_000_000  # $1.00
    max_steps_per_run: int = 12
    max_active_tools_per_step: int = 6
    compaction_token_threshold: int = 9_000  # ~75% of 12K context
    max_workspace_read_bytes: int = 256 * 1024
    max_workspace_write_bytes: int = 512 * 1024
    max_http_fetch_bytes: int = 128 * 1024
    http_fetch_timeout_seconds: float = 15.0

    pricing_overrides: dict[str, ModelPricing] = Field(default_factory=dict)

    @property
    def resolved_workspace_dir(self) -> Path:
        return self.workspace_dir.expanduser().resolve()

    @property
    def resolved_data_dir(self) -> Path:
        return self.data_dir.expanduser().resolve()

    @property
    def db_path(self) -> Path:
        return self.resolved_data_dir / "agento.db"

    @property
    def auth_token_path(self) -> Path:
        return self.resolved_data_dir / "auth.token"

    def get_pricing(self, model_id: str, *, is_local: bool) -> ModelPricing:
        if is_local:
            return ModelPricing()
        if model_id in self.pricing_overrides:
            return self.pricing_overrides[model_id]
        if model_id in DEFAULT_PRICING:
            return DEFAULT_PRICING[model_id]
        # Conservative fallback if using a newer uncatalogued cloud model
        return ModelPricing(
            input_per_1m_microusd=1_000_000,
            cached_input_per_1m_microusd=250_000,
            output_per_1m_microusd=5_000_000,
        )
