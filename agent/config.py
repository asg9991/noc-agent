"""Settings from the environment. No secrets in files: everything via env.

Variables:
  ZABBIX_URL    Lab JSON-RPC endpoint (e.g. http://localhost/api_jsonrpc.php)
  ZABBIX_TOKEN  API token (Bearer). Empty = no token.
  ZABBIX_USER / ZABBIX_PASSWORD  Local lab only via user.login (shell env).
"""

from __future__ import annotations

import os

from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()


class Settings(BaseModel):
    zabbix_url: str = Field(default="http://localhost/api_jsonrpc.php")
    zabbix_token: str = Field(default="")
    zabbix_user: str = Field(default="")
    zabbix_password: str = Field(default="")
    timeout: float = Field(default=15.0)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            zabbix_url=os.getenv("ZABBIX_URL", "http://localhost/api_jsonrpc.php"),
            zabbix_token=os.getenv("ZABBIX_TOKEN", ""),
            zabbix_user=os.getenv("ZABBIX_USER", ""),
            zabbix_password=os.getenv("ZABBIX_PASSWORD", ""),
            timeout=float(os.getenv("ZABBIX_TIMEOUT", "15")),
        )
