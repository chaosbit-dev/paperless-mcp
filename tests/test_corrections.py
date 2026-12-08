"""propose_changes and apply_changes: previewed corrections to `created` and field values."""

from __future__ import annotations

import re
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from paperless_mcp.errors import (
    InvalidArgument,
    PaperlessStatusError,
    PartialWrite,
    UnknownName,
    WriteRefused,
)
from paperless_mcp.paperless import PaperlessClient

from .conftest import (
    WRITE_PATH,
    WRITER_ENVIRON,
    WRITER_TOKEN,
    build,
    mcp_session,
    payload,
    with_writer,
)
from .test_server import audit_lines

if TYPE_CHECKING:
    from starlette.applications import Starlette

    from paperless_mcp.config import Settings
    from paperless_mcp.service import DocumentService

    from .conftest import AccessKeys
    from .fake_paperless import FakePaperless

TODAY = date(2026, 12, 8)
SENTINEL = "VALUE-SENTINEL-731"
# Ordinary documents the correction tools may name: 1 (full), 2, 3 and 26 (no fields).
PRIVATE, EXCLUDED, UNTYPED, SEALED, MISSING = 24, 25, 20, 27, 999


@pytest.fixture(autouse=True)
def _fixed_day(writer: DocumentService) -> None:
    writer._today = lambda: TODAY


def patches(fake: FakePaperless) -> list[Any]:
    return [r for r in fake.writes if r.method == "PATCH"]


async def plan_of(writer: DocumentService, *changes: dict[str, Any]) -> list[dict[str, Any]]:
    return list((await writer.propose_changes(list(changes)))["plan"])


# -- propose_changes ---------------------------------------------------------------------


# @spec DACC-TOOL-013
async def test_propose_returns_a_plan_and_a_diff_and_changes_nothing(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    result = await writer.propose_changes(
        [
            {"id": 26, "fields": {"Provider": "Dr. New"}},
            {
                "id": 1,
                "created": "2026-01-05",
                # The second value equals what is stored.
                "fields": {"Provider": "Dr. Alpha", "Date of Service": "2026-02-02"},
            },
        ]
    )
    assert writer_fake.writes == []
    assert [e["id"] for e in result["plan"]] == [26, 1]
    assert result["plan"][0] == {
        "id": 26,
        "expected_modified": writer_fake.document(26)["modified"],
        "fields": {"Provider": "Dr. New"},
    }
    # Every intended value the entry gave, whether or not it differs.
    assert result["plan"][1]["fields"] == {
        "Provider": "Dr. Alpha",
        "Date of Service": "2026-02-02",
    }
    assert result["plan"][1]["created"] == "2026-01-05"
    assert result["diff"] == [
        {"id": 26, "fields": {"Provider": {"stored": None, "intended": "Dr. New"}}},
        {
            "id": 1,
            "created": {"stored": "2026-01-10", "intended": "2026-01-05"},
            "fields": {"Date of Service": {"stored": "2026-01-05", "intended": "2026-02-02"}},
        },
    ]


# @spec DACC-TOOL-013, DACC-VAL-001
async def test_a_value_equal_to_the_stored_one_is_in_the_plan_and_not_the_diff(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    result = await writer.propose_changes(
        [
            {
                "id": 1,
                "created": "2026-01-10",
                "fields": {"Patient Responsibility": {"amount": "120.50", "currency": "USD"}},
            }
        ]
    )
    assert result["diff"] == []
    assert result["plan"][0]["created"] == "2026-01-10"
    assert "Patient Responsibility" in result["plan"][0]["fields"]


# @spec DACC-TOOL-013, DACC-WR-029
async def test_a_document_outside_the_inbox_and_one_inside_are_both_proposed(
    writer: DocumentService,
) -> None:
    result = await writer.propose_changes(
        [{"id": 26, "created": "2026-01-01"}, {"id": 21, "created": "2026-01-02"}]
    )
    assert [e["id"] for e in result["plan"]] == [26, 21]


# -- apply_changes -----------------------------------------------------------------------


# @spec DACC-TOOL-014, DACC-WR-022, DACC-WR-024, DACC-WR-014, DACC-WR-037
async def test_apply_sends_created_and_every_custom_field_value_as_stored(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    before = [dict(e) for e in writer_fake.document(1)["custom_fields"]]
    plan = await plan_of(
        writer, {"id": 1, "created": "2026-01-05", "fields": {"Date of Service": "2026-02-02"}}
    )
    result = await writer.apply_changes(plan)
    assert result == {
        "documents": [
            {"id": 1, "fields_changed": ["created", "Date of Service"], "note_added": True}
        ]
    }
    (patch,) = patches(writer_fake)
    assert patch.path == "/api/documents/1/"
    assert set(patch.body) == {"created", "custom_fields"}
    assert patch.body["created"] == "2026-01-05"
    # Every held value, the extractor's bookkeeping included, goes back exactly as stored.
    expected = [{**e, "value": "2026-02-02"} if e["field"] == 19 else e for e in before]
    assert patch.body["custom_fields"] == expected
    assert writer_fake.document(1)["custom_fields"] == expected
    assert writer_fake.document(1)["created"] == "2026-01-05"


# @spec DACC-WR-014
async def test_apply_sends_only_patches_and_one_note(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await writer.apply_changes(await plan_of(writer, {"id": 1, "created": "2026-01-05"}))
    assert [(r.method, r.path) for r in writer_fake.writes] == [
        ("PATCH", "/api/documents/1/"),
        ("POST", "/api/documents/1/notes/"),
    ]
    assert set(writer_fake.writes[0].body) == {"created"}
    for request in writer_fake.writes:
        assert "content" not in repr(request.body)


# @spec DACC-WR-039
async def test_a_field_the_document_lacks_is_added_with_its_value_in_one_request(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await writer.apply_changes(
        await plan_of(writer, {"id": 26, "fields": {"Provider": "Dr. New"}})
    )
    (patch,) = patches(writer_fake)
    assert patch.body == {"custom_fields": [{"field": 18, "value": "Dr. New"}]}
    assert writer_fake.document(26)["custom_fields"] == [{"field": 18, "value": "Dr. New"}]


# @spec DACC-WR-024, DACC-VAL-001
async def test_monetary_and_select_values_are_written_as_paperless_stores_them(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.custom_fields[30] = ("Status", "select")
    writer_fake.field_extra[30] = {
        "select_options": [{"id": "a1", "label": "Paid"}, {"id": "b2", "label": "Denied"}]
    }
    writer_fake.document(1)["custom_fields"].append({"field": 30, "value": "a1"})
    plan = await plan_of(
        writer,
        {
            "id": 1,
            "fields": {
                "Patient Responsibility": {"amount": "130.00", "currency": "USD"},
                "Status": "Denied",
            },
        },
    )
    await writer.apply_changes(plan)
    held = {e["field"]: e["value"] for e in writer_fake.document(1)["custom_fields"]}
    assert held[17] == "USD130.00"
    assert held[30] == "b2"
    assert held[18] == "Dr. Alpha"


# @spec DACC-WR-037
async def test_a_document_that_already_holds_every_value_is_not_written_or_noted(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(
        writer, {"id": 1, "created": "2026-01-10", "fields": {"Provider": "Dr. Alpha"}}
    )
    result = await writer.apply_changes(plan)
    assert result == {"documents": [{"id": 1, "fields_changed": [], "note_added": False}]}
    assert writer_fake.writes == []


# @spec DACC-WR-032
async def test_documents_are_written_one_at_a_time_in_plan_order(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(
        writer, {"id": 26, "created": "2026-01-01"}, {"id": 1, "created": "2026-01-02"}
    )
    writer_fake.requests.clear()
    await writer.apply_changes(plan)
    sequence = [
        (r.method, r.path)
        for r in writer_fake.requests
        if r.method != "GET" or r.path.startswith("/api/documents/")
    ]
    reads = ("GET", "/api/documents/{}/")
    # Both are read and checked first; then each is read again, written and noted in turn.
    assert sequence == [
        (reads[0], reads[1].format(26)),
        (reads[0], reads[1].format(1)),
        (reads[0], reads[1].format(26)),
        ("PATCH", "/api/documents/26/"),
        ("POST", "/api/documents/26/notes/"),
        (reads[0], reads[1].format(1)),
        ("PATCH", "/api/documents/1/"),
        ("POST", "/api/documents/1/notes/"),
    ]


# @spec DACC-WR-021
async def test_no_tag_is_changed(writer: DocumentService, writer_fake: FakePaperless) -> None:
    tags = list(writer_fake.document(21)["tags"])
    await writer.apply_changes(await plan_of(writer, {"id": 21, "created": "2026-01-02"}))
    assert writer_fake.document(21)["tags"] == tags
    assert all("tags" not in repr(r.body) for r in writer_fake.writes)


# -- stale and moving documents ----------------------------------------------------------


# @spec DACC-WR-023, DACC-WR-031, DACC-WR-035
async def test_a_stale_modified_refuses_the_whole_call_before_any_write(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(
        writer, {"id": 26, "created": "2026-01-01"}, {"id": 1, "created": "2026-01-02"}
    )
    stale = plan[1]["expected_modified"]
    writer_fake.touch(1)
    with pytest.raises(WriteRefused) as caught:
        await writer.apply_changes(plan)
    assert caught.value.rule == "DACC-WR-023"
    assert "Entry 2 (document 1)" in str(caught.value)
    assert stale not in str(caught.value)
    assert writer_fake.document(1)["modified"] not in str(caught.value)
    assert writer_fake.writes == []


# @spec DACC-WR-040, DACC-WR-025
async def test_a_document_that_moves_after_the_check_stops_the_call(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(
        writer,
        {"id": 1, "created": "2026-01-02"},
        {"id": 26, "created": "2026-01-01"},
        {"id": 2, "created": "2026-01-03"},
    )

    def move(doc_id: int, reads: int) -> None:
        # Read 1 was the proposal, read 2 the check; the change lands before the third.
        if doc_id == 26 and reads == 2:
            writer_fake.touch(26)

    writer_fake.after_detail_read = move
    with pytest.raises(PartialWrite) as caught:
        await writer.apply_changes(plan)
    message = str(caught.value)
    assert "changed after the check" in message
    assert "Entry 2 (document 26)" in message
    assert "Changed: 1." in message
    assert "Not changed: 2." in message
    assert writer_fake.document(1)["created"] == "2026-01-02"
    assert writer_fake.document(26)["created"] == "2026-11-07"
    assert [r.path for r in patches(writer_fake)] == ["/api/documents/1/"]


# -- refusals ----------------------------------------------------------------------------


REFUSED = [
    (PRIVATE, "DACC-WR-004"),
    (EXCLUDED, "DACC-WR-005"),
    (8, "DACC-WR-005"),  # excluded and private: the not-found error first
    (MISSING, "DACC-WR-005"),
    (UNTYPED, "DACC-WR-033"),
    (SEALED, "DACC-WR-033"),
]


# @spec DACC-WR-028, DACC-WR-031, DACC-WR-033, DACC-WR-035, DACC-WR-036, DACC-WR-004
@pytest.mark.parametrize(("doc_id", "rule"), REFUSED)
@pytest.mark.parametrize("tool", ["propose_changes", "apply_changes"])
async def test_a_refused_document_refuses_the_whole_call(
    writer: DocumentService, writer_fake: FakePaperless, tool: str, doc_id: int, rule: str
) -> None:
    good = await plan_of(writer, {"id": 1, "created": "2026-01-02"})
    bad = {"id": doc_id, "created": "2026-05-05", "fields": {"Provider": SENTINEL}}
    if tool == "propose_changes":
        call = writer.propose_changes([{"id": 1, "created": "2026-01-02"}, bad])
    else:
        call = writer.apply_changes([*good, {**bad, "expected_modified": "whatever"}])
    with pytest.raises(WriteRefused) as caught:
        await call
    assert caught.value.rule == rule
    message = str(caught.value)
    assert f"Entry 2 (document {doc_id})" in message
    assert rule in message
    assert SENTINEL not in message
    assert writer_fake.writes == []


# @spec DACC-WR-005, DACC-WR-035
async def test_an_excluded_document_is_refused_exactly_as_a_missing_one(
    writer: DocumentService,
) -> None:
    messages = []
    for doc_id in (EXCLUDED, MISSING):
        with pytest.raises(WriteRefused) as caught:
            await writer.propose_changes([{"id": doc_id, "created": "2026-01-01"}])
        messages.append((caught.value.rule, str(caught.value).replace(str(doc_id), "N")))
    assert messages[0] == messages[1]


# @spec DACC-WR-031
async def test_the_first_refused_entry_in_the_order_given_is_the_one_named(
    writer: DocumentService,
) -> None:
    with pytest.raises(WriteRefused) as caught:
        await writer.propose_changes(
            [
                {"id": 1, "created": "2026-01-01"},
                {"id": PRIVATE, "created": "2026-01-01"},
                {"id": MISSING, "created": "2026-01-01"},
            ]
        )
    assert "Entry 2" in str(caught.value)
    assert caught.value.rule == "DACC-WR-004"


# @spec DACC-WR-036, DACC-WR-033
async def test_a_refused_untyped_document_is_refused_even_for_created_alone(
    writer: DocumentService,
) -> None:
    with pytest.raises(WriteRefused) as caught:
        await writer.propose_changes([{"id": UNTYPED, "created": "2026-01-01"}])
    assert caught.value.rule == "DACC-WR-033"


# @spec DACC-WR-041
async def test_a_failed_read_returns_the_ordinary_error_and_no_plan(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.fail_detail_reads = (500, 1)
    with pytest.raises(PaperlessStatusError):
        await writer.propose_changes([{"id": 1, "created": "2026-01-01"}])
    assert writer_fake.writes == []


# @spec DACC-WR-041
async def test_a_failed_read_before_the_first_write_changes_nothing(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(
        writer, {"id": 26, "created": "2026-01-01"}, {"id": 1, "created": "2026-01-02"}
    )
    writer_fake.fail_detail_reads = (500, writer_fake._detail_reads[1] + 1)
    with pytest.raises(PaperlessStatusError):
        await writer.apply_changes(plan)
    assert writer_fake.writes == []


# -- argument errors: no document is read ------------------------------------------------

ENTRY = {"id": 1, "created": "2026-01-02"}
BAD_ENTRIES: list[tuple[str, list[Any]]] = [
    ("empty", []),
    ("not a list", {"id": 1}),  # type: ignore[list-item]
    ("too many", [{"id": i, "created": "2026-01-02"} for i in range(1, 102)]),
    ("repeated", [ENTRY, {"id": 2, "created": "2026-01-02"}, ENTRY]),
    ("not an object", [ENTRY, "1"]),
    ("extra key", [{**ENTRY, "title": "x"}]),
    ("no id", [{"created": "2026-01-02"}]),
    ("bool id", [{"id": True, "created": "2026-01-02"}]),
    ("nothing to change", [{"id": 1}]),
    ("created not a date", [{"id": 1, "created": "2026-13-45"}]),
    ("created not text", [{"id": 1, "created": 20260102}]),
    ("created with a time", [{"id": 1, "created": "2026-01-02T10:00:00"}]),
    ("fields not an object", [{"id": 1, "fields": ["Provider"]}]),
    ("fields empty", [{"id": 1, "fields": {}}]),
    ("Extraction", [{"id": 1, "fields": {"Extraction": "x"}}]),
    ("Extraction Retries", [{"id": 1, "fields": {" extraction retries ": 0}}]),
    ("null value", [{"id": 1, "fields": {"Provider": None}}]),
    ("long string", [{"id": 1, "fields": {"Provider": "x" * 501}}]),
    ("string over Paperless's 128", [{"id": 1, "fields": {"Provider": "x" * 129}}]),
    ("integer over int32", [{"id": 1, "fields": {"Page Count": 2**31}}]),
    ("integer under int32", [{"id": 1, "fields": {"Page Count": -(2**31) - 1}}]),
    ("string in an integer field", [{"id": 1, "fields": {"Page Count": "3"}}]),
    ("bool in an integer field", [{"id": 1, "fields": {"Page Count": True}}]),
    ("bad date value", [{"id": 1, "fields": {"Date of Service": "02/02/2026"}}]),
    ("monetary as text", [{"id": 1, "fields": {"Patient Responsibility": "USD1.00"}}]),
    (
        "monetary amount short",
        [{"id": 1, "fields": {"Patient Responsibility": {"amount": "1", "currency": "USD"}}}],
    ),
    (
        "monetary currency lower",
        [{"id": 1, "fields": {"Patient Responsibility": {"amount": "1.00", "currency": "usd"}}}],
    ),
    ("same field twice", [{"id": 1, "fields": {"Provider": "a", "provider": "b"}}]),
    ("unknown field", [{"id": 1, "fields": {"No Such Field": "a"}}]),
]


# @spec DACC-WR-027, DACC-WR-030, DACC-WR-034, DACC-WR-038
@pytest.mark.parametrize(("label", "changes"), BAD_ENTRIES, ids=[b[0] for b in BAD_ENTRIES])
async def test_a_malformed_call_is_an_argument_error_with_no_document_read(
    writer: DocumentService, writer_fake: FakePaperless, label: str, changes: Any
) -> None:
    with pytest.raises((InvalidArgument, UnknownName)):
        await writer.propose_changes(changes)
    assert writer_fake.document_requests == []
    assert writer_fake.writes == []


# @spec DACC-WR-027, DACC-WR-030, DACC-WR-034, DACC-WR-038
@pytest.mark.parametrize(("label", "changes"), BAD_ENTRIES, ids=[b[0] for b in BAD_ENTRIES])
async def test_a_malformed_plan_is_an_argument_error_with_no_document_read(
    writer: DocumentService, writer_fake: FakePaperless, label: str, changes: Any
) -> None:
    plan = (
        [{**e, "expected_modified": "m"} if isinstance(e, dict) else e for e in changes]
        if isinstance(changes, list)
        else changes
    )
    with pytest.raises((InvalidArgument, UnknownName)):
        await writer.apply_changes(plan)
    assert writer_fake.document_requests == []
    assert writer_fake.writes == []


# @spec DACC-WR-030
@pytest.mark.parametrize(
    "entry",
    [
        {"id": 1, "created": "2026-01-02"},
        {"id": 1, "created": "2026-01-02", "expected_modified": ""},
        {"id": 1, "created": "2026-01-02", "expected_modified": 5},
        {"id": 1, "created": "2026-01-02", "expected_modified": "m", "note": "x"},
    ],
)
async def test_an_entry_of_a_plan_needs_its_expected_modified_and_no_other_key(
    writer: DocumentService, writer_fake: FakePaperless, entry: dict[str, Any]
) -> None:
    with pytest.raises(InvalidArgument) as caught:
        await writer.apply_changes([entry])
    assert "Entry 1" in str(caught.value)
    assert writer_fake.document_requests == []


# @spec DACC-WR-035, DACC-WR-038
async def test_an_argument_error_names_the_entry_and_never_the_value(
    writer: DocumentService,
) -> None:
    with pytest.raises(InvalidArgument) as caught:
        await writer.propose_changes([ENTRY, {"id": 2, "fields": {"Page Count": SENTINEL}}])
    assert "Entry 2" in str(caught.value)
    assert SENTINEL not in str(caught.value)


# -- the fake holds the request shape ----------------------------------------------------


# @spec DACC-WR-024, DACC-WR-014
@pytest.mark.parametrize(
    "body",
    [
        {"title": "x"},
        {"created": "2026-01-02", "content": "x"},
        {"custom_fields": {"18": "x"}},
        {"custom_fields": [{"field": 18, "value": "x", "extra": 1}]},
        {"custom_fields": [{"field": 18}]},
        {"custom_fields": [{"field": 18, "value": "a"}, {"field": 18, "value": "b"}]},
        {"custom_fields": [{"field": 999, "value": "a"}]},
        {"created": "02/01/2026"},
        {},
    ],
)
async def test_an_unknown_patch_shape_fails_in_the_fake(
    writer_fake: FakePaperless, body: dict[str, Any]
) -> None:
    client = PaperlessClient(
        "http://paperless.test", WRITER_TOKEN, transport=writer_fake.transport()
    )
    with pytest.raises(AssertionError):
        await client.patch("/api/documents/1/", body)
    await client.aclose()


# @spec DACC-WR-024
async def test_the_fake_drops_a_value_a_patch_leaves_out(
    writer_fake: FakePaperless,
) -> None:
    client = PaperlessClient(
        "http://paperless.test", WRITER_TOKEN, transport=writer_fake.transport()
    )
    await client.patch("/api/documents/1/", {"custom_fields": [{"field": 18, "value": "x"}]})
    assert writer_fake.document(1)["custom_fields"] == [{"field": 18, "value": "x"}]
    await client.aclose()


# -- the note ----------------------------------------------------------------------------


def writer_notes(fake: FakePaperless, doc_id: int) -> list[str]:
    return [
        n["note"]
        for n in fake.document(doc_id)["notes"]
        if n["user"]["username"] == "claude-writer"
    ]


# @spec DACC-WR-026, DACC-AUD-002
async def test_the_note_names_fields_in_plan_order_and_the_date_and_no_value(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(
        writer,
        {
            "id": 1,
            "created": "2026-01-05",
            "fields": {
                "Provider": SENTINEL,
                "Claim Number": "C-1",
                "Date of Service": "2026-02-02",
            },
        },
    )
    await writer.apply_changes(plan)
    # Claim Number already holds C-1, so it is not named.
    assert writer_notes(writer_fake, 1) == [
        "Corrected by claude-writer on 2026-12-08 (UTC): created, Provider, Date of Service"
    ]


# @spec DACC-WR-026
async def test_a_long_note_ends_with_and_n_more_in_place_of_the_names_that_do_not_fit(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    names = [f"Field {i:02d} " + "n" * 50 for i in range(20)]
    for i, name in enumerate(names):
        writer_fake.custom_fields[100 + i] = (name, "string")
    plan = await plan_of(writer, {"id": 26, "fields": {name: "v" for name in names}})
    result = await writer.apply_changes(plan)
    (text,) = writer_notes(writer_fake, 26)
    assert len(text) <= 500
    match = re.search(r"(, )?and (\d+) more$", text)
    assert match is not None
    more = int(match[2])
    shown = len(names) - more
    assert 0 < shown < len(names)
    head = "Corrected by claude-writer on 2026-12-08 (UTC): "
    assert text == head + ", ".join(names[:shown]) + f" and {more} more"
    # One more name would not have fitted.
    longer = head + ", ".join(names[: shown + 1]) + f" and {more - 1} more"
    assert len(longer) > 500
    assert result["documents"][0]["fields_changed"] == names


# @spec DACC-WR-026
async def test_an_identical_note_by_claude_writer_is_not_added_again(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    text = "Corrected by claude-writer on 2026-12-08 (UTC): created"
    writer_fake.document(26)["notes"].append(
        {
            "id": 1,
            "note": text,
            "created": "2026-12-08T00:00:00Z",
            "user": {"id": 8, "username": "claude-writer"},
        }
    )
    result = await writer.apply_changes(await plan_of(writer, {"id": 26, "created": "2026-01-01"}))
    assert result["documents"] == [{"id": 26, "fields_changed": ["created"], "note_added": False}]
    assert [r.method for r in writer_fake.writes] == ["PATCH"]


# @spec DACC-WR-026
async def test_the_same_text_from_another_author_does_not_stand_in_for_the_note(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    text = "Corrected by claude-writer on 2026-12-08 (UTC): created"
    writer_fake.document(26)["notes"].append(
        {
            "id": 1,
            "note": text,
            "created": "2026-12-08T00:00:00Z",
            "user": {"id": 5, "username": "someone"},
        }
    )
    result = await writer.apply_changes(await plan_of(writer, {"id": 26, "created": "2026-01-01"}))
    assert result["documents"][0]["note_added"] is True
    assert writer_notes(writer_fake, 26) == [text]


# -- a failed request --------------------------------------------------------------------


# @spec DACC-WR-025
async def test_a_failed_patch_stops_the_call_and_states_what_was_and_was_not_changed(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(
        writer,
        {"id": 1, "created": "2026-01-02"},
        {"id": 26, "fields": {"Provider": SENTINEL}},
        {"id": 2, "created": "2026-01-03"},
    )
    writer_fake.fail_writes["patch:26"] = 500
    with pytest.raises(PartialWrite) as caught:
        await writer.apply_changes(plan)
    message = str(caught.value)
    assert "Entry 2 (document 26)" in message
    assert "Changed: 1." in message
    assert "Not changed: 2." in message
    assert "fields applied: none; note: not added" in message
    assert SENTINEL not in message
    assert caught.value.applied == [{"document_id": 1, "fields": ["created"], "note": True}]
    assert [r.path for r in patches(writer_fake)] == ["/api/documents/1/", "/api/documents/26/"]
    assert writer_fake.document(2)["created"] == "2026-02-10"


# @spec DACC-WR-025
async def test_a_patch_that_applied_before_timing_out_is_reported_as_applied(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(writer, {"id": 26, "created": "2026-01-01", "fields": {"Provider": "P"}})
    writer_fake.fail_writes["patch"] = "applied-timeout"
    with pytest.raises(PartialWrite) as caught:
        await writer.apply_changes(plan)
    assert "fields applied: created, Provider; note: not added" in str(caught.value)
    assert caught.value.applied == [
        {"document_id": 26, "fields": ["created", "Provider"], "note": False}
    ]


# @spec DACC-WR-025
async def test_a_failed_note_after_the_patch_says_the_fields_were_applied(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(writer, {"id": 26, "created": "2026-01-01"})
    writer_fake.fail_writes["notes"] = 500
    with pytest.raises(PartialWrite) as caught:
        await writer.apply_changes(plan)
    assert "fields applied: created; note: not added" in str(caught.value)
    assert caught.value.applied == [{"document_id": 26, "fields": ["created"], "note": False}]


# @spec DACC-WR-025
async def test_a_failed_document_that_cannot_be_read_again_is_said_so(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(writer, {"id": 26, "created": "2026-01-01"})
    writer_fake.fail_writes["patch"] = 500
    # Read 1 proposed, 2 checked, 3 just before the write; the 4th is the read after.
    writer_fake.fail_detail_reads = (500, writer_fake._detail_reads[26] + 3)
    with pytest.raises(PartialWrite) as caught:
        await writer.apply_changes(plan)
    assert "could not be read again" in str(caught.value)
    assert caught.value.applied == []


# -- the audit ---------------------------------------------------------------------------


@pytest.fixture
def writer_settings(settings: Settings) -> Settings:
    return with_writer(settings)


async def app_for(settings: Settings, fake: FakePaperless, access_keys: AccessKeys) -> Starlette:
    return await build(settings, fake, access_keys, WRITER_ENVIRON)


async def run_calls(
    app: Starlette, access_keys: AccessKeys, calls: list[tuple[str, dict[str, Any]]]
) -> list[Any]:
    results = []
    async with mcp_session(app, access_keys.token(), path=WRITE_PATH) as session:
        for name, arguments in calls:
            results.append(await session.call_tool(name, arguments))
    return results


# @spec DACC-AUD-009, DACC-AUD-002, DACC-TOOL-013, DACC-TOOL-014
async def test_apply_is_audited_by_field_name_and_never_by_value(
    writer_settings: Settings,
    writer_fake: FakePaperless,
    access_keys: AccessKeys,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = await app_for(writer_settings, writer_fake, access_keys)
    async with mcp_session(app, access_keys.token(), path=WRITE_PATH) as session:
        proposed = await session.call_tool(
            "propose_changes",
            {
                "changes": [
                    {"id": 26, "created": "2026-01-01", "fields": {"Provider": SENTINEL}},
                    {"id": 1, "fields": {"Provider": "Dr. Alpha"}},
                ]
            },
        )
        plan = payload(proposed)["plan"]
        capsys.readouterr()
        applied = await session.call_tool("apply_changes", {"plan": plan})
    assert not applied.is_error, applied.content
    out = capsys.readouterr().out
    assert SENTINEL not in out
    assert "Scan" not in out
    (line,) = audit_lines(out)
    assert line["tool"] == "apply_changes"
    assert line["paperless_user"] == "claude-writer"
    assert line["ok"] is True
    assert line["document_ids"] == [26]
    assert line["changes"] == [
        {"document_id": 26, "fields": ["created", "Provider"], "note": True}
    ]


# @spec DACC-AUD-009, DACC-AUD-002
async def test_changes_made_before_a_stop_are_audited(
    writer_settings: Settings,
    writer_fake: FakePaperless,
    access_keys: AccessKeys,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = await app_for(writer_settings, writer_fake, access_keys)
    async with mcp_session(app, access_keys.token(), path=WRITE_PATH) as session:
        proposed = await session.call_tool(
            "propose_changes",
            {
                "changes": [
                    {"id": 1, "created": "2026-01-02"},
                    {"id": 26, "fields": {"Provider": SENTINEL}},
                ]
            },
        )
        plan = payload(proposed)["plan"]
        writer_fake.fail_writes["patch:26"] = 500
        capsys.readouterr()
        applied = await session.call_tool("apply_changes", {"plan": plan})
    assert applied.is_error
    out = capsys.readouterr().out
    assert SENTINEL not in out
    (line,) = audit_lines(out)
    assert line["error"] == "PartialWrite"
    assert line["changes"] == [{"document_id": 1, "fields": ["created"], "note": True}]


# @spec DACC-AUD-010, DACC-AUD-007
@pytest.mark.parametrize(
    ("tool", "arguments", "rule"),
    [
        (
            "propose_changes",
            {"changes": [{"id": PRIVATE, "created": "2026-01-01"}]},
            "DACC-WR-004",
        ),
        ("propose_changes", {"changes": [{"id": SEALED, "created": "2026-01-01"}]}, "DACC-WR-033"),
        (
            "propose_changes",
            {"changes": [{"id": MISSING, "created": "2026-01-01"}]},
            "DACC-WR-005",
        ),
        (
            "apply_changes",
            {"plan": [{"id": 1, "created": "2026-01-01", "expected_modified": "stale"}]},
            "DACC-WR-023",
        ),
    ],
)
async def test_a_refused_call_records_the_refusing_rule(
    writer_settings: Settings,
    writer_fake: FakePaperless,
    access_keys: AccessKeys,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    arguments: dict[str, Any],
    rule: str,
) -> None:
    app = await app_for(writer_settings, writer_fake, access_keys)
    capsys.readouterr()
    (result,) = await run_calls(app, access_keys, [(tool, arguments)])
    assert result.is_error
    (line,) = audit_lines(capsys.readouterr().out)
    assert line["tool"] == tool
    assert line["error"] == "WriteRefused"
    assert line["refused_by"] == rule
    assert line["ok"] is False


# -- review round 1 ----------------------------------------------------------------------


# @spec DACC-WR-014, DACC-WR-028, DACC-WR-033, DACC-WR-038
async def test_a_document_link_field_is_never_written(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    # Paperless writes the reverse link onto each linked document, so a plan could change
    # documents the call never checked (private, excluded, sealed or untyped ones).
    writer_fake.custom_fields[40] = ("Related", "documentlink")
    with pytest.raises(InvalidArgument) as caught:
        await writer.propose_changes([{"id": 1, "fields": {"Related": [PRIVATE]}}])
    assert "Entry 1" in str(caught.value)
    assert writer_fake.document_requests == []


# @spec DACC-WR-041, DACC-WR-028
async def test_a_first_document_that_vanishes_before_its_write_is_a_missing_id(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(writer, {"id": 26, "created": "2026-01-01"})

    def vanish(doc_id: int, reads: int) -> None:
        # Read 1 was the proposal and read 2 the check; the next is before the write.
        if doc_id == 26 and reads == 2:
            writer_fake.documents.remove(writer_fake.document(26))

    writer_fake.after_detail_read = vanish
    with pytest.raises(WriteRefused) as caught:
        await writer.apply_changes(plan)
    assert caught.value.rule == "DACC-WR-005"
    assert "Entry 1 (document 26)" in str(caught.value)
    assert writer_fake.writes == []


# @spec DACC-WR-041
async def test_a_failed_read_of_the_first_document_before_its_write_is_the_plain_error(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(writer, {"id": 26, "created": "2026-01-01"})
    writer_fake.fail_detail_reads = (500, writer_fake._detail_reads[26] + 2)
    with pytest.raises(PaperlessStatusError):
        await writer.apply_changes(plan)
    assert writer_fake.writes == []


# @spec DACC-WR-025, DACC-WR-035, DACC-AUD-002
async def test_a_rejected_patch_error_carries_no_value(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(writer, {"id": 26, "fields": {"Provider": SENTINEL}})
    writer_fake.fail_writes["patch"] = 400
    with pytest.raises(PartialWrite) as caught:
        await writer.apply_changes(plan)
    assert "HTTP 400" in str(caught.value)
    assert SENTINEL not in str(caught.value)


# @spec DACC-WR-025
async def test_nothing_is_claimed_applied_when_the_failed_document_cannot_be_read_again(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(writer, {"id": 26, "created": "2026-01-01"})
    # The PATCH lands, the note fails, and the read after it fails too.
    writer_fake.fail_writes["notes"] = 500
    writer_fake.fail_detail_reads = (500, writer_fake._detail_reads[26] + 3)
    with pytest.raises(PartialWrite) as caught:
        await writer.apply_changes(plan)
    assert "could not be read again" in str(caught.value)
    assert caught.value.applied == []


# -- review round 2 ----------------------------------------------------------------------


# @spec DACC-TOOL-014, DACC-WR-014
async def test_the_patch_fields_parameter_lists_exactly_the_written_keys_so_the_write_lands(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    # Paperless 3.4.2 trims the PATCH's input by `fields` as well as its answer, so
    # `fields=id` made every apply a silent no-op that still moved `modified`.
    plan = await plan_of(writer, {"id": 26, "created": "2026-01-01", "fields": {"Provider": "P"}})
    await writer.apply_changes(plan)
    (patch,) = patches(writer_fake)
    assert patch.params == {"fields": "created,custom_fields"}
    assert patch.params["fields"].split(",") == list(patch.body)
    assert writer_fake.document(26)["created"] == "2026-01-01"
    assert writer_fake.document(26)["custom_fields"] == [{"field": 18, "value": "P"}]


# @spec DACC-WR-025, DACC-WR-035, DACC-AUD-002
async def test_an_error_body_that_echoes_the_value_never_reaches_the_message_or_the_audit(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(writer, {"id": 26, "fields": {"Provider": SENTINEL}})
    writer_fake.fail_writes["patch"] = 400
    writer_fake.error_body = {"custom_fields": [f"Invalid value {SENTINEL}"]}
    with pytest.raises(PartialWrite) as caught:
        await writer.apply_changes(plan)
    assert SENTINEL not in str(caught.value)
    assert SENTINEL not in repr(caught.value.applied)


# -- operator finish ---------------------------------------------------------------------


# @spec DACC-WR-024
async def test_the_fake_writes_nothing_a_fields_parameter_leaves_out_but_moves_modified(
    writer_fake: FakePaperless,
) -> None:
    client = PaperlessClient(
        "http://paperless.test", WRITER_TOKEN, transport=writer_fake.transport()
    )
    before = writer_fake.document(26)
    created, modified = before["created"], before["modified"]
    await client.patch("/api/documents/26/", {"created": "2026-01-01"}, {"fields": "id"})
    assert writer_fake.document(26)["created"] == created
    assert writer_fake.document(26)["modified"] != modified
    await client.aclose()


# @spec DACC-WR-038, DACC-VAL-001
async def test_values_at_paperless_limits_are_written(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(
        writer, {"id": 26, "fields": {"Provider": "x" * 128, "Page Count": 2**31 - 1}}
    )
    await writer.apply_changes(plan)
    assert writer_fake.document(26)["custom_fields"] == [
        {"field": 18, "value": "x" * 128},
        {"field": 20, "value": 2**31 - 1},
    ]


def _link(fake: FakePaperless, doc_id: int, value: Any) -> None:
    fake.custom_fields[40] = ("Related Documents", "documentlink")
    fake.document(doc_id)["custom_fields"].append({"field": 40, "value": value})


# @spec DACC-WR-033, DACC-WR-024, DACC-WR-031, DACC-WR-035
@pytest.mark.parametrize("tool", ["propose_changes", "apply_changes"])
async def test_a_document_holding_a_document_link_refuses_the_whole_call(
    writer: DocumentService, writer_fake: FakePaperless, tool: str
) -> None:
    # Re-sending a held link (DACC-WR-024) makes Paperless write it back onto every linked
    # document, moving their `modified`: documents the call never checked, even private ones.
    plan = await plan_of(
        writer, {"id": 1, "created": "2026-01-02"}, {"id": 2, "created": "2026-01-02"}
    )
    _link(writer_fake, 2, [PRIVATE])
    linked = writer_fake.document(PRIVATE)["modified"]
    if tool == "propose_changes":
        call = writer.propose_changes(
            [{"id": 1, "created": "2026-01-02"}, {"id": 2, "created": "2026-01-02"}]
        )
    else:
        call = writer.apply_changes(plan)
    with pytest.raises(WriteRefused) as caught:
        await call
    assert caught.value.rule == "DACC-WR-033"
    message = str(caught.value)
    assert "Entry 2 (document 2)" in message
    assert "document link" in message
    assert str(PRIVATE) not in message
    assert writer_fake.writes == []
    assert writer_fake.document(PRIVATE)["modified"] == linked


# @spec DACC-WR-033, DACC-WR-024
@pytest.mark.parametrize("empty", [None, []])
async def test_an_empty_document_link_is_not_refused_and_is_re_sent_as_stored(
    writer: DocumentService, writer_fake: FakePaperless, empty: Any
) -> None:
    _link(writer_fake, 26, empty)
    await writer.apply_changes(await plan_of(writer, {"id": 26, "fields": {"Provider": "P"}}))
    (patch,) = patches(writer_fake)
    assert patch.body["custom_fields"] == [
        {"field": 40, "value": empty},
        {"field": 18, "value": "P"},
    ]


# -- operator finish, round 2 ------------------------------------------------------------


# @spec DACC-TOOL-014, DACC-WR-014
async def test_a_fields_only_patch_trims_to_the_one_key_it_writes(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    plan = await plan_of(writer, {"id": 26, "fields": {"Provider": "P"}})
    await writer.apply_changes(plan)
    (patch,) = patches(writer_fake)
    assert patch.params == {"fields": "custom_fields"}
    assert list(patch.body) == ["custom_fields"]
    assert writer_fake.document(26)["custom_fields"] == [{"field": 18, "value": "P"}]


# @spec DACC-WR-024
async def test_the_patch_answer_carries_the_written_fields_and_never_content(
    writer_fake: FakePaperless,
) -> None:
    client = PaperlessClient(
        "http://paperless.test", WRITER_TOKEN, transport=writer_fake.transport()
    )
    answer = await client.patch(
        "/api/documents/26/",
        {"created": "2026-01-01", "custom_fields": [{"field": 18, "value": "P"}]},
        {"fields": "created,custom_fields"},
    )
    assert set(answer) == {"created", "custom_fields"}
    assert "content" not in answer
    assert writer_fake.document(26)["created"] == "2026-01-01"
    assert writer_fake.document(26)["custom_fields"] == [{"field": 18, "value": "P"}]
    await client.aclose()
