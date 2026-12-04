"""Settings and the identity map."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

from paperless_mcp.errors import ConfigError

if TYPE_CHECKING:
    from collections.abc import Mapping


class IdentityConfig(BaseModel):
    """One identity-map entry as configured: the token is named, not held."""

    email: str
    token_env: str
    mode: str


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PAPERLESS_MCP_")

    paperless_url: str
    paperless_ui_url: str
    access_team_domain: str
    access_audience: str
    identities: list[IdentityConfig] = []
    excluded_document_types: list[str] = ["School Record"]
    # Mirrors the document-intake schemas that carry `seal`.
    sealed_document_types: list[str] = ["Credit Report"]
    allowed_hosts: list[str] = []
    host: str = "0.0.0.0"
    port: int = 8000
    permission_check_interval_seconds: float = 3600.0


@dataclass(frozen=True)
class Identity:
    email: str
    token: str
    mode: str


READ = "read"
WRITE = "write"
MODES = (READ, WRITE)

# The identities of one mode, keyed by lower-cased email.
IdentityMap = dict[str, dict[str, Identity]]


# @spec DACC-ID-002
def load_identities(settings: Settings, environ: Mapping[str, str]) -> IdentityMap:
    """Resolve the identity map: mode, then lower-cased email, to identity.

    An email may hold one identity in each mode; the endpoint a call arrives on picks which.
    """
    if not settings.identities:
        raise ConfigError("The identity map is empty.")
    identities: IdentityMap = {}
    for entry in settings.identities:
        email = entry.email.strip().lower()
        if not email:
            raise ConfigError("An identity has no email.")
        if entry.mode not in MODES:
            raise ConfigError(
                f"Identity {email} has mode {entry.mode!r}; only 'read' and 'write' exist."
            )
        of_mode = identities.setdefault(entry.mode, {})
        if email in of_mode:
            raise ConfigError(f"Identity {email} appears more than once in mode {entry.mode!r}.")
        token = environ.get(entry.token_env, "").strip()
        if not token:
            raise ConfigError(f"Identity {email} names {entry.token_env}, which is not set.")
        of_mode[email] = Identity(email=email, token=token, mode=entry.mode)
    return identities
