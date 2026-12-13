"""
Configuration for ETL pipeline.
Loads from .env file (if present) and environment variables.
"""

import os
from dataclasses import dataclass, field
from typing import Optional

from dotenv import load_dotenv


# Load .env if it exists (relative to this file)
_env_path = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(_env_path):
    load_dotenv(_env_path)


@dataclass
class ODataConfig:
    """1C:ZUP OData service configuration."""
    base_url: str = ""
    username: str = ""
    password: str = ""
    page_size: int = 1000
    retry_max: int = 3
    retry_base_delay: float = 5.0
    http_timeout: int = 30


@dataclass
class PostgresConfig:
    """PostgreSQL connection configuration."""
    host: str = "localhost"
    port: int = 5432
    database: str = "datalens_cardio"
    user: str = "datalens_user"
    password: str = "datalens_password"

    @property
    def connection_url(self) -> str:
        return (
            f"postgresql://{self.user}:{self.password}"
            f"@{self.host}:{self.port}/{self.database}"
        )


@dataclass
class ETLConfig:
    """Top-level ETL configuration."""
    odata: ODataConfig = field(default_factory=ODataConfig)
    postgres: PostgresConfig = field(default_factory=PostgresConfig)
    log_file: str = "/tmp/etl_zup_cardio.log"
    mode: str = "incremental"  # "incremental" or "full"

    # Test period defaults
    period_from: str = "2021-01-01"
    period_to: str = "2021-12-31"


def load_config() -> ETLConfig:
    """Load configuration from environment variables / .env file."""
    return ETLConfig(
        odata=ODataConfig(
            base_url=os.getenv("BASE_URL", ""),
            username=os.getenv("ODATA_USERNAME", ""),
            password=os.getenv("ODATA_PASSWORD", ""),
            page_size=int(os.getenv("ODATA_PAGE_SIZE", "1000")),
            retry_max=int(os.getenv("RETRY_MAX", "3")),
            retry_base_delay=float(os.getenv("RETRY_BASE_DELAY", "5")),
            http_timeout=int(os.getenv("HTTP_TIMEOUT", "30")),
        ),
        postgres=PostgresConfig(
            host=os.getenv("PG_HOST", "localhost"),
            port=int(os.getenv("PG_PORT", "5432")),
            database=os.getenv("PG_DATABASE", "datalens_cardio"),
            user=os.getenv("PG_USER", "datalens_user"),
            password=os.getenv("PG_PASSWORD", "datalens_password"),
        ),
        log_file=os.getenv("LOG_FILE", "/tmp/etl_zup_cardio.log"),
        mode=os.getenv("ETL_MODE", "incremental"),
    )
