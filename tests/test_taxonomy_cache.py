"""The 60-second cache of correspondents and custom fields, and what it must not cover."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from paperless_mcp.errors import ConfigError, PaperlessError, UnknownName
from paperless_mcp.paperless import PaperlessClient
from paperless_mcp.service import DocumentService

from .conftest import UI_URL

if TYPE_CHECKING:
    from .fake_paperless import FakePaperless

LOOKUPS = ("/api/correspondents/", "/api/custom_fields/")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def count(fake: FakePaperless, path: str) -> int:
    return sum(1 for r in fake.requests if r.path == path)


def make(fake: FakePaperless, clock: Clock, token: str = "tok-reader") -> DocumentService:
    client = PaperlessClient("http://paperless.test", token, transport=fake.transport())
    return DocumentService(
        client, ui_base_url=UI_URL, excluded_document_types=["School Record"], clock=clock
    )


# @spec DACC-VAL-004
async def test_second_call_within_ttl_skips_the_lookups(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    fake.requests.clear()
    await service.search_documents()
    assert all(count(fake, p) == 0 for p in LOOKUPS)


# @spec DACC-VAL-004
async def test_lookups_are_refetched_after_the_ttl(fake: FakePaperless) -> None:
    clock = Clock()
    service = make(fake, clock)
    await service.search_documents()
    clock.now += 59
    await service.search_documents()
    assert all(count(fake, p) == 1 for p in LOOKUPS)
    clock.now += 2
    await service.search_documents()
    assert all(count(fake, p) == 2 for p in LOOKUPS)


# @spec DACC-VAL-004
async def test_tags_and_document_types_are_read_every_call(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    await service.get_document(1)
    await service.search_documents()
    assert count(fake, "/api/tags/") == 3
    assert count(fake, "/api/document_types/") == 3


# @spec DACC-RULE-011
async def test_a_private_tag_created_between_calls_is_excluded(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    first = await service.search_documents(query="statement")
    assert 2 in {d["id"] for d in first["documents"]}
    # A second tag differing only in case, now on document 2.
    fake.tags[30] = "Private"
    fake.documents[1]["tags"].append(30)
    second = await service.search_documents(query="statement")
    assert 2 not in {d["id"] for d in second["documents"]}


# @spec DACC-TOOL-002, DACC-VAL-004
async def test_list_schema_always_refetches(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    fake.correspondents[3] = "New Payer"
    schema = await service.list_schema()
    assert "New Payer" in schema["correspondents"]
    await service.list_schema()
    assert all(count(fake, p) == 3 for p in LOOKUPS)


# @spec DACC-VAL-005
async def test_a_new_correspondent_is_found_by_refresh_and_retry(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    fake.correspondents[3] = "New Payer"
    fake.documents[0]["correspondent"] = 3
    result = await service.search_documents(correspondent="new payer")
    assert [d["id"] for d in result["documents"]] == [1]
    assert result["documents"][0]["correspondent"] == "New Payer"


# @spec DACC-VAL-005
async def test_a_new_custom_field_is_found_by_refresh_and_retry(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    fake.custom_fields[30] = ("Deductible", "monetary")
    fake.documents[0]["custom_fields"].append({"field": 30, "value": "USD7.00"})
    result = await service.summarize_field("Deductible")
    assert result["figures"]["sum"] == "7.00"


# @spec DACC-VAL-005
async def test_a_name_missing_from_a_fresh_fetch_is_not_fetched_twice(
    fake: FakePaperless,
) -> None:
    service = make(fake, Clock())
    with pytest.raises(UnknownName):
        await service.search_documents(correspondent="Nobody")
    assert all(count(fake, p) == 1 for p in LOOKUPS)


# @spec DACC-VAL-005
async def test_a_name_resolved_by_retry_also_renders(
    fake: FakePaperless,
) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    fake.correspondents[3] = "New Payer"
    fake.custom_fields[30] = ("Deductible", "string")
    fake.documents[0]["correspondent"] = 3
    fake.documents[0]["custom_fields"].append({"field": 30, "value": "gold"})
    result = await service.search_documents(
        correspondent="New Payer",
        field_filters=[{"field": "Deductible", "op": "equals", "value": "gold"}],
    )
    doc = result["documents"][0]
    assert doc["id"] == 1
    assert doc["correspondent"] == "New Payer"
    assert doc["fields"]["Deductible"] == "gold"


async def test_a_fetch_that_fails_partway_is_not_cached(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    del fake.tags[9]
    with pytest.raises(ConfigError):
        await service.search_documents()
    fake.tags[9] = "private"
    fake.requests.clear()
    await service.search_documents()
    assert all(count(fake, p) == 1 for p in LOOKUPS)


async def test_a_bad_tag_is_reported_before_a_correspondent_miss_refetches(
    fake: FakePaperless,
) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    fake.requests.clear()
    with pytest.raises(UnknownName, match="tag"):
        await service.search_documents(tags=["nope"], correspondent="Nobody")
    assert all(count(fake, p) == 0 for p in LOOKUPS)


# @spec DACC-VAL-004
async def test_the_ttl_counts_from_the_start_of_the_fetch(fake: FakePaperless) -> None:
    clock = Clock()
    service = make(fake, clock)
    await service.search_documents()
    assert service._lookups is not None
    assert service._lookups[0] == 1000.0


# @spec DACC-VAL-005
async def test_a_name_that_does_not_exist_still_raises(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    with pytest.raises(UnknownName):
        await service.search_documents(correspondent="Nobody")
    assert all(count(fake, p) == 2 for p in LOOKUPS)


async def test_a_failed_fetch_is_not_cached(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    fake.fail = 500
    with pytest.raises(PaperlessError):
        await service.search_documents()
    fake.fail = None
    fake.requests.clear()
    await service.search_documents()
    assert all(count(fake, p) == 1 for p in LOOKUPS)


# @spec DACC-VAL-004
async def test_identities_do_not_share_a_cache(fake: FakePaperless) -> None:
    from .fake_paperless import User

    fake.users["tok-other"] = User("other-reader")
    clock = Clock()
    one = make(fake, clock)
    two = make(fake, clock, "tok-other")
    await one.search_documents()
    fake.requests.clear()
    await two.search_documents()
    assert all(count(fake, p) == 1 for p in LOOKUPS)
    assert {r.token for r in fake.requests} == {"tok-other"}
