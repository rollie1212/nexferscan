from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    deepseek_api_key: SecretStr | None = None
    deepseek_model: str = "deepseek-v4-flash"
    database_url: SecretStr | None = None
    notion_token: SecretStr | None = None
    notion_parent_page_id: UUID | None = None
    app_timezone: str = "Europe/Prague"
    daily_search_limit: int = Field(56, ge=0)
    daily_fetch_limit: int = Field(56, ge=0)
    daily_ai_token_limit: int = Field(2000000, ge=0)
    daily_cost_limit_usd: Decimal = Field(Decimal("1.00"), ge=0)
    search_cost_usd: Decimal = Field(Decimal("0.00075"), ge=0)
    fetch_cost_usd: Decimal = Field(Decimal("0.00075"), ge=0)
    ai_input_usd_per_million: Decimal = Field(Decimal("0.30"), ge=0)
    ai_output_usd_per_million: Decimal = Field(Decimal("1.20"), ge=0)
    log_level: str = "INFO"
    freshness_days: int = Field(7, ge=1, le=30)

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.app_timezone)
