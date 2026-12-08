"""The write endpoint: its perimeter, its identities, its tools and its audit lines."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from paperless_mcp.config import IdentityConfig, load_identities
from paperless_mcp.errors import ConfigError, PermissionDrift
from paperless_mcp.server import prepare

from .conftest import (
    HOST,
    WRITE_PATH,
    WRITER_ENVIRON,
    WRITER_TOKEN,
    add_filing_data,
    build,
    http_client,
    mcp_session,
    payload,
    with_writer,
)
from .fake_paperless import VIEW_PERMISSIONS, WRITER_PERMISSIONS, User
from .test_server import audit_lines

if TYPE_CHECKING:
    from starlette.applications import Starlette

    from paperless_mcp.config import Settings

    from .conftest import AccessKeys
    from .fake_paperless import FakePaperless

READ_TOOLS = {
    "list_schema",
    "search_documents",
    "get_document",
    "summarize_field",
    "run_saved_view",
}
WRITE_TOOLS = {
    "file_document",
    "add_correspondent",
    "add_note",
    "propose_changes",
    "apply_changes",
}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


@pytest.fixture
def writer_settings(settings: Settings) -> Settings:
    return with_writer(settings)


async def writer_app(
    settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> Starlette:
    add_filing_data(fake)
    return await build(settings, fake, access_keys, WRITER_ENVIRON)


async def status(
    app: Starlette, path: str, token: str | None, *, host: str = HOST, serve: bool = True
) -> int:
    """The status an initialize request to `path` gets. The app's lifespan runs once, so a
    test checking several statuses enters it itself and passes `serve=False`."""
    async with http_client(app, token, serve=serve) as client:
        response = await client.post(
            path,
            json=INITIALIZE,
            headers={"host": host, "accept": "application/json, text/event-stream"},
        )
    return response.status_code


# -- the perimeter -----------------------------------------------------------------------


# @spec DACC-ACC-009
async def test_the_write_endpoint_is_served_when_a_write_identity_exists(
    writer_settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    assert await status(app, WRITE_PATH, access_keys.token()) == 200


# @spec DACC-ACC-010
async def test_the_write_endpoint_is_404_without_a_write_identity(
    settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    app = await build(settings, fake, access_keys)
    assert await status(app, WRITE_PATH, access_keys.token()) == 404


# @spec DACC-ACC-001
async def test_the_read_endpoint_is_exactly_mcp(
    writer_settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    async with app.router.lifespan_context(app):
        async with mcp_session(app, access_keys.token(), serve=False) as session:
            tools = {t.name for t in (await session.list_tools()).tools}
        assert await status(app, "/mcp/other", access_keys.token(), serve=False) == 404
    assert tools == READ_TOOLS


# @spec DACC-ACC-002, DACC-ACC-003
async def test_the_write_endpoint_requires_a_valid_access_jwt(
    writer_settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    async with app.router.lifespan_context(app):
        assert await status(app, WRITE_PATH, None, serve=False) == 401
        wrong_audience = access_keys.token(aud=["someone-else"])
        assert await status(app, WRITE_PATH, wrong_audience, serve=False) == 401
    assert fake.writes == []


# @spec DACC-ACC-007
async def test_the_write_endpoint_checks_the_host(
    writer_settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    assert await status(app, WRITE_PATH, access_keys.token(), host="evil.test") == 421


# @spec DACC-ACC-005
async def test_each_endpoint_admits_only_identities_of_its_mode(
    settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    with_writer(settings, email="filer@example.com")
    app = await writer_app(settings, fake, access_keys)
    reader, filer = access_keys.token(), access_keys.token(email="FILER@example.com")
    async with app.router.lifespan_context(app):
        assert await status(app, WRITE_PATH, reader, serve=False) == 403
        assert await status(app, "/mcp", filer, serve=False) == 403
        assert await status(app, "/mcp", reader, serve=False) == 200
        assert await status(app, WRITE_PATH, filer, serve=False) == 200


# -- identities --------------------------------------------------------------------------


# @spec DACC-ID-001
async def test_each_endpoint_acts_only_as_its_own_identity(
    writer_settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    async with app.router.lifespan_context(app):
        for path, token in (("/mcp", "tok-reader"), (WRITE_PATH, WRITER_TOKEN)):
            before = len(fake.requests)
            async with mcp_session(app, access_keys.token(), serve=False, path=path) as session:
                payload(await session.call_tool("get_document", {"id": 21}))
            assert {r.token for r in fake.requests[before:]} == {token}
        before = len(fake.requests)
        async with mcp_session(app, access_keys.token(), serve=False, path=WRITE_PATH) as s:
            payload(await s.call_tool("add_note", {"id": 21, "text": "Sender unclear."}))
        assert {r.token for r in fake.requests[before:]} == {WRITER_TOKEN}


# @spec DACC-ID-002
def test_an_email_may_hold_one_identity_per_mode(writer_settings: Settings) -> None:
    load_identities(writer_settings, WRITER_ENVIRON)
    only_writer = writer_settings.model_copy(
        update={"identities": [writer_settings.identities[1]]}
    )
    load_identities(only_writer, WRITER_ENVIRON)


# @spec DACC-ID-002
@pytest.mark.parametrize("mode", ["write", "read"])
def test_an_email_repeated_within_a_mode_refuses_to_start(
    writer_settings: Settings, mode: str
) -> None:
    writer_settings.identities.append(
        IdentityConfig(email="OWNER@example.com", token_env="TOKEN_WRITER", mode=mode)
    )
    with pytest.raises(ConfigError):
        load_identities(writer_settings, WRITER_ENVIRON)


# @spec DACC-ID-010
@pytest.mark.parametrize(
    "extra",
    [
        "delete_document",
        "change_tag",
        "add_tag",
        "change_correspondent",
        "add_documenttype",
        "change_customfield",
        "add_user",
        "change_user",
        "add_document",
    ],
)
async def test_a_write_identity_holding_more_than_filing_refuses_to_start(
    writer_settings: Settings, fake: FakePaperless, extra: str
) -> None:
    add_filing_data(fake)
    fake.users[WRITER_TOKEN].permissions.append(extra)
    with pytest.raises(PermissionDrift):
        await prepare(writer_settings, WRITER_ENVIRON, transport=fake.transport())


# @spec DACC-ID-010
async def test_a_superuser_write_identity_refuses_to_start(
    writer_settings: Settings, fake: FakePaperless
) -> None:
    add_filing_data(fake)
    fake.users[WRITER_TOKEN].is_superuser = True
    with pytest.raises(PermissionDrift):
        await prepare(writer_settings, WRITER_ENVIRON, transport=fake.transport())


# @spec DACC-ID-010, DACC-ID-004
async def test_filing_permissions_are_allowed_to_write_and_not_to_read(
    writer_settings: Settings, fake: FakePaperless
) -> None:
    add_filing_data(fake)
    await prepare(writer_settings, WRITER_ENVIRON, transport=fake.transport())
    fake.users["tok-reader"] = User("claude-reader", permissions=list(WRITER_PERMISSIONS))
    with pytest.raises(PermissionDrift):
        await prepare(writer_settings, WRITER_ENVIRON, transport=fake.transport())


# @spec DACC-ID-006
async def test_write_identity_drift_found_while_serving_stops_the_server(
    writer_settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    from paperless_mcp.access import AccessValidator
    from paperless_mcp.server import build_app

    from .conftest import AUDIENCE, TEAM_DOMAIN

    add_filing_data(fake)
    writer_settings.permission_check_interval_seconds = 0.02
    runtime = await prepare(writer_settings, WRITER_ENVIRON, transport=fake.transport())
    drifted: list[bool] = []
    validator = AccessValidator(TEAM_DOMAIN, AUDIENCE, transport=access_keys.transport())
    app = build_app(
        runtime,
        validator=validator,
        transport=fake.transport(),
        on_drift=lambda: drifted.append(True),
    )
    async with http_client(app):
        fake.users[WRITER_TOKEN].permissions.append("delete_document")
        for _ in range(50):
            if drifted:
                break
            await asyncio.sleep(0.02)
    assert drifted == [True]


# @spec DACC-ID-008
@pytest.mark.parametrize(
    "remove", ["tag:inbox", "tag:claude-filed", "field:Extraction", "field:Extraction Retries"]
)
async def test_missing_filing_names_refuse_to_start_with_a_write_identity(
    writer_settings: Settings, fake: FakePaperless, remove: str
) -> None:
    add_filing_data(fake)
    kind, name = remove.split(":")
    if kind == "tag":
        fake.tags = {i: n for i, n in fake.tags.items() if n != name}
    else:
        fake.custom_fields = {i: f for i, f in fake.custom_fields.items() if f[0] != name}
    with pytest.raises(ConfigError):
        await prepare(writer_settings, WRITER_ENVIRON, transport=fake.transport())


# @spec DACC-ID-008
async def test_filing_names_are_not_required_without_a_write_identity(
    settings: Settings, fake: FakePaperless
) -> None:
    await prepare(settings, {"TOKEN_OWNER": "tok-reader"}, transport=fake.transport())


# @spec DACC-ID-008
async def test_a_missing_sealed_type_refuses_to_start(
    settings: Settings, fake: FakePaperless
) -> None:
    del fake.document_types[5]
    with pytest.raises(ConfigError):
        await prepare(settings, {"TOKEN_OWNER": "tok-reader"}, transport=fake.transport())


# -- tools -------------------------------------------------------------------------------


# @spec DACC-TOOL-012, DACC-TOOL-013, DACC-TOOL-014
async def test_the_write_endpoint_registers_the_read_and_write_tools(
    writer_settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    async with mcp_session(app, access_keys.token(), path=WRITE_PATH) as session:
        tools = {t.name for t in (await session.list_tools()).tools}
    assert tools == READ_TOOLS | WRITE_TOOLS


# @spec DACC-WR-021
async def test_no_write_tool_takes_a_tag(
    writer_settings: Settings, fake: FakePaperless, access_keys: AccessKeys
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    async with mcp_session(app, access_keys.token(), path=WRITE_PATH) as session:
        schemas = {t.name: t.input_schema for t in (await session.list_tools()).tools}
    assert set(schemas["file_document"]["properties"]) == {
        "id",
        "document_type",
        "correspondent",
        "note",
    }
    assert set(schemas["add_correspondent"]["properties"]) == {"name"}
    assert set(schemas["add_note"]["properties"]) == {"id", "text"}
    assert set(schemas["propose_changes"]["properties"]) == {"changes"}
    assert set(schemas["apply_changes"]["properties"]) == {"plan"}


# -- audit -------------------------------------------------------------------------------


async def write_calls(
    app: Starlette, access_keys: AccessKeys, calls: list[tuple[str, dict[str, Any]]]
) -> list[Any]:
    results = []
    async with mcp_session(app, access_keys.token(), path=WRITE_PATH) as session:
        for name, arguments in calls:
            results.append(await session.call_tool(name, arguments))
    return results


# @spec DACC-AUD-006, DACC-AUD-002
async def test_a_filing_audit_line_records_each_change_by_name_and_no_note_text(
    writer_settings: Settings,
    fake: FakePaperless,
    access_keys: AccessKeys,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    capsys.readouterr()
    await write_calls(
        app,
        access_keys,
        [("file_document", {"id": 20, "document_type": "EOB", "note": "NOTE-TEXT-SENTINEL"})],
    )
    out = capsys.readouterr().out
    assert "NOTE-TEXT-SENTINEL" not in out
    assert "Scan 20" not in out
    (line,) = audit_lines(out)
    assert line["tool"] == "file_document"
    assert line["paperless_user"] == "claude-writer"
    assert line["changes"] == [
        {"document_id": 20, "field": "document_type", "old": None, "new": "EOB"},
        {"document_id": 20, "field": "note"},
        {"document_id": 20, "field": "tags", "added": ["claude-filed"], "removed": ["inbox"]},
    ]


# @spec DACC-AUD-006
async def test_changes_applied_before_a_failure_are_audited(
    writer_settings: Settings,
    fake: FakePaperless,
    access_keys: AccessKeys,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    fake.fail_writes["modify_tags"] = 500
    capsys.readouterr()
    (result,) = await write_calls(
        app, access_keys, [("file_document", {"id": 20, "document_type": "EOB"})]
    )
    assert result.is_error
    (line,) = audit_lines(capsys.readouterr().out)
    assert line["ok"] is False
    assert line["error"] == "PartialWrite"
    assert line["changes"] == [
        {"document_id": 20, "field": "document_type", "old": None, "new": "EOB"}
    ]


# @spec DACC-AUD-007
async def test_a_refused_write_records_the_refusing_rule(
    writer_settings: Settings,
    fake: FakePaperless,
    access_keys: AccessKeys,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    capsys.readouterr()
    (result,) = await write_calls(app, access_keys, [("add_note", {"id": 26, "text": "x"})])
    assert result.is_error
    (line,) = audit_lines(capsys.readouterr().out)
    assert line["error"] == "WriteRefused"
    assert line["refused_by"] == "DACC-WR-001"


# @spec DACC-AUD-008
async def test_a_created_correspondent_is_audited_by_id_and_name(
    writer_settings: Settings,
    fake: FakePaperless,
    access_keys: AccessKeys,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    capsys.readouterr()
    (result,) = await write_calls(
        app, access_keys, [("add_correspondent", {"name": "Fannin Coop"})]
    )
    created = payload(result)
    (line,) = audit_lines(capsys.readouterr().out)
    assert line["created_correspondent"] == {"id": created["id"], "name": "Fannin Coop"}


def test_writer_permissions_are_view_plus_filing() -> None:
    assert set(WRITER_PERMISSIONS) - set(VIEW_PERMISSIONS) == {
        "change_document",
        "add_correspondent",
        "add_note",
    }


# @spec DACC-AUD-008, DACC-AUD-007
async def test_a_correspondent_created_owned_is_still_audited_as_created(
    writer_settings: Settings,
    fake: FakePaperless,
    access_keys: AccessKeys,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = await writer_app(writer_settings, fake, access_keys)
    fake.create_ignores_owner = True
    capsys.readouterr()
    (result,) = await write_calls(
        app, access_keys, [("add_correspondent", {"name": "Fannin Coop"})]
    )
    assert result.is_error
    (line,) = audit_lines(capsys.readouterr().out)
    assert line["refused_by"] == "DACC-WR-015"
    created = line["created_correspondent"]
    assert fake.correspondents[created["id"]] == "Fannin Coop"
