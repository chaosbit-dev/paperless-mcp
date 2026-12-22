"""The write tools and the rules that narrow `claude-writer` to filing."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from paperless_mcp.errors import (
    DocumentNotFound,
    InvalidArgument,
    PaperlessStatusError,
    PartialWrite,
    UnknownName,
    WriteRefused,
)

from .conftest import CLAUDE_FILED, CREDIT_REPORT, INBOX

if TYPE_CHECKING:
    from paperless_mcp.service import DocumentService

    from .fake_paperless import FakePaperless

FILING_METHODS = {"set_document_type", "set_correspondent", "modify_tags"}


def methods(fake: FakePaperless) -> list[str]:
    """The bulk-edit methods the server sent, in order."""
    return [r.body["method"] for r in fake.writes if r.path == "/api/documents/bulk_edit/"]


def notes_by(fake: FakePaperless, doc_id: int, username: str) -> list[str]:
    return [n["note"] for n in fake.document(doc_id)["notes"] if n["user"]["username"] == username]


async def refused(call: Any, rule: str) -> WriteRefused:
    with pytest.raises(WriteRefused) as caught:
        await call
    assert caught.value.rule == rule
    return caught.value


# -- filing ------------------------------------------------------------------------------


# @spec DACC-WR-008, DACC-WR-017
async def test_file_document_types_files_and_swaps_inbox_for_claude_filed(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    result = await writer.file_document(
        20, document_type="EOB", correspondent="Acme Health", note="Looks like an EOB."
    )
    doc = writer_fake.document(20)
    assert doc["document_type"] == 1
    assert doc["correspondent"] == 1
    assert doc["tags"] == [CLAUDE_FILED]
    assert notes_by(writer_fake, 20, "claude-writer") == ["Looks like an EOB."]
    # Type, correspondent, note, then the tag change last.
    kinds = [
        r.body["method"] if r.path.endswith("bulk_edit/") else "note" for r in writer_fake.writes
    ]
    assert kinds == ["set_document_type", "set_correspondent", "note", "modify_tags"]
    tag_change = writer_fake.writes[-1].body["parameters"]
    assert tag_change == {"add_tags": [CLAUDE_FILED], "remove_tags": [INBOX]}
    # Returned as get_document returns it, with what changed.
    assert result["document"]["id"] == 20
    assert result["document"]["document_type"] == "EOB"
    assert result["document"]["correspondent"] == "Acme Health"
    assert sorted(result["document"]["tags"]) == ["claude-filed"]
    assert result["changes"] == [
        {"document_id": 20, "field": "document_type", "old": None, "new": "EOB"},
        {"document_id": 20, "field": "correspondent", "old": None, "new": "Acme Health"},
        {"document_id": 20, "field": "note"},
        {"document_id": 20, "field": "tags", "added": ["claude-filed"], "removed": ["inbox"]},
    ]


# @spec DACC-WR-009
async def test_tags_are_changed_by_add_and_remove_never_replaced(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    # The extractor flags the document between the server's read and its tag change.
    def flag(doc_id: int, reads: int) -> None:
        if doc_id == 21 and reads == 1:
            writer_fake.document(21)["tags"].append(10)

    writer_fake.after_detail_read = flag
    await writer.file_document(21, correspondent="Acme Health")
    assert sorted(writer_fake.document(21)["tags"]) == [10, CLAUDE_FILED]
    assert set(methods(writer_fake)) <= FILING_METHODS


# @spec DACC-WR-021
async def test_filing_adds_only_claude_filed_and_removes_only_inbox(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.document(21)["tags"] += [12, 10]
    await writer.file_document(21, correspondent="Acme Health")
    tag_changes = [r.body for r in writer_fake.writes if r.body.get("method") == "modify_tags"]
    assert tag_changes == [
        {
            "documents": [21],
            "method": "modify_tags",
            "parameters": {"add_tags": [CLAUDE_FILED], "remove_tags": [INBOX]},
        }
    ]
    assert sorted(writer_fake.document(21)["tags"]) == [10, 12, CLAUDE_FILED]


# @spec DACC-WR-021
async def test_add_note_changes_no_tag(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await writer.add_note(21, "Could not tell the sender.")
    assert methods(writer_fake) == []
    assert writer_fake.document(21)["tags"] == [INBOX]


# @spec DACC-WR-014
async def test_write_requests_carry_only_filing_keys(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await writer.file_document(20, document_type="EOB", correspondent="Acme Health", note="n")
    await writer.add_note(21, "another")
    for request in writer_fake.writes:
        flat = repr(request.body)
        for forbidden in ("content", "owner", "set_permissions", "custom_fields"):
            assert forbidden not in flat, request
    assert {r.method for r in writer_fake.writes} == {"POST"}
    assert set(methods(writer_fake)) <= FILING_METHODS


# -- which documents ---------------------------------------------------------------------


# @spec DACC-WR-001
@pytest.mark.parametrize("tool", ["file_document", "add_note"])
async def test_a_document_not_in_the_inbox_is_refused(
    writer: DocumentService, writer_fake: FakePaperless, tool: str
) -> None:
    call = (
        writer.file_document(26, correspondent="Acme Health")
        if tool == "file_document"
        else writer.add_note(26, "x")
    )
    await refused(call, "DACC-WR-001")
    assert writer_fake.writes == []


# @spec DACC-WR-002
async def test_filing_with_nothing_to_set_is_refused(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    with pytest.raises(InvalidArgument):
        await writer.file_document(21)
    assert writer_fake.writes == []


# @spec DACC-WR-003
async def test_filing_must_leave_a_type(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await refused(writer.file_document(20, correspondent="Acme Health"), "DACC-WR-003")
    assert writer_fake.writes == []


# @spec DACC-WR-004
@pytest.mark.parametrize("tool", ["file_document", "add_note"])
async def test_a_private_document_is_refused(
    writer: DocumentService, writer_fake: FakePaperless, tool: str
) -> None:
    call = (
        writer.file_document(24, correspondent="Acme Health")
        if tool == "file_document"
        else writer.add_note(24, "x")
    )
    await refused(call, "DACC-WR-004")
    assert writer_fake.writes == []


# @spec DACC-WR-005
@pytest.mark.parametrize("tool", ["file_document", "add_note"])
async def test_an_excluded_document_looks_like_a_missing_one(
    writer: DocumentService, writer_fake: FakePaperless, tool: str
) -> None:
    async def attempt(doc_id: int) -> str:
        with pytest.raises(DocumentNotFound) as caught:
            if tool == "file_document":
                await writer.file_document(doc_id, correspondent="Acme Health")
            else:
                await writer.add_note(doc_id, "x")
        return str(caught.value).replace(str(doc_id), "<id>")

    assert await attempt(25) == await attempt(999)
    assert writer_fake.writes == []


# @spec DACC-WR-019
async def test_checks_run_excluded_then_private_then_inbox_then_type_rules(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    # 8 is excluded, private and not in the inbox: only "not found" may show.
    with pytest.raises(DocumentNotFound):
        await writer.file_document(8, correspondent="Acme Health")
    # 4 is private and not in the inbox.
    await refused(writer.file_document(4, correspondent="Acme Health"), "DACC-WR-004")
    # Untyped and not in the inbox, filed without a type: the inbox rule speaks first.
    writer_fake.add_document(40, "Loose 40", document_type=None, tags=[])
    await refused(writer.file_document(40, correspondent="Acme Health"), "DACC-WR-001")
    # Extracted, not in the inbox, retyped: the inbox rule speaks first.
    await refused(writer.file_document(1, document_type="Invoice"), "DACC-WR-001")
    assert writer_fake.writes == []


# -- document types ----------------------------------------------------------------------


# @spec DACC-WR-006
async def test_an_excluded_type_cannot_be_set(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    # Excluded types are not offered, so the name is as unknown as a misspelling.
    with pytest.raises(UnknownName):
        await writer.file_document(20, document_type="School Record")
    assert writer_fake.writes == []


# @spec DACC-WR-006
async def test_an_untyped_document_may_be_typed_into_a_sealed_type(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await writer.file_document(20, document_type="Credit Report")
    assert writer_fake.document(20)["document_type"] == CREDIT_REPORT


# @spec DACC-WR-006
async def test_a_typed_document_cannot_move_into_a_sealed_type(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await refused(writer.file_document(21, document_type="Credit Report"), "DACC-WR-006")
    assert writer_fake.writes == []


# @spec DACC-WR-006, DACC-WR-011
async def test_naming_a_sealed_documents_own_type_is_not_a_retype(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await writer.file_document(27, document_type="Credit Report", correspondent="Acme Health")
    assert "set_document_type" not in methods(writer_fake)
    assert writer_fake.document(27)["correspondent"] == 1


# @spec DACC-WR-007
async def test_a_sealed_document_is_never_retyped(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await refused(writer.file_document(27, document_type="Invoice"), "DACC-WR-007")
    assert writer_fake.writes == []


# @spec DACC-WR-018
@pytest.mark.parametrize("doc_id", [22, 23])
async def test_a_document_already_sent_for_extraction_is_not_retyped(
    writer: DocumentService, writer_fake: FakePaperless, doc_id: int
) -> None:
    await refused(writer.file_document(doc_id, document_type="Invoice"), "DACC-WR-018")
    assert writer_fake.writes == []


# @spec DACC-WR-018
async def test_an_extracted_document_can_still_get_a_correspondent(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    await writer.file_document(22, document_type="EOB", correspondent="Acme Health")
    assert methods(writer_fake) == ["set_correspondent", "modify_tags"]


# @spec DACC-WR-018
async def test_the_extraction_marker_is_read_again_just_before_the_type_change(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    # The extractor commits after the server's first look at the document.
    def commit(doc_id: int, reads: int) -> None:
        if doc_id == 21 and reads == 1:
            writer_fake.document(21)["custom_fields"].append(
                {"field": 8, "value": "ok v1 2026-12-04 haiku Invoice"}
            )

    writer_fake.after_detail_read = commit
    await refused(writer.file_document(21, document_type="EOB"), "DACC-WR-018")
    assert writer_fake.writes == []


# @spec DACC-WR-011
async def test_naming_values_the_document_already_has_changes_nothing_for_them(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.document(21)["correspondent"] = 1
    result = await writer.file_document(21, document_type="Invoice", correspondent="Acme Health")
    assert methods(writer_fake) == ["modify_tags"]
    assert [c["field"] for c in result["changes"]] == ["tags"]


# -- notes -------------------------------------------------------------------------------


# @spec DACC-WR-012
async def test_an_identical_note_is_not_added_twice(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    first = await writer.add_note(21, "Sender unclear.")
    second = await writer.add_note(21, "Sender unclear.")
    assert first["note_added"] is True
    assert second["note_added"] is False
    assert notes_by(writer_fake, 21, "claude-writer") == ["Sender unclear."]


# @spec DACC-WR-012
async def test_a_note_matching_another_users_note_is_still_added(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.document(21)["notes"].append(
        {
            "id": 1,
            "note": "Sender unclear.",
            "created": "x",
            "user": {"id": 2, "username": "brandon"},
        }
    )
    assert (await writer.add_note(21, "Sender unclear."))["note_added"] is True


# @spec DACC-WR-013
@pytest.mark.parametrize("tool", ["file_document", "add_note"])
async def test_a_note_over_500_characters_is_refused(
    writer: DocumentService, writer_fake: FakePaperless, tool: str
) -> None:
    text = "x" * 501
    with pytest.raises(InvalidArgument):
        if tool == "file_document":
            await writer.file_document(21, correspondent="Acme Health", note=text)
        else:
            await writer.add_note(21, text)
    assert writer_fake.writes == []
    await writer.add_note(21, "x" * 500)
    assert notes_by(writer_fake, 21, "claude-writer") == ["x" * 500]


# -- failure part-way --------------------------------------------------------------------


# @spec DACC-WR-010
async def test_a_failure_stops_the_call_and_reports_the_documents_real_state(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.fail_writes["set_correspondent"] = 500
    with pytest.raises(PartialWrite) as caught:
        await writer.file_document(20, document_type="EOB", correspondent="Acme Health", note="n")
    # Nothing after the failure was attempted.
    assert methods(writer_fake) == ["set_document_type", "set_correspondent"]
    assert notes_by(writer_fake, 20, "claude-writer") == []
    message = str(caught.value)
    assert "EOB" in message
    assert "inbox" in message
    assert caught.value.applied == [
        {"document_id": 20, "field": "document_type", "old": None, "new": "EOB"}
    ]
    # Still in the queue to be filed again.
    assert writer_fake.document(20)["tags"] == [INBOX]


# @spec DACC-WR-010
async def test_a_timed_out_change_is_reported_as_paperless_now_holds_it(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.fail_writes["modify_tags"] = "applied-timeout"
    with pytest.raises(PartialWrite) as caught:
        await writer.file_document(21, correspondent="Acme Health")
    # The tag change landed even though the request timed out: the error says so.
    assert "claude-filed" in str(caught.value)


# @spec DACC-WR-010, DACC-WR-011
async def test_filing_again_after_a_failure_completes_it(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.fail_writes["modify_tags"] = 500
    with pytest.raises(PartialWrite):
        await writer.file_document(20, document_type="EOB", note="n")
    del writer_fake.fail_writes["modify_tags"]
    await writer.file_document(20, document_type="EOB", note="n")
    assert writer_fake.document(20)["tags"] == [CLAUDE_FILED]
    assert notes_by(writer_fake, 20, "claude-writer") == ["n"]


class Waits:
    """A clock that only moves when the service sleeps."""

    def __init__(self, service: DocumentService) -> None:
        self.now = 0.0
        service._clock = lambda: self.now
        service._sleep = self._sleep

    async def _sleep(self, seconds: float) -> None:
        self.now += seconds


# @spec DACC-WR-042, DACC-WR-008, DACC-WR-017
async def test_each_queued_change_is_seen_before_the_next_is_sent(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    Waits(writer)
    writer_fake.bulk_edit_lag = 3
    result = await writer.file_document(20, document_type="EOB", correspondent="Acme Health")
    order = [
        r.body["method"] if r.method == "POST" else "read"
        for r in writer_fake.requests
        if r.path in ("/api/documents/bulk_edit/", "/api/documents/20/")
    ]
    start = order.index("set_document_type")
    # The edit is made after its third read, so the fourth is the first to show it.
    assert order[start:-1] == [
        "set_document_type",
        *["read"] * 4,
        "set_correspondent",
        *["read"] * 4,
        "modify_tags",
        *["read"] * 4,
    ]
    assert result["document"]["document_type"] == "EOB"
    assert result["document"]["tags"] == ["claude-filed"]


# @spec DACC-WR-043, DACC-WR-010
async def test_a_change_that_never_shows_stops_the_call_and_is_not_recorded(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    waits = Waits(writer)
    writer_fake.bulk_edit_lag = 10_000
    with pytest.raises(PartialWrite) as caught:
        await writer.file_document(20, document_type="EOB", correspondent="Acme Health", note="n")
    assert waits.now == 20.0
    assert methods(writer_fake) == ["set_document_type"]
    assert notes_by(writer_fake, 20, "claude-writer") == []
    assert caught.value.applied == []
    assert "may still be made" in str(caught.value)
    assert "again is safe" not in str(caught.value)
    assert writer_fake.document(20)["tags"] == [INBOX]


# @spec DACC-WR-042
async def test_one_failed_confirming_read_does_not_stop_the_call(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    Waits(writer)

    def recover(doc_id: int, reads: int) -> None:
        # Read 2, the first after the correspondent change, fails; read 3 works.
        writer_fake.fail_detail_reads = (500, 2) if reads == 1 else None

    writer_fake.after_detail_read = recover
    sleep = writer._sleep

    async def clear(seconds: float) -> None:
        writer_fake.fail_detail_reads = None
        await sleep(seconds)

    writer._sleep = clear
    result = await writer.file_document(21, correspondent="Acme Health")
    assert result["document"]["tags"] == ["claude-filed"]


# @spec DACC-WR-043
async def test_a_document_deleted_while_waiting_is_a_part_way_failure(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    Waits(writer)
    writer_fake.fail_detail_reads = (404, 2)
    with pytest.raises(PartialWrite) as caught:
        await writer.file_document(21, correspondent="Acme Health")
    assert caught.value.applied == []


# -- correspondents ----------------------------------------------------------------------


# @spec DACC-WR-015
async def test_a_correspondent_is_created_unowned_with_matching_off(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    created = await writer.add_correspondent("  Fannin County Coop  ")
    corr_id = created["id"]
    assert created == {"id": corr_id, "name": "Fannin County Coop"}
    assert writer_fake.correspondents[corr_id] == "Fannin County Coop"
    assert writer_fake.correspondent_attrs[corr_id]["owner"] is None
    assert writer_fake.correspondent_attrs[corr_id]["matching_algorithm"] == 0
    # Read back after creating.
    assert any(r.path == f"/api/correspondents/{corr_id}/" for r in writer_fake.requests)


# @spec DACC-WR-015
async def test_a_correspondent_paperless_made_owned_is_an_error(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.create_ignores_owner = True
    with pytest.raises(WriteRefused) as caught:
        await writer.add_correspondent("Fannin County Coop")
    assert caught.value.rule == "DACC-WR-015"


# @spec DACC-WR-016
@pytest.mark.parametrize("name", ["", "   ", "x" * 129, "Acme\x07Health", "acme health"])
async def test_an_unusable_correspondent_name_creates_nothing(
    writer: DocumentService, writer_fake: FakePaperless, name: str
) -> None:
    with pytest.raises(InvalidArgument):
        await writer.add_correspondent(name)
    assert writer_fake.writes == []


# @spec DACC-WR-016
async def test_a_128_character_name_is_accepted(writer: DocumentService) -> None:
    assert (await writer.add_correspondent("y" * 128))["name"] == "y" * 128


# @spec DACC-WR-016, DACC-ERR-001
async def test_paperless_refusing_a_name_is_reported(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.fail_writes["correspondents"] = 400
    with pytest.raises(PaperlessStatusError):
        await writer.add_correspondent("Hidden Sender")


# @spec DACC-WR-020
async def test_a_new_correspondent_resolves_at_once(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    # Fill the identity's held correspondents.
    await writer.get_document(1)
    created = await writer.add_correspondent("Fannin County Coop")
    # A document that refers to it is shown by name, not as an unlisted id.
    writer_fake.document(26)["correspondent"] = created["id"]
    assert (await writer.get_document(26))["correspondent"] == "Fannin County Coop"


# -- names regardless of case ------------------------------------------------------------


# @spec DACC-RULE-011
async def test_filing_removes_every_inbox_tag_whatever_its_case(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.tags[31] = "Inbox"
    writer_fake.document(21)["tags"].append(31)
    await writer.file_document(21, correspondent="Acme Health")
    assert writer_fake.document(21)["tags"] == [CLAUDE_FILED]


# @spec DACC-RULE-011
async def test_sealed_type_and_extraction_field_match_regardless_of_case(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.document_types[CREDIT_REPORT] = "credit report"
    await refused(writer.file_document(21, document_type="Credit Report"), "DACC-WR-006")
    writer_fake.custom_fields[8] = ("extraction", "string")
    await refused(writer.file_document(22, document_type="Invoice"), "DACC-WR-018")


# -- review follow-ups -------------------------------------------------------------------


# @spec DACC-WR-004
async def test_a_document_carrying_a_tag_the_writer_cannot_see_is_refused(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    # A tag id absent from the writer's tag list could be a `private` it cannot recognise.
    writer_fake.document(21)["tags"].append(99)
    await refused(writer.file_document(21, correspondent="Acme Health"), "DACC-WR-004")
    await refused(writer.add_note(21, "x"), "DACC-WR-004")
    assert writer_fake.writes == []


# @spec DACC-WR-004, DACC-WR-007, DACC-WR-018
@pytest.mark.parametrize(
    ("change", "rule"),
    [("private", "DACC-WR-004"), ("sealed", "DACC-WR-007"), ("filed", "DACC-WR-001")],
)
async def test_every_rule_is_applied_again_to_the_read_just_before_a_retype(
    writer: DocumentService, writer_fake: FakePaperless, change: str, rule: str
) -> None:
    def between(doc_id: int, reads: int) -> None:
        if doc_id != 21 or reads != 1:
            return
        doc = writer_fake.document(21)
        if change == "private":
            doc["tags"].append(9)
        elif change == "sealed":
            doc["document_type"] = CREDIT_REPORT
        else:
            doc["tags"] = [CLAUDE_FILED]

    writer_fake.after_detail_read = between
    await refused(writer.file_document(21, document_type="EOB"), rule)
    assert writer_fake.writes == []


# @spec DACC-WR-010, DACC-AUD-006
async def test_a_failed_read_back_after_filing_still_reports_the_changes(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    # Read 1 is the check, 2 and 3 confirm the two changes, 4 is the read-back.
    writer_fake.fail_detail_reads = (500, 4)
    with pytest.raises(PartialWrite) as caught:
        await writer.file_document(21, correspondent="Acme Health")
    assert [c["field"] for c in caught.value.applied] == ["correspondent", "tags"]
    assert writer_fake.document(21)["tags"] == [CLAUDE_FILED]


# @spec DACC-AUD-008
async def test_a_failed_correspondent_read_back_still_records_the_creation(
    writer: DocumentService, writer_fake: FakePaperless
) -> None:
    writer_fake.fail_correspondent_reads = 500
    with pytest.raises(PartialWrite) as caught:
        await writer.add_correspondent("Fannin County Coop")
    created = caught.value.audit["created_correspondent"]
    assert isinstance(created, dict)
    assert writer_fake.correspondents[created["id"]] == "Fannin County Coop"
