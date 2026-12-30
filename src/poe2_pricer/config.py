"""由環境變數或 .env 載入的應用程式設定。"""

from functools import lru_cache
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

_ALLOWED_BIND_NETWORKS = tuple(
    ip_network(cidr)
    for cidr in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",  # Tailscale IPv4 (CGNAT)
        "::1/128",
        "fc00::/7",  # IPv6 ULA，含 Tailscale fd7a:115c:a1e0::/48
    )
)

# 其他欄位留空視為未設定並採用預設值；這些欄位的空字串則是有意義的設定值。
_EMPTY_IS_MEANINGFUL = frozenset({"new_api_reasoning_effort"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    new_api_base_url: str = ""
    new_api_api_key: SecretStr = SecretStr("")
    new_api_vision_model: str = ""
    new_api_text_model: str = ""
    # 空字串或 None 表示請求不帶 reasoning_effort
    new_api_reasoning_effort: Literal["", "minimal", "low", "medium", "high"] | None = (
        "medium"
    )

    poe2_realm: Literal["intl", "tw"] = "intl"
    poe2_league: str = "Standard"
    poe2_poesessid: SecretStr = SecretStr("")

    bind_host: str = "127.0.0.1"
    bind_port: int = Field(default=8000, ge=1, le=65535)

    db_path: Path = Path("data/poe2_pricer.db")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """忽略空的環境變數，`_EMPTY_IS_MEANINGFUL` 除外。

        內建的 `env_ignore_empty` 只能套用到全部欄位，會讓
        `NEW_API_REASONING_EFFORT=` 變回預設的 medium 而無法停用。
        """
        for source in (env_settings, dotenv_settings):
            if isinstance(source, EnvSettingsSource):
                source.env_vars = {
                    name: value
                    for name, value in source.env_vars.items()
                    if value or name in _EMPTY_IS_MEANINGFUL
                }
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    @field_validator("bind_host")
    @classmethod
    def _require_private_bind_host(cls, value: str) -> str:
        """只接受 loopback、區網與 Tailscale IP，拒絕萬用位址與公網 IP。"""
        try:
            address = ip_address(value)
        except ValueError:
            raise ValueError("BIND_HOST 必須是明確的 IP 位址") from None
        if not any(address in network for network in _ALLOWED_BIND_NETWORKS):
            raise ValueError(
                "BIND_HOST 只能是 loopback、區網或 Tailscale IP，"
                "不可使用 0.0.0.0、:: 或公網 IP"
            )
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
