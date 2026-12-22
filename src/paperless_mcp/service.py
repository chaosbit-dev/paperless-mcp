"""The read and write tools, as plain functions over one identity's Paperless client."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from paperless_mcp.errors import (
    ConfigError,
    DocumentNotFound,
    InvalidArgument,
    MixedCurrency,
    PaperlessError,
    PaperlessStatusError,
    PaperlessUnconfirmed,
    PartialWrite,
    TooManyDocuments,
    UnknownName,
    UnsupportedViewRule,
    WriteRefused,
)
from paperless_mcp.permissions import (
    EXTRACTION_FIELD,
    FILED_TAG,
    INBOX_TAG,
    PRIVATE_TAG,
    RETRIES_FIELD,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from paperless_mcp.paperless import PaperlessClient

NEEDS_REVIEW_TAG = "needs-review"
EXTRACTOR_USERNAME = "jocasta-extractor"
WRITER_USERNAME = "claude-writer"
# Whose notes are returned: the extractor's provenance and Claude's own.
NOTE_AUTHORS = frozenset({EXTRACTOR_USERNAME, WRITER_USERNAME})
# The extractor's own bookkeeping: shown by get_document, left out of lists.
BOOKKEEPING_FIELDS = frozenset({"extraction", "extraction retries"})

# How long correspondents and custom fields are reused between calls.
LOOKUP_TTL = 60.0

MAX_LIMIT = 100
MAX_STRING = 500
# The most documents one propose_changes or apply_changes call names.
MAX_PLAN = 100
# Paperless 3.4.2's own limits on a custom-field value (documents/serialisers.py
# CustomFieldInstanceSerializer.validate, documents/models.py CustomFieldInstance): a value
# over them passes the server's checks and then fails mid-apply, after earlier writes.
MAX_FIELD_STRING = 128  # value_text, CharField(max_length=128)
MAX_FIELD_URL = 200  # value_url, a Django URLField's default max_length
INT32 = (-(2**31), 2**31 - 1)  # value_int, held to the PostgreSQL integer range
# A note reads back whole: no longer than the length any returned string is cut to.
MAX_NOTE = MAX_STRING
MAX_CORRESPONDENT_NAME = 128
MATCH_NONE = 0
BULK_EDIT = "/api/documents/bulk_edit/"
# How long a queued bulk edit gets to show up on the document (DACC-WR-042).
CONFIRM_SECONDS = 20.0
CONFIRM_INTERVAL = 0.5
CONFIRM_FIELDS = "id,document_type,correspondent,tags"
MAX_SUMMARIZED = 2000
SUMMARY_PAGE_SIZE = 100
EMPTY_GROUP = "(empty)"


# @spec DACC-VAL-006
def unknown_correspondent(correspondent_id: Any) -> str:
    """Stands in for a correspondent the held list lacks: never "no correspondent"."""
    return f"(correspondent {correspondent_id})"


def _correspondent_name(taxonomy: Taxonomy, correspondent_id: Any) -> str | None:
    """The correspondent's name, its id when the held list lacks it, None when unset."""
    if not correspondent_id:
        return None
    name = taxonomy.correspondents.get(correspondent_id)
    return unknown_correspondent(correspondent_id) if name is None else name


# Never `content`: document text stays in Paperless.
LIST_FIELDS = "id,title,document_type,correspondent,tags,created,custom_fields"
DETAIL_FIELDS = f"{LIST_FIELDS},notes"
# Only the correction tools read `modified`; `_render` never returns it.
CHANGE_FIELDS = f"{DETAIL_FIELDS},modified"
ENTRY_KEYS = frozenset({"id", "created", "fields"})
PLAN_KEYS = ENTRY_KEYS | {"expected_modified"}

NUMERIC_TYPES = frozenset({"monetary", "integer", "float"})
FILTER_OPS = {
    "has_value": "isnull",
    "is_empty": "isnull",
    "equals": "exact",
    "contains": "icontains",
    "gt": "gt",
    "gte": "gte",
    "lt": "lt",
    "lte": "lte",
}
VALUELESS_OPS = frozenset({"has_value", "is_empty"})

VIEW_NOTE = (
    "Results come from this server's translation of the saved view's filter rules, with its "
    "own access rules applied; the count can be lower than the Paperless UI shows for the view."
)
SORT_NOTE = (
    "This server does not apply the sort order the saved view names; the documents are listed {}."
)
VIEW_ORDERINGS = frozenset(
    {
        "created",
        "added",
        "modified",
        "title",
        "correspondent__name",
        "document_type__name",
        "archive_serial_number",
        "num_notes",
        "owner",
        "page_count",
    }
)
# Paperless's saved-view rule types, for naming one the server does not translate.
RULE_LABELS = {
    0: "title contains",
    1: "content contains",
    2: "ASN is",
    3: "correspondent is",
    4: "document type is",
    5: "is in inbox",
    6: "has tag",
    7: "has any tag",
    8: "created before",
    9: "created after",
    10: "created year is",
    11: "created month is",
    12: "created day is",
    13: "added before",
    14: "added after",
    15: "modified before",
    16: "modified after",
    17: "does not have tag",
    18: "does not have ASN",
    19: "title or content contains",
    20: "fulltext query",
    21: "more like this",
    22: "has tags in",
    23: "ASN greater than",
    24: "ASN less than",
    25: "storage path is",
    26: "has correspondent in",
    27: "does not have correspondent in",
    28: "has document type in",
    29: "does not have document type in",
    30: "has storage path in",
    31: "does not have storage path in",
    32: "owner is",
    33: "has owner in",
    34: "does not have owner",
    35: "does not have owner in",
    36: "has custom field value",
    37: "is shared by me",
    38: "has custom fields",
    39: "has custom field in",
    40: "does not have custom field in",
    41: "does not have custom field",
    42: "custom fields query",
    43: "created to",
    44: "created from",
    45: "added to",
    46: "added from",
    47: "mime type is",
}

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_MONEY = re.compile(r"([A-Za-z]{3})?(-?\d+(?:\.\d+)?)")

Params = dict[str, str | int]


@dataclass(frozen=True)
class CustomField:
    id: int
    name: str
    data_type: str
    options: Mapping[str, str]


# @spec DACC-TOOL-003, DACC-TOOL-004
@dataclass(frozen=True)
class Taxonomy:
    tags: Mapping[int, str]
    document_types: Mapping[int, str]
    correspondents: Mapping[int, str]
    fields: Mapping[int, CustomField]
    # Every tag and type whose name matches, whatever its case: Paperless allows two.
    private_tags: frozenset[int]
    needs_review_tags: frozenset[int]
    excluded_types: frozenset[int]
    sealed_types: frozenset[int] = frozenset()
    inbox_tags: frozenset[int] = frozenset()
    filed_tags: frozenset[int] = frozenset()
    # Correspondents and fields were fetched for this call, not reused from the cache.
    fresh: bool = False

    def tag(self, name: str) -> int:
        return _resolve(self.tags, "tag", name)

    def correspondent(self, name: str) -> int:
        return _resolve(self.correspondents, "correspondent", name)

    def document_type(self, name: str) -> int:
        visible = {i: n for i, n in self.document_types.items() if i not in self.excluded_types}
        return _resolve(visible, "document type", name)

    def field(self, name: str) -> CustomField:
        by_id = {f.id: f.name for f in self.fields.values()}
        return self.fields[_resolve(by_id, "custom field", name)]


def _resolve(names: Mapping[int, str], kind: str, name: str) -> int:
    wanted = name.strip().casefold()
    for ident, candidate in names.items():
        if candidate.casefold() == wanted:
            return ident
    raise UnknownName(kind, name)


def _ids(values: set[int] | frozenset[int]) -> str:
    return ",".join(str(v) for v in sorted(values))


# @spec DACC-SRCH-002
def _check_paging(limit: int, page: int) -> None:
    if not 1 <= limit <= MAX_LIMIT:
        raise InvalidArgument(f"limit must be between 1 and {MAX_LIMIT}.")
    if page < 1:
        raise InvalidArgument("page must be 1 or greater.")


def _check_date(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    try:
        if not _DATE.fullmatch(value):
            raise ValueError
        date.fromisoformat(value)
    except ValueError:
        raise InvalidArgument(f"{name} must be a date written YYYY-MM-DD.") from None
    return value


def _money(value: Any) -> tuple[Decimal, str | None] | None:
    """A Paperless monetary value as an amount and its currency code, if it has one."""
    match = _MONEY.fullmatch(str(value).strip())
    if match is None:
        return None
    try:
        return Decimal(match[2]), (match[1].upper() if match[1] else None)
    except InvalidOperation:
        return None


def _amount(value: Decimal) -> str:
    """An amount to at least two decimal places, keeping any further place it holds."""
    exponent = value.normalize().as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        return f"{value.normalize():f}"
    return f"{value:.2f}"


def _is_empty(value: Any) -> bool:
    return value is None or value == ""


@dataclass(frozen=True)
class _Entry:
    """One entry of a propose_changes call or an apply_changes plan, its names resolved."""

    position: int
    id: int
    expected_modified: str | None
    created: str | None
    # Each intended value is in the form the server returns for the field's type.
    fields: tuple[tuple[CustomField, Any], ...]

    def plan(self, modified: str) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "expected_modified": modified}
        if self.created is not None:
            out["created"] = self.created
        if self.fields:
            out["fields"] = {f.name: value for f, value in self.fields}
        return out


@dataclass(frozen=True)
class _Difference:
    # (stored, intended); a field's (field, stored, intended) where the two differ.
    created: tuple[str | None, str] | None
    fields: tuple[tuple[CustomField, Any, Any], ...]

    def names(self) -> list[str]:
        """The fields that differ, `created` first, then in the order the entry gave them."""
        return (["created"] if self.created else []) + [f.name for f, _, _ in self.fields]

    def names_set(self) -> set[str]:
        return set(self.names())

    def render(self, entry: _Entry) -> dict[str, Any]:
        out: dict[str, Any] = {"id": entry.id}
        if self.created:
            out["created"] = {"stored": self.created[0], "intended": self.created[1]}
        if self.fields:
            out["fields"] = {
                f.name: {"stored": stored, "intended": intended}
                for f, stored, intended in self.fields
            }
        return out


@dataclass
class _Attempt:
    """The writes tried for one document, for the error if one of them fails."""

    entry: _Entry
    difference: _Difference
    names: list[str]
    note: str
    note_held: bool = False
    patched: bool = False


class DocumentService:
    def __init__(
        self,
        client: PaperlessClient,
        *,
        ui_base_url: str,
        excluded_document_types: Sequence[str],
        sealed_document_types: Sequence[str] = (),
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    ) -> None:
        self._client = client
        self._today = today
        self._ui = ui_base_url.rstrip("/")
        self._excluded = list(excluded_document_types)
        self._sealed = list(sealed_document_types)
        self._clock = clock
        self._sleep = sleep
        # Per instance, so per identity: what each identity may see differs.
        self._lookups: tuple[float, Mapping[int, str], Mapping[int, CustomField]] | None = None

    # -- shared -------------------------------------------------------------------------

    # @spec DACC-VAL-004
    def _lookup_tables(
        self, *, refresh: bool
    ) -> tuple[Mapping[int, str], Mapping[int, CustomField]] | None:
        """The cached correspondents and custom fields, if still fresh and not refreshing."""
        cached = self._lookups
        if cached is None or refresh or self._clock() - cached[0] >= LOOKUP_TTL:
            return None
        return cached[1], cached[2]

    # @spec DACC-VAL-004
    async def _taxonomy(self, *, refresh: bool = False) -> Taxonomy:
        """Tags and document types are read every call: the privacy rules derive from them.

        Only correspondents and custom fields, which no rule reads, are reused for
        `LOOKUP_TTL` seconds.
        """
        cached = self._lookup_tables(refresh=refresh)
        started = self._clock()
        if cached is None:
            tags, types, correspondents, fields = await asyncio.gather(
                self._client.list_all("/api/tags/"),
                self._client.list_all("/api/document_types/"),
                self._client.list_all("/api/correspondents/"),
                self._client.list_all("/api/custom_fields/"),
            )
        else:
            tags, types = await asyncio.gather(
                self._client.list_all("/api/tags/"),
                self._client.list_all("/api/document_types/"),
            )
            correspondents, fields = [], []
        tag_names = {int(t["id"]): str(t["name"]) for t in tags}
        type_names = {int(t["id"]): str(t["name"]) for t in types}

        # @spec DACC-RULE-011
        def named(names: Mapping[int, str], *wanted: str) -> frozenset[int]:
            keys = {w.casefold() for w in wanted}
            return frozenset(i for i, n in names.items() if n.casefold() in keys)

        # Without these the rules cannot be applied, so nothing is served.
        private_tags = named(tag_names, PRIVATE_TAG)
        if not private_tags:
            raise ConfigError(f"Paperless has no tag named {PRIVATE_TAG!r}.")
        missing = [n for n in (*self._excluded, *self._sealed) if not named(type_names, n)]
        if missing:
            raise ConfigError(f"Paperless has no document type named {missing[0]!r}.")
        correspondent_names: Mapping[int, str]
        custom_fields: Mapping[int, CustomField]
        if cached is None:
            correspondent_names, custom_fields = self._parse_lookups(correspondents, fields)
            # Stored only once every fetch has succeeded and the rules checked out.
            self._lookups = (started, correspondent_names, custom_fields)
        else:
            correspondent_names, custom_fields = cached
        return Taxonomy(
            tags=tag_names,
            document_types=type_names,
            correspondents=correspondent_names,
            fields=custom_fields,
            private_tags=private_tags,
            needs_review_tags=named(tag_names, NEEDS_REVIEW_TAG),
            excluded_types=named(type_names, *self._excluded),
            sealed_types=named(type_names, *self._sealed),
            inbox_tags=named(tag_names, INBOX_TAG),
            filed_tags=named(tag_names, FILED_TAG),
            fresh=cached is None,
        )

    @staticmethod
    def _parse_lookups(
        correspondents: Sequence[Mapping[str, Any]], fields: Sequence[Mapping[str, Any]]
    ) -> tuple[dict[int, str], dict[int, CustomField]]:
        return (
            {int(c["id"]): str(c["name"]) for c in correspondents},
            {
                int(f["id"]): CustomField(
                    id=int(f["id"]),
                    name=str(f["name"]),
                    data_type=str(f["data_type"]),
                    options={
                        str(o["id"]): str(o["label"])
                        for o in (f.get("extra_data") or {}).get("select_options") or []
                        if isinstance(o, dict) and "id" in o and "label" in o
                    },
                )
                for f in fields
            },
        )

    # @spec DACC-VAL-005
    async def _resolving[T](
        self, taxonomy: Taxonomy, resolve: Callable[[Taxonomy], T]
    ) -> tuple[Taxonomy, T]:
        """Resolve a correspondent or custom field name, refreshing the cache once on a miss.

        Returns the taxonomy the name resolved in, so a newly created entry also renders.
        """
        try:
            return taxonomy, resolve(taxonomy)
        except UnknownName:
            if taxonomy.fresh:
                raise
            taxonomy = await self._taxonomy(refresh=True)
            return taxonomy, resolve(taxonomy)

    # @spec DACC-RULE-001, DACC-RULE-002, DACC-RULE-004
    def _base(self, taxonomy: Taxonomy) -> Params:
        """Parameters every document list request carries: no excluded type, no content."""
        params: Params = {"fields": LIST_FIELDS}
        if taxonomy.excluded_types:
            params["document_type__id__none"] = _ids(taxonomy.excluded_types)
        return params

    # @spec DACC-RULE-005, DACC-RULE-006, DACC-RULE-009
    @staticmethod
    def _keep_values_only(
        params: Params, taxonomy: Taxonomy, also_without: frozenset[int] = frozenset()
    ) -> None:
        """Constrain the query so Paperless never matches a metadata-only document."""
        params["tags__id__none"] = _ids(taxonomy.private_tags | also_without)
        params["document_type__isnull"] = "false"

    async def _count(self, params: Params) -> int:
        body = await self._client.get(
            "/api/documents/", {**params, "fields": "id", "page": 1, "page_size": 1}
        )
        return int(body["count"])

    # @spec DACC-RULE-010
    def _admitted(
        self, doc: Mapping[str, Any], taxonomy: Taxonomy, *, by_value: bool = False
    ) -> bool:
        """Whether a document Paperless returned may be used at all.

        The filters sent to Paperless already say so. Paperless ignores a parameter it does
        not recognise, so what it returns is checked again here.
        """
        if doc.get("document_type") in taxonomy.excluded_types:
            return False
        return not by_value or self._withheld(doc, taxonomy) is None

    # @spec DACC-SRCH-001, DACC-SRCH-009
    async def _page(
        self, params: Params, limit: int, page: int, taxonomy: Taxonomy
    ) -> tuple[int, list[Any]]:
        by_value = "query" in params or "custom_field_query" in params
        try:
            body = await self._client.get(
                "/api/documents/", {**params, "page": page, "page_size": limit}
            )
        except PaperlessStatusError as error:
            # Paperless answers 404 for a page past the end.
            if error.status != 404 or page == 1:
                raise
            return await self._count(params), []
        results = [d for d in body["results"] if self._admitted(d, taxonomy, by_value=by_value)]
        return int(body["count"]), results

    @staticmethod
    def _withheld(doc: Mapping[str, Any], taxonomy: Taxonomy) -> str | None:
        if taxonomy.private_tags.intersection(doc.get("tags") or []):
            return "private"
        if doc.get("document_type") is None:
            return "untyped"
        return None

    # @spec DACC-VAL-001, DACC-VAL-002
    @staticmethod
    def _value(field: CustomField, value: Any) -> Any:
        if field.data_type == "monetary":
            money = _money(value)
            if money is not None:
                return {"amount": _amount(money[0]), "currency": money[1]}
        if field.data_type == "select":
            return field.options.get(str(value), value)
        return value

    # @spec DACC-RULE-003, DACC-SRCH-003, DACC-TOOL-007, DACC-VAL-003
    def _render(
        self, doc: Mapping[str, Any], taxonomy: Taxonomy, *, detail: bool = False
    ) -> dict[str, Any]:
        truncated: list[str] = []

        def cut(name: str, value: Any) -> Any:
            if isinstance(value, str) and len(value) > MAX_STRING:
                truncated.append(name)
                return value[:MAX_STRING]
            return value

        doc_type = doc.get("document_type")
        correspondent = doc.get("correspondent")
        out: dict[str, Any] = {
            "id": doc["id"],
            "title": cut("title", doc.get("title")),
            "document_type": taxonomy.document_types.get(doc_type) if doc_type else None,
            "correspondent": _correspondent_name(taxonomy, correspondent),
            "tags": [taxonomy.tags[t] for t in doc.get("tags", []) if t in taxonomy.tags],
            "created": str(doc["created"])[:10] if doc.get("created") else None,
            "url": f"{self._ui}/documents/{doc['id']}/details",
        }
        withheld = self._withheld(doc, taxonomy)
        if withheld is not None:
            out["values_withheld"] = withheld
        else:
            fields: dict[str, Any] = {}
            unlisted: list[Any] = []
            for entry in doc.get("custom_fields") or []:
                if _is_empty(entry.get("value")):
                    continue
                field = taxonomy.fields.get(entry["field"])
                if field is None:
                    # @spec DACC-VAL-006: without its definition the value cannot be
                    # formatted (DACC-VAL-001) or recognised as bookkeeping, so only the
                    # id is returned.
                    unlisted.append(entry["field"])
                    continue
                if not detail and field.name.casefold() in BOOKKEEPING_FIELDS:
                    continue
                fields[field.name] = cut(field.name, self._value(field, entry["value"]))
            out["fields"] = fields
            if unlisted:
                out["unlisted_fields"] = unlisted
            if detail:
                out["notes"] = self._notes(doc, cut)
        if truncated:
            out["truncated"] = truncated
        return out

    # @spec DACC-TOOL-005, DACC-TOOL-006
    @staticmethod
    def _notes(doc: Mapping[str, Any], cut: Any) -> list[dict[str, Any]]:
        notes = []
        for note in doc.get("notes") or []:
            author = _note_author(note)
            if author in NOTE_AUTHORS:
                notes.append(
                    {
                        "author": author,
                        "created": note.get("created"),
                        "note": cut("notes", note["note"]),
                    }
                )
        return notes

    # -- list_schema --------------------------------------------------------------------

    # @spec DACC-TOOL-002
    async def list_schema(self) -> dict[str, Any]:
        taxonomy = await self._taxonomy(refresh=True)
        views = await self._client.list_all("/api/saved_views/")
        return {
            "document_types": sorted(
                n for i, n in taxonomy.document_types.items() if i not in taxonomy.excluded_types
            ),
            "tags": sorted(taxonomy.tags.values()),
            "correspondents": sorted(taxonomy.correspondents.values()),
            "custom_fields": [
                {"name": f.name, "data_type": f.data_type}
                for f in sorted(taxonomy.fields.values(), key=lambda f: f.name)
            ],
            "saved_views": sorted(str(v["name"]) for v in views),
        }

    # -- search_documents ---------------------------------------------------------------

    # @spec DACC-SRCH-006
    async def _field_query(
        self, filters: Sequence[Mapping[str, Any]], taxonomy: Taxonomy
    ) -> tuple[Taxonomy, str]:
        clauses: list[list[Any]] = []
        for item in filters:
            if not isinstance(item, dict) or set(item) - {"field", "op", "value"}:
                raise InvalidArgument("Each field filter is an object with field, op and value.")
            op = item.get("op")
            if op not in FILTER_OPS:
                raise InvalidArgument(
                    f"Unknown field filter op {op!r}; use one of {', '.join(FILTER_OPS)}."
                )
            name = item.get("field")
            if not isinstance(name, str):
                raise InvalidArgument("Each field filter names a custom field.")
            taxonomy, field = await self._resolving(taxonomy, lambda t: t.field(name))  # noqa: B023
            if op in VALUELESS_OPS:
                # `exists` would also match a field attached with no value.
                clauses.append([field.id, "isnull", op == "is_empty"])
                continue
            value = item.get("value")
            if _is_empty(value) or isinstance(value, (dict, list)):
                raise InvalidArgument(f"Field filter op {op!r} needs a value.")
            if field.data_type == "select":
                labels = {label.casefold(): ident for ident, label in field.options.items()}
                value = labels.get(str(value).casefold(), value)
            clauses.append([field.id, FILTER_OPS[op], value])
        return taxonomy, json.dumps(clauses[0] if len(clauses) == 1 else ["AND", clauses])

    # @spec DACC-SRCH-007
    async def _metadata_only_matches(
        self,
        taxonomy: Taxonomy,
        metadata: Params,
        *,
        typed_filter: bool,
        without: frozenset[int] = frozenset(),
    ) -> int:
        """How many metadata-only documents the call's metadata filters match.

        Counted by id alone, from requests that carry neither the text query nor a field
        filter, so no value of such a document is ever compared or read.
        """
        private: Params = {**metadata, "tags__id__in": _ids(taxonomy.private_tags)}
        counts = [self._count(private)]
        if not typed_filter:
            untyped: Params = {
                **metadata,
                "document_type__isnull": "true",
                "tags__id__none": _ids(taxonomy.private_tags | without),
            }
            counts.append(self._count(untyped))
        return sum(await asyncio.gather(*counts))

    # @spec DACC-SRCH-004, DACC-SRCH-005, DACC-SRCH-008, DACC-SRCH-010, DACC-SRCH-011
    # @spec DACC-SRCH-012, DACC-RULE-005, DACC-SRCH-013, DACC-SRCH-014, DACC-SRCH-015
    # @spec DACC-SRCH-016, DACC-SRCH-017
    async def search_documents(
        self,
        *,
        query: str | None = None,
        title: str | None = None,
        document_type: str | None = None,
        correspondent: str | None = None,
        tags: Sequence[str] | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        field_filters: Sequence[dict[str, Any]] | None = None,
        untyped: bool = False,
        no_correspondent: bool = False,
        added_from: str | None = None,
        added_to: str | None = None,
        without_tags: Sequence[str] | None = None,
        limit: int = 25,
        page: int = 1,
    ) -> dict[str, Any]:
        _check_paging(limit, page)
        created_from = _check_date("created_from", created_from)
        created_to = _check_date("created_to", created_to)
        added_from = _check_date("added_from", added_from)
        added_to = _check_date("added_to", added_to)
        if untyped and (document_type is not None or (query or "").strip() or field_filters):
            raise InvalidArgument(
                "untyped cannot be combined with document_type, query or field_filters."
            )
        if no_correspondent and correspondent is not None:
            raise InvalidArgument("no_correspondent cannot be combined with correspondent.")
        query = (query or "").strip() or None
        title = (title or "").strip() or None

        taxonomy = await self._taxonomy()
        # Names are checked in the order the arguments are listed. A refresh on a
        # correspondent or field miss replaces the taxonomy the rest of the call uses.
        tag_ids = {taxonomy.tag(name) for name in tags or []}
        without_ids = frozenset(taxonomy.tag(name) for name in without_tags or [])
        document_type_id = (
            taxonomy.document_type(document_type) if document_type is not None else None
        )
        correspondent_id: int | None = None
        if correspondent is not None:
            taxonomy, correspondent_id = await self._resolving(
                taxonomy, lambda t: t.correspondent(correspondent)
            )
        field_query = None
        if field_filters:
            taxonomy, field_query = await self._field_query(field_filters, taxonomy)
        metadata = self._base(taxonomy)
        if tag_ids:
            metadata["tags__id__all"] = _ids(tag_ids)
        if document_type_id is not None:
            metadata["document_type__id__in"] = document_type_id
        if correspondent_id is not None:
            metadata["correspondent__id__in"] = correspondent_id
        if without_ids:
            metadata["tags__id__none"] = _ids(without_ids)
        if untyped:
            metadata["document_type__isnull"] = "true"
        if no_correspondent:
            metadata["correspondent__isnull"] = "true"
        if title:
            metadata["title__icontains"] = title
        if created_from:
            metadata["created__date__gte"] = created_from
        if created_to:
            metadata["created__date__lte"] = created_to
        if added_from:
            metadata["added__date__gte"] = added_from
        if added_to:
            metadata["added__date__lte"] = added_to

        params: Params = dict(metadata)
        reads_values = query is not None or field_query is not None
        if reads_values:
            self._keep_values_only(params, taxonomy, without_ids)
        if field_query is not None:
            params["custom_field_query"] = field_query
        if query is not None:
            params["query"] = query
        else:
            params["ordering"] = "-created"

        total, results = await self._page(params, limit, page, taxonomy)
        out: dict[str, Any] = {
            "total": total,
            "documents": [self._render(doc, taxonomy) for doc in results],
        }
        if reads_values:
            out["metadata_only_not_searched"] = await self._metadata_only_matches(
                taxonomy, metadata, typed_filter=document_type is not None, without=without_ids
            )
        return out

    # -- get_document -------------------------------------------------------------------

    # @spec DACC-TOOL-005, DACC-RULE-007
    async def get_document(self, document_id: int) -> dict[str, Any]:
        taxonomy = await self._taxonomy()
        # One message for a missing document and an excluded one: neither exists here.
        missing = _not_found(document_id)
        try:
            doc = await self._client.get(
                f"/api/documents/{int(document_id)}/", {"fields": DETAIL_FIELDS}
            )
        except PaperlessStatusError as error:
            if error.status == 404:
                raise missing from None
            raise
        if doc.get("document_type") in taxonomy.excluded_types:
            raise missing
        return self._render(doc, taxonomy, detail=True)

    # -- summarize_field ----------------------------------------------------------------

    # @spec DACC-SUM-001, DACC-SUM-002, DACC-SUM-003, DACC-SUM-004, DACC-SUM-005
    # @spec DACC-SUM-006, DACC-SUM-007, DACC-RULE-006, DACC-SRCH-011
    async def summarize_field(
        self,
        field: str,
        *,
        document_type: str | None = None,
        group_by: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> dict[str, Any]:
        created_from = _check_date("created_from", created_from)
        created_to = _check_date("created_to", created_to)
        taxonomy = await self._taxonomy()
        taxonomy, target = await self._resolving(taxonomy, lambda t: t.field(field))
        if target.data_type not in NUMERIC_TYPES:
            raise InvalidArgument(
                f"{target.name} is a {target.data_type} field; only monetary, integer and "
                "float fields can be summarized."
            )
        group_field: CustomField | None = None
        if group_by is not None:
            keyword = group_by.strip().casefold()
            if keyword in ("correspondent", "document_type"):
                group_by = keyword
            else:
                taxonomy, group_field = await self._resolving(
                    taxonomy, lambda t: t.field(group_by)
                )

        params = self._base(taxonomy)
        self._keep_values_only(params, taxonomy)
        params["ordering"] = "-created"
        if document_type is not None:
            params["document_type__id__in"] = taxonomy.document_type(document_type)
        if created_from:
            params["created__date__gte"] = created_from
        if created_to:
            params["created__date__lte"] = created_to

        docs: list[dict[str, Any]] = []
        page = 1
        while True:
            body = await self._client.get(
                "/api/documents/", {**params, "page": page, "page_size": SUMMARY_PAGE_SIZE}
            )
            if int(body["count"]) > MAX_SUMMARIZED:
                raise TooManyDocuments(
                    f"{body['count']} documents match, more than the {MAX_SUMMARIZED} one "
                    "summary reads. Use a narrower filter."
                )
            docs.extend(body["results"])
            if not body.get("next"):
                break
            page += 1

        overall = _Figures()
        groups: dict[str, _Figures] = {}
        currencies: set[str | None] = set()
        for doc in docs:
            if not self._admitted(doc, taxonomy, by_value=True):
                continue
            values = {e["field"]: e.get("value") for e in doc.get("custom_fields") or []}
            figures = [overall]
            if group_by is not None:
                key = self._group_key(doc, values, taxonomy, group_by, group_field)
                figures.append(groups.setdefault(key, _Figures()))
            raw = values.get(target.id)
            if _is_empty(raw):
                for f in figures:
                    f.empty += 1
                continue
            number: Decimal | int
            if target.data_type == "monetary":
                money = _money(raw)
                if money is None:
                    raise InvalidArgument(
                        f"Document {doc['id']} holds a {target.name} value that is not an amount."
                    )
                number, currency = money
                currencies.add(currency)
            else:
                try:
                    number = int(str(raw)) if target.data_type == "integer" else Decimal(str(raw))
                    if not Decimal(number).is_finite():
                        raise ValueError
                except (ValueError, InvalidOperation):
                    # The value is not repeated: an error message is logged by the SDK.
                    raise InvalidArgument(
                        f"Document {doc['id']} holds a {target.name} value that is not a number."
                    ) from None
            review = bool(taxonomy.needs_review_tags.intersection(doc.get("tags") or []))
            for f in figures:
                f.add(number, review)

        if len(currencies) > 1:
            named = sorted(c or "no currency code" for c in currencies)
            raise MixedCurrency(
                f"{target.name} holds more than one currency across these documents "
                f"({', '.join(named)}), so they cannot be summed together."
            )
        kind = target.data_type
        out: dict[str, Any] = {"field": target.name}
        if kind == "monetary":
            out["currency"] = next(iter(currencies), None)
        out["figures"] = overall.render(kind)
        if group_by is not None:
            out["groups"] = [{"group": key, **groups[key].render(kind)} for key in sorted(groups)]
        return out

    def _group_key(
        self,
        doc: Mapping[str, Any],
        values: Mapping[int, Any],
        taxonomy: Taxonomy,
        group_by: str,
        group_field: CustomField | None,
    ) -> str:
        name: Any
        if group_field is not None:
            raw = values.get(group_field.id)
            name = None if _is_empty(raw) else self._value(group_field, raw)
            if isinstance(name, dict):
                name = f"{name['currency'] or ''}{name['amount']}"
        elif group_by == "correspondent":
            name = _correspondent_name(taxonomy, doc.get("correspondent"))
        else:
            name = taxonomy.document_types.get(doc.get("document_type") or 0)
        # @spec DACC-SUM-008
        return EMPTY_GROUP if name is None else str(name)[:MAX_STRING]

    # -- run_saved_view -----------------------------------------------------------------

    # @spec DACC-TOOL-009, DACC-TOOL-010, DACC-RULE-008, DACC-RULE-009, DACC-RULE-012
    async def run_saved_view(self, view: str, *, limit: int = 25, page: int = 1) -> dict[str, Any]:
        _check_paging(limit, page)
        taxonomy = await self._taxonomy()
        views = {int(v["id"]): v for v in await self._client.list_all("/api/saved_views/")}
        chosen = views[_resolve({i: str(v["name"]) for i, v in views.items()}, "saved view", view)]
        params = self._view_params(chosen, taxonomy)
        total, results = await self._page(params, limit, page, taxonomy)
        out: dict[str, Any] = {
            "total": total,
            "documents": [self._render(doc, taxonomy) for doc in results],
            "note": VIEW_NOTE,
        }
        # @spec DACC-TOOL-011
        if chosen.get("sort_field") and "ordering" not in params:
            out["sort_note"] = SORT_NOTE.format("by relevance")
        elif chosen.get("sort_field") and chosen["sort_field"] not in VIEW_ORDERINGS:
            out["sort_note"] = SORT_NOTE.format("newest first")
        return out

    def _view_params(self, view: Mapping[str, Any], taxonomy: Taxonomy) -> Params:
        rules: dict[int, list[str | None]] = {}
        for rule in view.get("filter_rules") or []:
            rule_type = rule.get("rule_type")
            if rule_type not in (3, 4, 6, 8, 9, 17, 20, 26, 28, 42):
                label = RULE_LABELS.get(rule_type, str(rule_type))
                raise UnsupportedViewRule(
                    f"Saved view {view['name']!r} uses the rule {label!r}, which this server "
                    "does not translate."
                )
            rules.setdefault(rule_type, []).append(rule.get("value"))

        def unsupported(why: str) -> UnsupportedViewRule:
            return UnsupportedViewRule(f"Saved view {view['name']!r} {why}.")

        def ids(rule_type: int) -> set[int]:
            try:
                return {int(v) for v in rules[rule_type] if v is not None}
            except ValueError:
                raise unsupported(f"has a malformed {RULE_LABELS[rule_type]!r} rule") from None

        def single(rule_type: int) -> str | None:
            if len(rules[rule_type]) > 1:
                raise unsupported(f"repeats the rule {RULE_LABELS[rule_type]!r}")
            return rules[rule_type][0]

        params = self._base(taxonomy)
        if 6 in rules:
            params["tags__id__all"] = _ids(ids(6))
        without_tags = frozenset(ids(17)) if 17 in rules else frozenset()
        if without_tags:
            params["tags__id__none"] = _ids(without_tags)
        for one, many, name in ((3, 26, "correspondent"), (4, 28, "document_type")):
            if one in rules and many in rules:
                raise unsupported(f"mixes two kinds of {name.replace('_', ' ')} rule")
            if one in rules:
                value = single(one)
                if value is None:
                    params[f"{name}__isnull"] = "true"
                else:
                    params[f"{name}__id__in"] = _ids(ids(one))
            elif many in rules:
                params[f"{name}__id__in"] = _ids(ids(many))
        for rule_type, key in ((8, "created__date__lt"), (9, "created__date__gt")):
            if rule_type in rules:
                value = _check_view_date(single(rule_type))
                if value is None:
                    raise unsupported(f"has a malformed {RULE_LABELS[rule_type]!r} rule")
                params[key] = value
        query = None
        if 20 in rules:
            query = (single(20) or "").strip()
            if not query:
                raise unsupported("has an empty 'fulltext query' rule")
            params["query"] = query
        if 42 in rules:
            try:
                params["custom_field_query"] = json.dumps(json.loads(single(42) or ""))
            except ValueError:
                raise unsupported("has a malformed 'custom fields query' rule") from None
        if 20 in rules or 42 in rules:
            if params.get("document_type__isnull") == "true":
                raise unsupported(
                    "asks for documents with no document type together with a rule that reads "
                    "their values, which this server does not search"
                )
            self._keep_values_only(params, taxonomy, without_tags)

        sort_field = view.get("sort_field")
        if sort_field in VIEW_ORDERINGS:
            params["ordering"] = f"-{sort_field}" if view.get("sort_reverse") else str(sort_field)
        elif query is None:
            params["ordering"] = "-created"
        return params

    # -- writes -------------------------------------------------------------------------

    # @spec DACC-WR-005, DACC-WR-004, DACC-WR-001, DACC-WR-019
    async def _writable(self, document_id: int, taxonomy: Taxonomy) -> dict[str, Any]:
        """Read the document a write names and apply the document checks, in order.

        Excluded first (the not-found error, so it never shows the document exists), then
        private, then inbox. The type rules come after, from the caller.
        """
        if not taxonomy.inbox_tags or not taxonomy.filed_tags:
            # Without them filing cannot be done to the rules, so nothing is written.
            raise ConfigError(f"Paperless has no {INBOX_TAG!r} or {FILED_TAG!r} tag.")
        doc = await self._read_for_write(document_id)
        self._check_document(doc, document_id, taxonomy)
        return doc

    @staticmethod
    def _check_document(doc: Mapping[str, Any], document_id: int, taxonomy: Taxonomy) -> None:
        if doc.get("document_type") in taxonomy.excluded_types:
            raise _not_found(document_id)
        if _private(doc, taxonomy):
            raise WriteRefused(
                "DACC-WR-004", f"Document {document_id} is private; it cannot be written to."
            )
        if not taxonomy.inbox_tags & set(doc.get("tags") or []):
            raise WriteRefused(
                "DACC-WR-001",
                f"Document {document_id} is not in the inbox; only inbox documents are filed "
                "or noted.",
            )

    async def _read_for_write(
        self, document_id: int, fields: str = DETAIL_FIELDS
    ) -> dict[str, Any]:
        try:
            return await self._client.get(
                f"/api/documents/{int(document_id)}/", {"fields": fields}
            )
        except PaperlessStatusError as error:
            if error.status == 404:
                raise _not_found(document_id) from None
            raise

    async def _extraction_fields(
        self, taxonomy: Taxonomy
    ) -> tuple[frozenset[int], frozenset[int]]:
        """The ids of every `Extraction` and `Extraction Retries` field, whatever their case."""

        def ids(t: Taxonomy, name: str) -> frozenset[int]:
            return frozenset(
                i for i, f in t.fields.items() if f.name.casefold() == name.casefold()
            )

        marker, retries = ids(taxonomy, EXTRACTION_FIELD), ids(taxonomy, RETRIES_FIELD)
        if (not marker or not retries) and not taxonomy.fresh:
            taxonomy = await self._taxonomy(refresh=True)
            marker, retries = ids(taxonomy, EXTRACTION_FIELD), ids(taxonomy, RETRIES_FIELD)
        if not marker or not retries:
            # Without them a document already sent to the model cannot be recognised.
            raise ConfigError(
                f"Paperless has no {EXTRACTION_FIELD!r} or {RETRIES_FIELD!r} custom field."
            )
        return marker, retries

    @staticmethod
    def _extracted(
        doc: Mapping[str, Any], marker: frozenset[int], retries: frozenset[int]
    ) -> bool:
        """Whether the document's text has already been sent to the model."""
        for entry in doc.get("custom_fields") or []:
            value = entry.get("value")
            if entry.get("field") in marker and not _is_empty(value):
                return True
            if entry.get("field") in retries and not _is_empty(value):
                try:
                    if int(str(value)) > 0:
                        return True
                except ValueError:
                    # An unreadable count is not proof the text was never sent.
                    return True
        return False

    @staticmethod
    def _has_note(doc: Mapping[str, Any], text: str) -> bool:
        """Whether `claude-writer` has already left this exact note on the document."""
        return any(
            _note_author(n) == WRITER_USERNAME and n.get("note") == text
            for n in doc.get("notes") or []
        )

    # @spec DACC-WR-042, DACC-WR-043
    async def _bulk_edit(
        self,
        document_id: int,
        method: str,
        parameters: Mapping[str, Any],
        landed: Callable[[Mapping[str, Any]], bool],
    ) -> None:
        """Send one filing change, then wait until the document shows it.

        Paperless 3.5.0 and later only queue a bulk edit before answering.
        """
        # @spec DACC-WR-014: only the filing operation and its own parameters are sent.
        await self._client.post(
            BULK_EDIT, {"documents": [document_id], "method": method, "parameters": parameters}
        )
        deadline = self._clock() + CONFIRM_SECONDS
        while True:
            try:
                doc = await self._read_for_write(document_id, CONFIRM_FIELDS)
                if landed(doc):
                    return
            except DocumentNotFound:
                raise PaperlessUnconfirmed(
                    "the document is no longer there to confirm the change on."
                ) from None
            except PaperlessError:
                pass  # one failed read says nothing about the change; read again
            if self._clock() >= deadline:
                raise PaperlessUnconfirmed(
                    f"Paperless accepted the {method} change, but it could not be seen on the "
                    f"document within {CONFIRM_SECONDS:.0f} seconds. It may still be made."
                )
            await self._sleep(CONFIRM_INTERVAL)

    # @spec DACC-WR-001, DACC-WR-002, DACC-WR-003, DACC-WR-006, DACC-WR-007, DACC-WR-008
    # @spec DACC-WR-009, DACC-WR-010, DACC-WR-011, DACC-WR-012, DACC-WR-013, DACC-WR-017
    # @spec DACC-WR-018, DACC-WR-019, DACC-WR-021, DACC-RULE-011
    async def file_document(
        self,
        document_id: int,
        *,
        document_type: str | None = None,
        correspondent: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        # Argument checks that do not read the document come first.
        if document_type is None and correspondent is None:
            raise InvalidArgument("Give a document_type, a correspondent or both to file.")
        note = _check_note(note) if note is not None else None
        taxonomy = await self._taxonomy()
        type_id = taxonomy.document_type(document_type) if document_type is not None else None
        correspondent_id: int | None = None
        if correspondent is not None:
            taxonomy, correspondent_id = await self._resolving(
                taxonomy, lambda t: t.correspondent(correspondent)
            )

        def type_rules(doc: Mapping[str, Any]) -> tuple[int | None, bool]:
            current = doc.get("document_type")
            retype = type_id is not None and type_id != current
            if current is None and not retype:
                raise WriteRefused(
                    "DACC-WR-003",
                    f"Document {document_id} has no document type; filing it needs one.",
                )
            if retype and type_id in taxonomy.sealed_types and current is not None:
                raise WriteRefused(
                    "DACC-WR-006",
                    f"{document_type} is a sealed type; only a document with no type can be "
                    "given it. Leave a note instead.",
                )
            if retype and current in taxonomy.sealed_types:
                raise WriteRefused(
                    "DACC-WR-007",
                    f"Document {document_id} has a sealed type and is never retyped. Leave a "
                    "note instead.",
                )
            return current, retype

        doc = await self._writable(document_id, taxonomy)
        current_type, retype = type_rules(doc)
        if retype:
            marker, retries = await self._extraction_fields(taxonomy)
            refusal = WriteRefused(
                "DACC-WR-018",
                f"Document {document_id} has already been sent for extraction and is not "
                "retyped. Leave a note instead, and a person will retype it.",
            )
            if self._extracted(doc, marker, retries):
                raise refusal
            # Read again immediately before the change, and judge it all again on what
            # Paperless holds now: the extractor or a person may have changed it.
            doc = await self._read_for_write(document_id)
            self._check_document(doc, document_id, taxonomy)
            current_type, retype = type_rules(doc)
            if retype and self._extracted(doc, marker, retries):
                raise refusal

        old_correspondent = doc.get("correspondent")
        applied: list[dict[str, Any]] = []
        try:
            if retype:
                await self._bulk_edit(
                    document_id,
                    "set_document_type",
                    {"document_type": type_id},
                    lambda d: d.get("document_type") == type_id,
                )
                applied.append(
                    {
                        "document_id": document_id,
                        "field": "document_type",
                        "old": taxonomy.document_types.get(current_type) if current_type else None,
                        "new": taxonomy.document_types.get(type_id or 0),
                    }
                )
            if correspondent_id is not None and correspondent_id != old_correspondent:
                await self._bulk_edit(
                    document_id,
                    "set_correspondent",
                    {"correspondent": correspondent_id},
                    lambda d: d.get("correspondent") == correspondent_id,
                )
                applied.append(
                    {
                        "document_id": document_id,
                        "field": "correspondent",
                        "old": _correspondent_name(taxonomy, old_correspondent),
                        "new": _correspondent_name(taxonomy, correspondent_id),
                    }
                )
            if note is not None and not self._has_note(doc, note):
                await self._client.post(
                    f"/api/documents/{int(document_id)}/notes/", {"note": note}
                )
                applied.append({"document_id": document_id, "field": "note"})
            # Last, so a call that fails part-way leaves the document in the inbox. Every
            # `inbox` variant goes; the one `claude-filed` tag is added.
            filed = min(taxonomy.filed_tags)
            await self._bulk_edit(
                document_id,
                "modify_tags",
                {"add_tags": [filed], "remove_tags": sorted(taxonomy.inbox_tags)},
                lambda d: (
                    filed in (d.get("tags") or [])
                    and not taxonomy.inbox_tags & set(d.get("tags") or [])
                ),
            )
            applied.append(
                {
                    "document_id": document_id,
                    "field": "tags",
                    "added": [taxonomy.tags[filed]],
                    "removed": sorted(
                        {
                            taxonomy.tags[t]
                            for t in doc.get("tags") or []
                            if t in taxonomy.inbox_tags
                        }
                    ),
                }
            )
        except PaperlessError as error:
            raise PartialWrite(
                await self._stopped(document_id, error, taxonomy), applied
            ) from None
        try:
            document = await self.get_document(document_id)
        except (PaperlessError, DocumentNotFound) as error:
            # Every change landed; only the read-back failed. Say so, and keep the record.
            raise PartialWrite(
                f"Document {document_id} was filed, but reading it back failed: {error} "
                "The changes listed in the audit were made; check it in Paperless.",
                applied,
            ) from None
        return {"document": document, "changes": applied}

    async def _stopped(self, document_id: int, error: PaperlessError, taxonomy: Taxonomy) -> str:
        """The part-way error: the document as Paperless now holds it, read again."""
        head = f"Filing document {document_id} stopped part-way: {error}"
        try:
            now = await self._read_for_write(document_id)
        except Exception:
            return f"{head} Its state could not be read again; check it before filing again."
        doc_type = now.get("document_type")
        tags = sorted(taxonomy.tags.get(t, f"(tag {t})") for t in now.get("tags") or [])
        return (
            f"{head} Paperless now holds document type "
            f"{taxonomy.document_types.get(doc_type) if doc_type else 'none'}, correspondent "
            f"{_correspondent_name(taxonomy, now.get('correspondent')) or 'none'} and tags "
            f"{', '.join(tags) or 'none'}. "
            + (
                "Check it again in a few minutes before filing it again."
                if isinstance(error, PaperlessUnconfirmed)
                else "Filing it again is safe."
            )
        )

    # @spec DACC-WR-001, DACC-WR-004, DACC-WR-005, DACC-WR-012, DACC-WR-013, DACC-WR-019
    async def add_note(self, document_id: int, text: str) -> dict[str, Any]:
        text = _check_note(text)
        taxonomy = await self._taxonomy()
        doc = await self._writable(document_id, taxonomy)
        if self._has_note(doc, text):
            return {"note_added": False}
        await self._client.post(f"/api/documents/{int(document_id)}/notes/", {"note": text})
        return {"note_added": True}

    # -- propose_changes, apply_changes -------------------------------------------------

    # @spec DACC-WR-027, DACC-WR-030, DACC-WR-034, DACC-WR-038
    @staticmethod
    def _structure(raw: Any, *, plan: bool) -> list[tuple[int, dict[str, Any]]]:
        """The call's entries, numbered from 1, once their shape is right. Reads nothing."""
        if not isinstance(raw, list) or not raw:
            raise InvalidArgument("Give at least one entry.")
        if len(raw) > MAX_PLAN:
            raise InvalidArgument(f"A call names at most {MAX_PLAN} documents.")
        allowed = PLAN_KEYS if plan else ENTRY_KEYS
        seen: set[int] = set()
        entries = []
        for position, item in enumerate(raw, 1):
            if not isinstance(item, dict):
                raise _entry_error(position, "is not an object.")
            if set(item) - allowed:
                raise _entry_error(
                    position, f"carries a key other than {', '.join(sorted(allowed))}."
                )
            ident = item.get("id")
            if not isinstance(ident, int) or isinstance(ident, bool) or ident < 1:
                raise _entry_error(position, "needs a document id.")
            if ident in seen:
                raise _entry_error(position, "names a document an earlier entry names.")
            seen.add(ident)
            if plan and (
                not isinstance(item.get("expected_modified"), str) or not item["expected_modified"]
            ):
                raise _entry_error(position, "lacks the expected_modified of its document.")
            created, fields = item.get("created"), item.get("fields")
            if created is None and fields is None:
                raise _entry_error(position, "gives neither a created date nor field values.")
            if created is not None and not _is_date(created):
                raise _entry_error(position, "gives a created that is not a YYYY-MM-DD date.")
            if fields is not None:
                if not isinstance(fields, dict) or not fields:
                    raise _entry_error(position, "gives fields that are not a non-empty object.")
                for name in fields:
                    if not isinstance(name, str):
                        raise _entry_error(position, "names a custom field that is not text.")
                    if name.strip().casefold() in BOOKKEEPING_FIELDS:
                        raise _entry_error(position, "names a field this server never changes.")
            entries.append((position, item))
        return entries

    # @spec DACC-WR-034, DACC-WR-038, DACC-VAL-001, DACC-VAL-002
    async def _intend(
        self, structured: Sequence[tuple[int, dict[str, Any]]], taxonomy: Taxonomy
    ) -> tuple[Taxonomy, list[_Entry]]:
        """Resolve each entry's field names and check its values; still no document read."""
        entries = []
        for position, item in structured:
            intended: list[tuple[CustomField, Any]] = []
            for name, value in (item.get("fields") or {}).items():
                taxonomy, field = await self._resolving(taxonomy, lambda t: t.field(name))  # noqa: B023
                if field.name.casefold() in BOOKKEEPING_FIELDS:
                    raise _entry_error(position, "names a field this server never changes.")
                if any(field.id == f.id for f, _ in intended):
                    raise _entry_error(position, f"names {field.name} twice.")
                intended.append((field, _check_value(position, field, value)))
            entries.append(
                _Entry(
                    position=position,
                    id=item["id"],
                    expected_modified=item.get("expected_modified"),
                    created=item.get("created"),
                    fields=tuple(intended),
                )
            )
        return taxonomy, entries

    # @spec DACC-WR-028, DACC-WR-029, DACC-WR-033, DACC-WR-035, DACC-WR-036, DACC-WR-041
    async def _checked(
        self, entry: _Entry, taxonomy: Taxonomy, *, expected_modified: bool
    ) -> dict[str, Any]:
        """Read the document an entry names and apply the tests in DACC-WR-036's order.

        Nothing is compared with a stored value here, and no inbox test applies.
        """

        def refuse(rule: str, reason: str) -> WriteRefused:
            return WriteRefused(
                rule,
                f"Entry {entry.position} (document {entry.id}) was refused under {rule}: {reason}",
            )

        try:
            doc = await self._read_for_write(entry.id, CHANGE_FIELDS)
        except DocumentNotFound:
            raise refuse("DACC-WR-005", "no document with that id exists.") from None
        if doc.get("document_type") in taxonomy.excluded_types:
            # The same words as for an id that does not exist.
            raise refuse("DACC-WR-005", "no document with that id exists.")
        if _private(doc, taxonomy):
            raise refuse("DACC-WR-004", "the document is private.")
        kind = doc.get("document_type")
        if kind is None:
            raise refuse("DACC-WR-033", "the document has no document type.")
        if kind in taxonomy.sealed_types:
            raise refuse("DACC-WR-033", "the document has a sealed type.")
        if _holds_document_link(doc, taxonomy):
            # Every held value is re-sent (DACC-WR-024), and Paperless re-applies a re-sent
            # link to each linked document: it changes documents this call never checked.
            raise refuse(
                "DACC-WR-033",
                "the document holds a document link value (Related Documents); writing it "
                "would also change every document it links to.",
            )
        if expected_modified and doc.get("modified") != entry.expected_modified:
            raise refuse("DACC-WR-023", "the document changed since the preview.")
        return doc

    # @spec DACC-WR-022, DACC-WR-039
    def _difference(self, entry: _Entry, doc: Mapping[str, Any]) -> _Difference:
        """What the entry would change in the document as it was read."""
        stored_created = str(doc["created"])[:10] if doc.get("created") else None
        created = None
        if entry.created is not None and entry.created != stored_created:
            created = (stored_created, entry.created)
        held = {e.get("field"): e.get("value") for e in doc.get("custom_fields") or []}
        fields = []
        for field, intended in entry.fields:
            stored = None
            if field.id in held and not _is_empty(held[field.id]):
                stored = self._value(field, held[field.id])
            if stored != intended:
                fields.append((field, stored, intended))
        return _Difference(created, tuple(fields))

    # @spec DACC-TOOL-013, DACC-WR-031
    async def propose_changes(self, changes: Any) -> dict[str, Any]:
        structured = self._structure(changes, plan=False)
        taxonomy = await self._taxonomy()
        taxonomy, entries = await self._intend(structured, taxonomy)
        plan: list[dict[str, Any]] = []
        diff: list[dict[str, Any]] = []
        for entry in entries:
            doc = await self._checked(entry, taxonomy, expected_modified=False)
            modified = doc.get("modified")
            if not isinstance(modified, str) or not modified:
                raise PaperlessError("Paperless did not return a modified time for a document.")
            plan.append(entry.plan(modified))
            difference = self._difference(entry, doc)
            if difference.created or difference.fields:
                diff.append(difference.render(entry))
        return {"plan": plan, "diff": diff}

    @staticmethod
    def _patch_body(
        entry: _Entry, doc: Mapping[str, Any], difference: _Difference
    ) -> dict[str, Any]:
        """The one PATCH for a document: only `created` and `custom_fields`.

        Paperless replaces the whole custom-field list, so every value the document holds
        is sent again exactly as stored, and a field it lacks is added with its value.
        """
        body: dict[str, Any] = {}
        if difference.created:
            body["created"] = entry.created
        if difference.fields:
            new = {f.id: _stored_form(f, intended) for f, _, intended in difference.fields}
            sent = []
            for held in doc.get("custom_fields") or []:
                field_id = held.get("field")
                sent.append({"field": field_id, "value": new.pop(field_id, held.get("value"))})
            sent.extend({"field": field_id, "value": value} for field_id, value in new.items())
            body["custom_fields"] = sent
        return body

    def _correction_note(self, names: Sequence[str]) -> str:
        head = f"Corrected by {WRITER_USERNAME} on {self._today().isoformat()} (UTC): "
        for shown in range(len(names), -1, -1):
            text = head + ", ".join(names[:shown])
            if shown < len(names):
                text += f"{' ' if shown else ''}and {len(names) - shown} more"
            if len(text) <= MAX_NOTE:
                return text
        return head  # unreachable: the head alone is short

    # @spec DACC-TOOL-014, DACC-WR-022, DACC-WR-023, DACC-WR-024, DACC-WR-025, DACC-WR-026
    # @spec DACC-WR-032, DACC-WR-037, DACC-WR-040, DACC-WR-014
    async def apply_changes(self, plan: Any) -> dict[str, Any]:
        structured = self._structure(plan, plan=True)
        taxonomy = await self._taxonomy()
        taxonomy, entries = await self._intend(structured, taxonomy)
        # Every document is read and checked before any is written.
        for entry in entries:
            await self._checked(entry, taxonomy, expected_modified=True)
        results: list[dict[str, Any]] = []
        for index, entry in enumerate(entries):
            try:
                doc = await self._read_for_write(entry.id, CHANGE_FIELDS)
            except (PaperlessError, DocumentNotFound) as error:
                if not any(r["fields_changed"] for r in results):
                    # @spec DACC-WR-041: no document has been written yet, so this is still
                    # the check: not found is a missing id, any other failure the plain error.
                    if isinstance(error, DocumentNotFound):
                        raise _refusal(
                            entry, "DACC-WR-005", "no document with that id exists."
                        ) from None
                    raise
                raise await self._stopped_apply(
                    entries, results, index, f"reading it failed: {error}"
                ) from None
            if doc.get("modified") != entry.expected_modified:
                raise await self._stopped_apply(
                    entries, results, index, "it changed after the check."
                )
            difference = self._difference(entry, doc)
            names = difference.names()
            if not names:
                results.append({"id": entry.id, "fields_changed": [], "note_added": False})
                continue
            attempt = _Attempt(entry, difference, names, self._correction_note(names))
            attempt.note_held = self._has_note(doc, attempt.note)
            try:
                # `fields` lists exactly the keys written. Paperless 3.4.2 builds the PATCH's
                # input serializer through it as well as the answer, so a key it left out
                # would be silently not written (`fields=id` made every apply a no-op), and
                # leaving it off returns the whole document, `content` included. The answer
                # (only the written fields) is discarded.
                body = self._patch_body(entry, doc, difference)
                await self._client.patch(
                    f"/api/documents/{entry.id}/", body, {"fields": ",".join(body)}
                )
                attempt.patched = True
                if not attempt.note_held:
                    await self._client.post(
                        f"/api/documents/{entry.id}/notes/", {"note": attempt.note}
                    )
            except PaperlessError as error:
                raise await self._stopped_apply(
                    entries, results, index, f"{error}", attempt
                ) from None
            results.append(
                {"id": entry.id, "fields_changed": names, "note_added": not attempt.note_held}
            )
        return {"documents": results}

    async def _stopped_apply(
        self,
        entries: Sequence[_Entry],
        results: Sequence[Mapping[str, Any]],
        index: int,
        why: str,
        attempt: _Attempt | None = None,
    ) -> PartialWrite:
        """The error for a stop: which documents changed, and the failed one as it now is.

        Fields are named, never valued.
        """
        entry = entries[index]
        done = [r for r in results if r["fields_changed"]]
        changed = [r["id"] for r in done]
        untouched = [e.id for e in entries if e.id not in changed and e.id != entry.id]
        applied: list[dict[str, object]] = [
            {"document_id": r["id"], "fields": r["fields_changed"], "note": r["note_added"]}
            for r in done
        ]
        state = "none of its fields or its note were applied by this call."
        if attempt is not None:
            fields: list[str] = []
            note = False
            try:
                now = await self._read_for_write(entry.id, CHANGE_FIELDS)
            except (PaperlessError, DocumentNotFound):
                state = "it could not be read again; check it in Paperless."
                # Whether the PATCH landed is not known, so nothing is claimed as applied.
                fields = []
            else:
                left = set(attempt.names) & self._difference(entry, now).names_set()
                fields = [n for n in attempt.names if n not in left]
                note = not attempt.note_held and self._has_note(now, attempt.note)
                state = (
                    f"fields applied: {', '.join(fields) or 'none'}; "
                    f"note: {'added' if note else 'not added'}."
                )
            if fields or note:
                applied.append({"document_id": entry.id, "fields": fields, "note": note})
        return PartialWrite(
            f"Entry {entry.position} (document {entry.id}) stopped the call: {why} "
            f"Changed: {_ids_text(changed)}. Not changed: {_ids_text(untouched)}. "
            f"Document {entry.id}: {state}",
            applied,
        )

    # @spec DACC-WR-015, DACC-WR-016, DACC-WR-020
    async def add_correspondent(self, name: str) -> dict[str, Any]:
        name = name.strip()
        if not name:
            raise InvalidArgument("A correspondent name cannot be empty.")
        if len(name) > MAX_CORRESPONDENT_NAME:
            raise InvalidArgument(
                f"A correspondent name is at most {MAX_CORRESPONDENT_NAME} characters."
            )
        if any(unicodedata.category(c) == "Cc" for c in name):
            raise InvalidArgument("A correspondent name cannot contain a control character.")
        taxonomy = await self._taxonomy(refresh=True)
        for existing in taxonomy.correspondents.values():
            if existing.casefold() == name.casefold():
                raise InvalidArgument(f"A correspondent named {existing!r} already exists.")
        # Unowned, so every identity sees it; matching off, so Paperless never assigns it.
        created = await self._client.post(
            "/api/correspondents/",
            {"name": name, "owner": None, "matching_algorithm": MATCH_NONE},
        )
        # The held list no longer has every correspondent: the new name must resolve at once.
        self._lookups = None
        try:
            corr_id = int(created["id"])
        except (TypeError, KeyError, ValueError):
            raise PaperlessError(
                f"Paperless answered the creation of {name!r} with an unexpected body; check "
                "in Paperless whether it was created."
            ) from None
        # @spec DACC-AUD-008: recorded whatever happens next, since it exists now.
        audit: dict[str, object] = {"created_correspondent": {"id": corr_id, "name": name}}
        try:
            stored = await self._client.get(f"/api/correspondents/{corr_id}/")
        except PaperlessError as error:
            raise PartialWrite(
                f"Correspondent {name!r} was created as {corr_id}, but reading it back "
                f"failed: {error} Check in Paperless that it is unowned with matching off.",
                [],
                audit=audit,
            ) from None
        if stored.get("owner") is not None or stored.get("matching_algorithm") != MATCH_NONE:
            raise WriteRefused(
                "DACC-WR-015",
                f"Paperless created correspondent {corr_id} owned or with automatic matching "
                "on; correct it in Paperless before using it.",
                audit=audit,
            )
        return {"id": corr_id, "name": str(stored.get("name", name))}


def _check_view_date(value: str | None) -> str | None:
    day = (value or "")[:10]
    try:
        if not _DATE.fullmatch(day):
            return None
        date.fromisoformat(day)
    except ValueError:
        return None
    return day


class _Figures:
    def __init__(self) -> None:
        self.values: list[Decimal | int] = []
        self.empty = 0
        self.review = 0

    def add(self, value: Decimal | int, needs_review: bool) -> None:
        self.values.append(value)
        self.review += needs_review

    def render(self, kind: str) -> dict[str, Any]:
        """Figures for a field of data type `kind`; decimals are summed exactly."""

        def show(value: Decimal | int | None) -> Any:
            if value is None or kind == "integer":
                return value
            return _amount(Decimal(value)) if kind == "monetary" else float(value)

        total: Decimal | int = sum(self.values, 0 if kind == "integer" else Decimal(0))
        return {
            "sum": show(total),
            "count": len(self.values),
            "min": show(min(self.values, default=None)),
            "max": show(max(self.values, default=None)),
            "documents_empty": self.empty,
            "needs_review": self.review,
        }


def _refusal(entry: _Entry, rule: str, reason: str) -> WriteRefused:
    return WriteRefused(
        rule, f"Entry {entry.position} (document {entry.id}) was refused under {rule}: {reason}"
    )


def _ids_text(ids: Sequence[int]) -> str:
    return ", ".join(str(i) for i in ids) or "none"


def _entry_error(position: int, message: str) -> InvalidArgument:
    return InvalidArgument(f"Entry {position} {message}")


def _is_date(value: Any) -> bool:
    try:
        return (
            isinstance(value, str)
            and bool(_DATE.fullmatch(value))
            and bool(date.fromisoformat(value))
        )
    except ValueError:
        return False


# @spec DACC-WR-038, DACC-VAL-001, DACC-VAL-002
def _check_value(position: int, field: CustomField, value: Any) -> Any:
    """An intended value, in the form the server returns for the field's type.

    Errors name the entry and the field, never the value.
    """

    def bad(why: str) -> InvalidArgument:
        return _entry_error(position, f"gives a value for {field.name} that {why}")

    kind = field.data_type
    if value is None:
        raise bad("is null; a value is never cleared.")
    if isinstance(value, str) and len(value) > MAX_STRING:
        raise bad(f"is longer than {MAX_STRING} characters.")
    fits: bool
    if kind == "string" and isinstance(value, str) and len(value) > MAX_FIELD_STRING:
        raise bad(f"is longer than the {MAX_FIELD_STRING} characters Paperless keeps for it.")
    if kind == "url" and isinstance(value, str) and len(value) > MAX_FIELD_URL:
        raise bad(f"is longer than the {MAX_FIELD_URL} characters Paperless keeps for it.")
    if kind in ("string", "longtext", "url"):
        fits = isinstance(value, str)
    elif kind == "integer":
        fits = isinstance(value, int) and not isinstance(value, bool)
        fits = fits and INT32[0] <= value <= INT32[1]
    elif kind == "float":
        fits = isinstance(value, (int, float)) and not isinstance(value, bool)
        fits = fits and math.isfinite(value)
    elif kind == "boolean":
        fits = isinstance(value, bool)
    elif kind == "date":
        fits = _is_date(value)
    elif kind == "monetary":
        fits = (
            isinstance(value, dict)
            and set(value) == {"amount", "currency"}
            and isinstance(value["amount"], str)
            and bool(re.fullmatch(r"-?\d+\.\d{2}", value["amount"]))
            and (
                value["currency"] is None
                or (
                    isinstance(value["currency"], str)
                    and bool(re.fullmatch(r"[A-Z]{3}", value["currency"]))
                )
            )
        )
    elif kind == "select":
        fits = isinstance(value, str) and value in field.options.values()
    elif kind == "documentlink":
        # Paperless also writes the reverse link onto each linked document, which would
        # change documents the call never checked.
        raise bad("is for a document link field, which this server does not write.")
    else:
        raise bad("is for a data type this server does not write.")
    if not fits:
        raise bad(f"does not fit its {kind} data type or the form this server returns for it.")
    return value


def _stored_form(field: CustomField, value: Any) -> Any:
    """The value as Paperless stores it, from the form the server returns."""
    if field.data_type == "monetary":
        return f"{value['currency'] or ''}{value['amount']}"
    if field.data_type == "select":
        return next(ident for ident, label in field.options.items() if label == value)
    return value


# @spec DACC-WR-033, DACC-WR-024
def _holds_document_link(doc: Mapping[str, Any], taxonomy: Taxonomy) -> bool:
    """Whether the document holds a non-empty document link value.

    Only a document link holds a list, so a list also counts when the field's type is not
    known to this identity. An empty or null link is re-sent harmlessly.
    """
    for held in doc.get("custom_fields") or []:
        value = held.get("value")
        field = taxonomy.fields.get(held.get("field"))
        if isinstance(value, list) and value:
            return True
        if field is not None and field.data_type == "documentlink" and value:
            return True
    return False


def _private(doc: Mapping[str, Any], taxonomy: Taxonomy) -> bool:
    tags = set(doc.get("tags") or [])
    # A tag this identity cannot see could be a `private` it cannot recognise.
    return bool(taxonomy.private_tags & tags or tags - set(taxonomy.tags))


def _not_found(document_id: int) -> DocumentNotFound:
    """One message for a missing document and an excluded one: neither exists here."""
    return DocumentNotFound(f"No document with id {document_id}.")


def _note_author(note: Mapping[str, Any]) -> str | None:
    user = note.get("user")
    return str(user["username"]) if isinstance(user, dict) and "username" in user else None


# @spec DACC-WR-013
def _check_note(text: str) -> str:
    if not text.strip():
        raise InvalidArgument("A note cannot be empty.")
    if len(text) > MAX_NOTE:
        raise InvalidArgument(f"A note is at most {MAX_NOTE} characters.")
    return text
