"""A document referring to a correspondent or custom field the held list lacks.

Within the 60-second reuse window a correspondent or custom field can be newer than the held
list, and an identity may be unable to list a correspondent a document names. Either way the
document shows the id in place of the name and prompts no further read (DACC-VAL-006).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .test_taxonomy_cache import LOOKUPS, Clock, count, make

if TYPE_CHECKING:
    from .fake_paperless import FakePaperless


def _new_correspondent_and_field(fake: FakePaperless) -> None:
    """Create a correspondent and a field after the cache was filled, both on document 1."""
    fake.correspondents[3] = "New Payer"
    fake.custom_fields[30] = ("Deductible", "string")
    fake.documents[0]["correspondent"] = 3
    fake.documents[0]["custom_fields"].append({"field": 30, "value": "gold"})


# @spec DACC-VAL-006
async def test_get_document_shows_unknown_ids_without_a_refetch(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    _new_correspondent_and_field(fake)
    fake.requests.clear()
    doc = await service.get_document(1)
    assert doc["correspondent"] == "(correspondent 3)"
    assert doc["fields"]["(field 30)"] == "gold"
    assert doc["fields"]["Provider"] == "Dr. Alpha"  # known fields render as before
    assert all(count(fake, p) == 0 for p in LOOKUPS)


# @spec DACC-VAL-006
async def test_unfiltered_search_shows_unknown_ids_without_a_refetch(
    fake: FakePaperless,
) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    _new_correspondent_and_field(fake)
    fake.requests.clear()
    result = await service.search_documents()
    doc = next(d for d in result["documents"] if d["id"] == 1)
    assert doc["correspondent"] == "(correspondent 3)"
    assert doc["fields"]["(field 30)"] == "gold"
    assert all(count(fake, p) == 0 for p in LOOKUPS)


# @spec DACC-VAL-006
async def test_summarize_groups_an_unknown_correspondent_by_id(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    await service.search_documents()
    fake.correspondents[3] = "New Payer"
    fake.documents[0]["correspondent"] = 3
    fake.requests.clear()
    result = await service.summarize_field("Patient Responsibility", group_by="correspondent")
    groups = {g["group"]: g for g in result["groups"]}
    assert "(correspondent 3)" in groups
    assert groups["(correspondent 3)"]["sum"] == "120.50"
    assert all(count(fake, p) == 0 for p in LOOKUPS)


# @spec DACC-VAL-006
async def test_names_appear_once_the_window_passes(fake: FakePaperless) -> None:
    clock = Clock()
    service = make(fake, clock)
    await service.search_documents()
    _new_correspondent_and_field(fake)
    clock.now += 61
    doc = await service.get_document(1)
    assert doc["correspondent"] == "New Payer"
    assert doc["fields"]["Deductible"] == "gold"


# @spec DACC-VAL-006
async def test_a_correspondent_the_identity_cannot_list_costs_no_extra_reads(
    fake: FakePaperless,
) -> None:
    """Never in the list at all: every call shows the id and none re-reads the lists."""
    service = make(fake, Clock())
    fake.documents[0]["correspondent"] = 99
    for _ in range(3):
        doc = await service.get_document(1)
        assert doc["correspondent"] == "(correspondent 99)"
    assert all(count(fake, p) == 1 for p in LOOKUPS)


async def test_no_correspondent_is_still_none(fake: FakePaperless) -> None:
    service = make(fake, Clock())
    fake.documents[0]["correspondent"] = None
    doc = await service.get_document(1)
    assert doc["correspondent"] is None
