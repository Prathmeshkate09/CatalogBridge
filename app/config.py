from functools import cached_property

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    postgres_password: SecretStr
    rest001_key: SecretStr
    groc001_key: SecretStr
    phar001_key: SecretStr
    delivery_key: SecretStr
    ops_key: SecretStr
    db_host: str = "127.0.0.1"
    db_port: int = 5432
    test_db_port: int = 55432
    max_feed_size_mb: int = Field(default=10, gt=0)
    max_items_per_feed: int = Field(default=10000, gt=0)
    max_removal_fraction: float = Field(default=0.5, ge=0, le=1)
    log_level: str = "INFO"

    @cached_property
    def keys(self):
        return {
            name: getattr(self, name.lower() + "_key").get_secret_value()
            for name in ("REST001", "GROC001", "PHAR001", "delivery", "ops")
        }

    @model_validator(mode="after")
    def check_keys(self):
        if len(set(self.keys.values())) != len(self.keys) or any(
            len(k) < 16 or not k.isascii() for k in self.keys.values()
        ):
            raise ValueError("Configure distinct API keys of at least 16 ASCII characters")
        return self

    def url(self, testing=False):
        return URL.create(
            "postgresql+psycopg",
            username="bridge",
            password=self.postgres_password.get_secret_value(),
            host=self.db_host,
            port=self.test_db_port if testing else self.db_port,
            database="catalogbridge_test" if testing else "catalogbridge",
        )


settings = Settings()
