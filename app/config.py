from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    bale_token: SecretStr
    webhook_secret: SecretStr
    update_mode: Literal["webhook", "polling"] = "webhook"
    storage_dir: Path = Path("storage")
    attachment_limit: int = Field(20_000_000, ge=1, le=20_000_000)
