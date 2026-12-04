"""The permission check: an identity may hold no more than its mode allows."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from paperless_mcp.errors import (
    ConfigError,
    PaperlessError,
    PaperlessStatusError,
    PermissionDrift,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from paperless_mcp.paperless import PaperlessClient


logger = logging.getLogger(__name__)

PRIVATE_TAG = "private"
INBOX_TAG = "inbox"
FILED_TAG = "claude-filed"
EXTRACTION_FIELD = "Extraction"
RETRIES_FIELD = "Extraction Retries"

# What each mode may hold: codename prefixes, and codenames allowed by name.
ALLOWED: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {
    "read": (("view_",), frozenset()),
    # @spec DACC-ID-010
    "write": (
        ("view_",),
        frozenset({"change_document", "add_correspondent", "add_note"}),
    ),
}


# @spec DACC-ID-003, DACC-ID-004, DACC-ID-010
async def verify_permissions(client: PaperlessClient, mode: str) -> str:
    """Return the identity's Paperless username, or raise `PermissionDrift`."""
    body = await client.get("/api/ui_settings/")
    user = body.get("user")
    permissions = body.get("permissions")
    # A body that does not say what the identity holds proves nothing about it.
    if (
        not isinstance(user, dict)
        or not isinstance(user.get("username"), str)
        or not isinstance(user.get("is_superuser"), bool)
        or not isinstance(permissions, list)
    ):
        raise PaperlessError("Paperless answered the permission read with an unexpected body.")
    username = str(user["username"])
    if user["is_superuser"]:
        raise PermissionDrift(f"{username} is a Paperless superuser.")
    prefixes, named = ALLOWED[mode]
    excess = sorted(
        str(p) for p in permissions if not str(p).startswith(prefixes) and str(p) not in named
    )
    if excess:
        raise PermissionDrift(
            f"{username} holds more than mode {mode!r} allows: {', '.join(excess)}."
        )
    return username


# @spec DACC-ID-008
async def verify_names(
    client: PaperlessClient,
    excluded_document_types: Sequence[str],
    sealed_document_types: Sequence[str] = (),
    *,
    writes: bool = False,
) -> None:
    """Raise `ConfigError` unless every tag, type and field the rules name exists by name.

    `writes` adds the names only the write rules use: the `inbox` and `claude-filed` tags
    and the extractor's `Extraction` and `Extraction Retries` fields.
    """
    tags = {str(t["name"]).casefold() for t in await client.list_all("/api/tags/")}
    for tag in (PRIVATE_TAG, *((INBOX_TAG, FILED_TAG) if writes else ())):
        if tag not in tags:
            raise ConfigError(f"Paperless has no tag named {tag!r}.")
    types = {str(t["name"]).casefold() for t in await client.list_all("/api/document_types/")}
    for name in (*excluded_document_types, *sealed_document_types):
        if name.casefold() not in types:
            raise ConfigError(f"Paperless has no document type named {name!r}.")
    if writes:
        fields = {str(f["name"]).casefold() for f in await client.list_all("/api/custom_fields/")}
        for name in (EXTRACTION_FIELD, RETRIES_FIELD):
            if name.casefold() not in fields:
                raise ConfigError(f"Paperless has no custom field named {name!r}.")


class PermissionMonitor:
    """Repeats the permission check while the server runs."""

    def __init__(
        self,
        check: Callable[[], Awaitable[None]],
        *,
        interval: float,
        on_drift: Callable[[], None],
    ) -> None:
        self._check = check
        self._interval = interval
        self._on_drift = on_drift

    # @spec DACC-ID-006, DACC-ID-007, DACC-ID-009
    async def run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self._check()
            except PermissionDrift as drift:
                logger.error("Permission check failed: %s", drift)
                self._on_drift()
                return
            except PaperlessError as error:
                if isinstance(error, PaperlessStatusError) and error.status in (401, 403):
                    # A token Paperless no longer accepts will not start working again,
                    # and a server holding one answers every call with an error.
                    logger.error(
                        "Permission check failed: Paperless rejected the token (HTTP %d).",
                        error.status,
                    )
                    self._on_drift()
                    return
                logger.warning(
                    "Permission check could not be made (%s); retrying.", type(error).__name__
                )
            except Exception as error:
                # The check must outlive a failure nobody foresaw, or drift goes unseen.
                logger.error(
                    "Permission check failed unexpectedly (%s); retrying.", type(error).__name__
                )
