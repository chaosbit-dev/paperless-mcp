"""An in-memory Paperless-ngx API (v9) for tests.

It filters for real, so a test asserts on what Paperless *returned* rather than on the
parameter strings the server chose. Two behaviours are deliberately stricter or truer than
a convenient fake would be:

- An unknown query parameter is an `AssertionError`. Real Paperless ignores unknown
  parameters and returns everything, which turns a mistyped constraint into a silent
  widening. Every parameter accepted here was confirmed against Paperless 3.4.2.
- A custom field that is attached with no value matches `exists` and `isnull`, as it does
  in Paperless.
- A write is held to the same standard: an unknown body key, or a bulk-edit method other
  than the three filing methods, is an `AssertionError`. The write routes, their body keys
  and their permission checks follow Paperless 3.4.2 (`documents/views.py` BulkEditView and
  the `notes` action, `documents/serialisers.py` BulkEditSerializer and
  OwnedObjectSerializer.create).
- The document PATCH (`created` and `custom_fields`, under `change_document`) follows 3.4.2
  (`documents/views.py` DocumentViewSet.get_serializer and update, `documents/serialisers.py`
  DynamicFieldsModelSerializer and CustomFieldInstanceSerializer, `documents/bulk_edit.py`
  reflect_doclinks): `custom_fields` replaces the document's whole list, so a value left out
  of it is gone; a `fields` query parameter trims the *input* as well as the answer, so a
  field it leaves out is silently not written while `modified` still moves; a string value
  over 128 characters or an integer outside int32 is a 400; and a document link value sent
  moves the `modified` of every linked document (the fake does not write the back-link).
  `modified` moves only on that PATCH and through `touch`: whether a note or a bulk edit
  moves it in Paperless is unverified, so the fake does not model it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2

if TYPE_CHECKING:
    from collections.abc import Callable

CONTENT_SENTINEL = "SECRET-BODY-TEXT"

TAXONOMY_PARAMS = {"page", "page_size", "ordering"}
DOCUMENT_PARAMS = {
    "page",
    "page_size",
    "ordering",
    "fields",
    "query",
    "title__icontains",
    "tags__id__all",
    "tags__id__none",
    "tags__id__in",
    "document_type__id__in",
    "document_type__id__none",
    "document_type__isnull",
    "correspondent__id__in",
    "correspondent__isnull",
    "created__date__gte",
    "created__date__lte",
    "created__date__gt",
    "created__date__lt",
    "added__date__gte",
    "added__date__lte",
    "custom_field_query",
}
ORDERINGS = {"created", "-created", "added", "-added"}

BULK_EDIT_KEYS = {"documents", "method", "parameters"}
# The filing methods and their parameters; Paperless has others the server must never use.
BULK_EDIT_METHODS = {
    "set_document_type": {"document_type"},
    "set_correspondent": {"correspondent"},
    "modify_tags": {"add_tags", "remove_tags"},
}
NOTE_KEYS = {"note"}
PATCH_KEYS = {"created", "custom_fields"}
CORRESPONDENT_KEYS = {"name", "owner", "matching_algorithm", "match", "is_insensitive"}
MATCH_NONE = 0
MATCH_AUTO = 6

VIEW_PERMISSIONS = [
    "view_document",
    "view_tag",
    "view_documenttype",
    "view_correspondent",
    "view_customfield",
    "view_savedview",
    "view_note",
    "view_uisettings",
]
WRITER_PERMISSIONS = [*VIEW_PERMISSIONS, "change_document", "add_correspondent", "add_note"]


@dataclass
class Request:
    path: str
    params: dict[str, str]
    token: str
    accept: str
    returned_ids: list[int] = field(default_factory=list)
    method: str = "GET"
    body: Any = None


@dataclass
class User:
    username: str
    is_superuser: bool = False
    permissions: list[str] = field(default_factory=lambda: list(VIEW_PERMISSIONS))


class FakePaperless:
    def __init__(self) -> None:
        self.users: dict[str, User] = {"tok-reader": User("claude-reader")}
        self.tags = {9: "private", 10: "needs-review", 11: "Tax 2025", 12: "Medical"}
        self.document_types = {
            1: "EOB",
            2: "Form 1098",
            3: "School Record",
            4: "Invoice",
            5: "Credit Report",
        }
        self.correspondents = {1: "Acme Health", 2: "Mortgage Servicer"}
        self.custom_fields: dict[int, tuple[str, str]] = {
            8: ("Extraction", "string"),
            9: ("Extraction Retries", "integer"),
            17: ("Patient Responsibility", "monetary"),
            18: ("Provider", "string"),
            19: ("Date of Service", "date"),
            20: ("Page Count", "integer"),
            21: ("Claim Number", "string"),
        }
        # A custom field's `extra_data`, e.g. the options of a select field.
        self.field_extra: dict[int, dict[str, Any]] = {}
        self.saved_views: list[dict[str, Any]] = []
        self.documents: list[dict[str, Any]] = []
        self.requests: list[Request] = []
        # Set to "unreachable", "timeout" or an HTTP status to make every request fail.
        self.fail: str | int | None = None
        # Document filters Paperless stops honouring, as it does for a parameter it
        # does not know.
        self.ignored_params: set[str] = set()
        # Replaces the body of the permission read.
        self.ui_settings_body: Any = None
        # Fail only document list requests for this page number or later.
        self.fail_documents_from_page: int | None = None
        # Correspondent attributes beyond the name: owner and matching.
        self.correspondent_attrs: dict[int, dict[str, Any]] = {}
        # Fail one kind of write: a bulk-edit method name, "notes", "correspondents", "patch" or
        # "patch:<document id>".
        # An HTTP status fails it unapplied; "applied-timeout" applies it, then times out.
        self.fail_writes: dict[str, int | str] = {}
        # From 3.5.0 a bulk edit is queued and answered before it is made: apply each one
        # only after this many more detail reads of its document. 0 is 3.4.2.
        self.bulk_edit_lag = 0
        self._queued: list[tuple[int, dict[str, Any]]] = []
        # Paperless ignoring the owner given on create (it defaults to the caller).
        self.create_ignores_owner = False
        # Called with (document id, how many times it has been read) after each detail read.
        self.after_detail_read: Callable[[int, int], None] | None = None
        # Answer a document's detail reads with this status from the given read on:
        # (status, first failing read number).
        self.fail_detail_reads: tuple[int, int] | None = None
        # Answer every single-correspondent read with this status.
        self.fail_correspondent_reads: int | None = None
        self._detail_reads: dict[int, int] = {}
        # The body of a failed write; a test sets one that echoes what was submitted.
        self.error_body: Any = {"detail": "error"}
        self._stamps = 0

    def _stamp(self) -> str:
        """A `modified` timestamp later than every one handed out before."""
        self._stamps += 1
        return f"2026-12-01T00:00:00.{self._stamps:06d}Z"

    def touch(self, doc_id: int) -> None:
        """Change a document's `modified`, as any change to it does."""
        self.document(doc_id)["modified"] = self._stamp()

    # -- building data -----------------------------------------------------------------

    def add_document(
        self,
        doc_id: int,
        title: str,
        *,
        document_type: int | None = 1,
        correspondent: int | None = None,
        tags: list[int] | None = None,
        created: str = "2026-03-01",
        fields: dict[int, Any] | None = None,
        notes: list[tuple[str, str]] | None = None,
        content: str = "",
    ) -> None:
        self.documents.append(
            {
                "id": doc_id,
                "title": title,
                "modified": self._stamp(),
                "content": f"{CONTENT_SENTINEL} {content}",
                "document_type": document_type,
                "correspondent": correspondent,
                "tags": list(tags or []),
                "created": created,
                "added": f"{created}T12:00:00Z",
                "owner": None,
                "notes": [
                    {
                        "id": 1000 * doc_id + i,
                        "note": text,
                        "created": f"{created}T12:00:00Z",
                        "user": {"id": 5, "username": username},
                    }
                    for i, (username, text) in enumerate(notes or [])
                ],
                "custom_fields": [{"field": k, "value": v} for k, v in (fields or {}).items()],
            }
        )

    def add_saved_view(
        self,
        view_id: int,
        name: str,
        rules: list[tuple[int, str | None]],
        *,
        sort_field: str = "created",
        sort_reverse: bool = True,
    ) -> None:
        self.saved_views.append(
            {
                "id": view_id,
                "name": name,
                "show_on_dashboard": False,
                "show_in_sidebar": True,
                "sort_field": sort_field,
                "sort_reverse": sort_reverse,
                "filter_rules": [{"rule_type": t, "value": v} for t, v in rules],
                "page_size": None,
                "display_mode": None,
                "display_fields": None,
                "owner": 2,
                "user_can_change": False,
            }
        )

    # -- what tests read back ----------------------------------------------------------

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    @property
    def document_requests(self) -> list[Request]:
        return [r for r in self.requests if r.path.startswith("/api/documents/")]

    @property
    def writes(self) -> list[Request]:
        return [r for r in self.requests if r.method != "GET"]

    def document(self, doc_id: int) -> dict[str, Any]:
        return next(d for d in self.documents if d["id"] == doc_id)

    def returned_document_ids(self) -> set[int]:
        """Every document id Paperless sent the server, across all requests."""
        return {i for r in self.requests for i in r.returned_ids}

    # -- request handling --------------------------------------------------------------

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.fail == "unreachable":
            raise httpx2.ConnectError("connection refused", request=request)
        if self.fail == "timeout":
            raise httpx2.ReadTimeout("timed out", request=request)
        if isinstance(self.fail, int):
            return httpx2.Response(self.fail, json={"detail": "error"})

        token = request.headers.get("authorization", "").removeprefix("Token ")
        params = dict(request.url.params)
        record = Request(request.url.path, params, token, request.headers.get("accept", ""))
        record.method = request.method
        if request.method != "GET":
            record.body = json.loads(request.content or b"null")
        self.requests.append(record)
        user = self.users.get(token)
        if user is None:
            return httpx2.Response(401, json={"detail": "Invalid token."})

        path = request.url.path
        if request.method in ("POST", "PATCH"):
            return self._write(request.method, path, record.body, user, request)
        assert request.method == "GET", f"fake Paperless has no {request.method} route {path}"
        if path == "/api/ui_settings/" and self.ui_settings_body is not None:
            return httpx2.Response(200, json=self.ui_settings_body)
        if path == "/api/ui_settings/":
            return httpx2.Response(
                200,
                json={
                    "user": {
                        "id": 7,
                        "username": user.username,
                        "is_superuser": user.is_superuser,
                    },
                    "settings": {},
                    "permissions": list(user.permissions),
                },
            )
        taxonomy: dict[str, list[dict[str, Any]]] = {
            "/api/tags/": [{"id": i, "name": n, "owner": None} for i, n in self.tags.items()],
            "/api/document_types/": [
                {"id": i, "name": n, "owner": None} for i, n in self.document_types.items()
            ],
            "/api/correspondents/": [self._correspondent(i) for i in self.correspondents],
            "/api/custom_fields/": [
                {
                    "id": i,
                    "name": n,
                    "data_type": t,
                    "extra_data": self.field_extra.get(i, {}),
                    "document_count": 0,
                }
                for i, (n, t) in self.custom_fields.items()
            ],
            "/api/saved_views/": self.saved_views,
        }
        if path in taxonomy:
            self._check_params(params, TAXONOMY_PARAMS)
            return self._page(taxonomy[path], params)
        if path == "/api/documents/":
            return self._list_documents(params, record)
        match = re.fullmatch(r"/api/correspondents/(\d+)/", path)
        if match:
            self._check_params(params, set())
            if self.fail_correspondent_reads is not None:
                return httpx2.Response(self.fail_correspondent_reads, json={"detail": "error"})
            if int(match[1]) not in self.correspondents:
                return httpx2.Response(404, json={"detail": "Not found."})
            return httpx2.Response(200, json=self._correspondent(int(match[1])))
        match = re.fullmatch(r"/api/documents/(\d+)/", path)
        if match:
            self._check_params(params, {"fields"})
            for doc in self.documents:
                if doc["id"] == int(match[1]):
                    record.returned_ids.append(doc["id"])
                    response = httpx2.Response(200, json=self._project(doc, params))
                    reads = self._detail_reads.get(doc["id"], 0) + 1
                    self._detail_reads[doc["id"]] = reads
                    failing = self.fail_detail_reads
                    if failing is not None and reads >= failing[1]:
                        return httpx2.Response(failing[0], json={"detail": "error"})
                    if self.after_detail_read is not None:
                        self.after_detail_read(doc["id"], reads)
                    self._run_queue(doc["id"])
                    return response
            return httpx2.Response(404, json={"detail": "Not found."})
        raise AssertionError(f"fake Paperless has no route {path}")

    def _correspondent(self, corr_id: int) -> dict[str, Any]:
        attrs = {"owner": None, "matching_algorithm": MATCH_NONE, "match": ""}
        attrs.update(self.correspondent_attrs.get(corr_id, {}))
        return {"id": corr_id, "name": self.correspondents[corr_id], **attrs}

    # -- writes ------------------------------------------------------------------------

    def _write(
        self, method: str, path: str, body: Any, user: User, request: httpx2.Request
    ) -> httpx2.Response:
        assert isinstance(body, dict), "Paperless write bodies are JSON objects"
        match = re.fullmatch(r"/api/documents/(\d+)/", path)
        if method == "PATCH":
            assert match, f"fake Paperless has no PATCH route {path}"
            return self._patch(int(match[1]), body, user, request)
        assert method == "POST", f"fake Paperless has no {method} route {path}"
        if path == "/api/documents/bulk_edit/":
            unknown = set(body) - BULK_EDIT_KEYS
            assert not unknown, f"bulk_edit body has unknown keys {unknown}"
            method = body["method"]
            assert method in BULK_EDIT_METHODS, f"the server must not use bulk_edit {method}"
            params = body["parameters"]
            assert set(params) == BULK_EDIT_METHODS[method], f"{method} parameters {params}"
            if "change_document" not in user.permissions:
                return httpx2.Response(403, text="Insufficient permissions")
            return self._apply(method, request, lambda: self._bulk_edit(body))
        match = re.fullmatch(r"/api/documents/(\d+)/notes/", path)
        if match:
            unknown = set(body) - NOTE_KEYS
            assert not unknown, f"note body has unknown keys {unknown}"
            # The notes action checks add_note globally and change_document on the document.
            if not {"add_note", "change_document"} <= set(user.permissions):
                return httpx2.Response(403, text="Insufficient permissions to create notes")
            doc = self.document(int(match[1]))
            return self._apply("notes", request, lambda: self._add_note(doc, body, user))
        if path == "/api/correspondents/":
            unknown = set(body) - CORRESPONDENT_KEYS
            assert not unknown, f"correspondent body has unknown keys {unknown}"
            if "add_correspondent" not in user.permissions:
                return httpx2.Response(403, json={"detail": "Permission denied."})
            return self._apply("correspondents", request, lambda: self._create(body, user))
        raise AssertionError(f"fake Paperless has no POST route {path}")

    def _patch(
        self, doc_id: int, body: dict[str, Any], user: User, request: httpx2.Request
    ) -> httpx2.Response:
        unknown = set(body) - PATCH_KEYS
        assert not unknown, f"document PATCH body has unknown keys {unknown}"
        assert body, "an empty document PATCH changes nothing"
        if "created" in body:
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(body["created"])), body["created"]
        if "custom_fields" in body:
            entries = body["custom_fields"]
            assert isinstance(entries, list), "custom_fields is a list of {field, value}"
            for entry in entries:
                assert isinstance(entry, dict) and set(entry) == {"field", "value"}, entry
                assert entry["field"] in self.custom_fields, f"no custom field {entry['field']}"
            fields = [e["field"] for e in entries]
            assert len(fields) == len(set(fields)), "a custom field is named twice"
        if "change_document" not in user.permissions:
            return httpx2.Response(403, text="Insufficient permissions")
        doc = self.document(doc_id)
        kind = f"patch:{doc_id}" if f"patch:{doc_id}" in self.fail_writes else "patch"
        params = dict(request.url.params)
        self._check_params(params, {"fields"})
        if "fields" in params:
            # DynamicFieldsModelSerializer drops every unlisted field from the input too.
            wanted = params["fields"].split(",")
            body = {k: v for k, v in body.items() if k in wanted}
        for entry in body.get("custom_fields", []):
            data_type = self.custom_fields[entry["field"]][1]
            value = entry["value"]
            if data_type == "string" and isinstance(value, str) and len(value) > 128:
                return httpx2.Response(400, json={"custom_fields": ["too long"]})
            if data_type == "integer" and isinstance(value, int) and not -(2**31) <= value < 2**31:
                return httpx2.Response(400, json={"custom_fields": ["out of range"]})
        return self._apply(kind, request, lambda: self._change(doc, body, params))

    def _change(
        self, doc: dict[str, Any], body: dict[str, Any], params: dict[str, str]
    ) -> httpx2.Response:
        if "created" in body:
            doc["created"] = body["created"]
        if "custom_fields" in body:
            # Whole-list replacement: a field left out is removed.
            doc["custom_fields"] = [dict(e) for e in body["custom_fields"]]
            for entry in body["custom_fields"]:
                if self.custom_fields[entry["field"]][1] == "documentlink":
                    # reflect_doclinks: each linked document gets the link back and moves.
                    for target in entry["value"] or []:
                        self.touch(target)
        # auto_now: `modified` moves even when `fields` left nothing to write.
        doc["modified"] = self._stamp()
        # Whole document, content included, unless `fields` trims it.
        return httpx2.Response(200, json=self._project(doc, params))

    def _apply(
        self, kind: str, request: httpx2.Request, apply: Callable[[], httpx2.Response]
    ) -> httpx2.Response:
        failure = self.fail_writes.get(kind)
        if isinstance(failure, int):
            return httpx2.Response(failure, json=self.error_body)
        response = apply()
        if failure == "applied-timeout":
            raise httpx2.ReadTimeout("timed out", request=request)
        return response

    def _bulk_edit(self, body: dict[str, Any]) -> httpx2.Response:
        params = body["parameters"]
        if body["method"] == "modify_tags":
            for tag in [*params["add_tags"], *params["remove_tags"]]:
                if tag not in self.tags:
                    return httpx2.Response(400, json={"add_tags": ["Some tags don't exist"]})
        if self.bulk_edit_lag:
            self._queued.append((self.bulk_edit_lag, body))
            return httpx2.Response(200, json={"result": "OK", "task_id": "task-1"})
        self._make_bulk_edit(body)
        return httpx2.Response(200, json={"result": "OK"})

    def _run_queue(self, doc_id: int) -> None:
        """One detail read of a document brings each edit queued for it one step closer."""
        waiting = []
        for left, body in self._queued:
            if doc_id not in body["documents"]:
                waiting.append((left, body))
            elif left > 1:
                waiting.append((left - 1, body))
            else:
                self._make_bulk_edit(body)
        self._queued = waiting

    def _make_bulk_edit(self, body: dict[str, Any]) -> None:
        params = body["parameters"]
        for doc_id in body["documents"]:
            doc = self.document(doc_id)
            if body["method"] == "set_document_type":
                doc["document_type"] = params["document_type"]
            elif body["method"] == "set_correspondent":
                doc["correspondent"] = params["correspondent"]
            else:
                kept = [t for t in doc["tags"] if t not in params["remove_tags"]]
                doc["tags"] = kept + [t for t in params["add_tags"] if t not in kept]

    @staticmethod
    def _add_note(doc: dict[str, Any], body: dict[str, Any], user: User) -> httpx2.Response:
        doc["notes"].append(
            {
                "id": 1000 * doc["id"] + len(doc["notes"]),
                "note": body["note"],
                "created": "2026-12-04T12:00:00Z",
                "user": {"id": 8, "username": user.username},
            }
        )
        return httpx2.Response(200, json=doc["notes"])

    def _create(self, body: dict[str, Any], user: User) -> httpx2.Response:
        # Paperless defaults the owner to the caller unless the request names one.
        owner = 8 if "owner" not in body or self.create_ignores_owner else body["owner"]
        if any(
            n == body["name"] and self._correspondent(i)["owner"] == owner
            for i, n in self.correspondents.items()
        ):
            return httpx2.Response(
                400, json={"error": "Object violates owner / name unique constraint"}
            )
        corr_id = max(self.correspondents, default=0) + 1
        self.correspondents[corr_id] = body["name"]
        self.correspondent_attrs[corr_id] = {
            "owner": owner,
            "matching_algorithm": body.get("matching_algorithm", MATCH_AUTO),
            "match": body.get("match", ""),
        }
        return httpx2.Response(201, json=self._correspondent(corr_id))

    @staticmethod
    def _check_params(params: dict[str, str], allowed: set[str]) -> None:
        unknown = set(params) - allowed
        assert not unknown, f"Paperless would silently ignore unknown parameters: {unknown}"

    @staticmethod
    def _page(items: list[dict[str, Any]], params: dict[str, str]) -> httpx2.Response:
        size = int(params.get("page_size", 25))
        page = int(params.get("page", 1))
        start = (page - 1) * size
        if page > 1 and start >= len(items):
            return httpx2.Response(404, json={"detail": "Invalid page."})
        chunk = items[start : start + size]
        more = start + size < len(items)
        return httpx2.Response(
            200,
            json={
                "count": len(items),
                "next": "next-page" if more else None,
                "previous": None,
                "all": [d["id"] for d in items],
                "results": chunk,
            },
        )

    def _list_documents(self, params: dict[str, str], record: Request) -> httpx2.Response:
        self._check_params(params, DOCUMENT_PARAMS)
        page = int(params.get("page", 1))
        if self.fail_documents_from_page is not None and page >= self.fail_documents_from_page:
            return httpx2.Response(500, json={"detail": "error"})

        docs = [d for d in self.documents if self._matches(d, params)]
        query = params.get("query")
        ordering = params.get("ordering")
        if ordering is not None:
            assert ordering in ORDERINGS, f"unsupported ordering {ordering}"
            key = ordering.lstrip("-")
            docs.sort(key=lambda d: (d[key], d["id"]), reverse=ordering.startswith("-"))
        elif query:
            docs.sort(key=lambda d: -self._score(d, query))

        projected = []
        for doc in docs:
            out = self._project(doc, params)
            if query:
                out["__search_hit__"] = {
                    "score": float(self._score(doc, query)),
                    "highlights": doc["content"][:80],
                    "note_highlights": None,
                    "rank": 0,
                }
            projected.append(out)
        return self._page_documents(projected, docs, params, record)

    def _page_documents(
        self,
        projected: list[dict[str, Any]],
        docs: list[dict[str, Any]],
        params: dict[str, str],
        record: Request,
    ) -> httpx2.Response:
        size = int(params.get("page_size", 25))
        page = int(params.get("page", 1))
        start = (page - 1) * size
        if page > 1 and start >= len(docs):
            return httpx2.Response(404, json={"detail": "Invalid page."})
        record.returned_ids.extend(d["id"] for d in docs[start : start + size])
        return httpx2.Response(
            200,
            json={
                "count": len(docs),
                "next": "next-page" if start + size < len(docs) else None,
                "previous": None,
                "all": [d["id"] for d in docs],
                "results": projected[start : start + size],
            },
        )

    @staticmethod
    def _project(doc: dict[str, Any], params: dict[str, str]) -> dict[str, Any]:
        if "fields" not in params:
            return dict(doc)
        wanted = params["fields"].split(",")
        return {k: v for k, v in doc.items() if k in wanted}

    @staticmethod
    def _score(doc: dict[str, Any], query: str) -> int:
        return (doc["content"] + " " + doc["title"]).lower().count(query.lower())

    def _matches(self, doc: dict[str, Any], params: dict[str, str]) -> bool:
        def ids(name: str) -> set[int]:
            return {int(x) for x in params[name].split(",") if x}

        def flag(name: str) -> bool:
            assert params[name] in {"true", "false"}, f"{name} must be true or false"
            return params[name] == "true"

        tags = set(doc["tags"])
        checks = {
            "query": lambda: self._score(doc, params["query"]) > 0,
            "title__icontains": lambda: params["title__icontains"].lower() in doc["title"].lower(),
            "tags__id__all": lambda: ids("tags__id__all") <= tags,
            "tags__id__none": lambda: not (ids("tags__id__none") & tags),
            "tags__id__in": lambda: bool(ids("tags__id__in") & tags),
            "document_type__id__in": lambda: doc["document_type"] in ids("document_type__id__in"),
            "document_type__id__none": lambda: (
                doc["document_type"] not in ids("document_type__id__none")
            ),
            "document_type__isnull": lambda: (
                (doc["document_type"] is None) == flag("document_type__isnull")
            ),
            "correspondent__id__in": lambda: doc["correspondent"] in ids("correspondent__id__in"),
            "correspondent__isnull": lambda: (
                (doc["correspondent"] is None) == flag("correspondent__isnull")
            ),
            "created__date__gte": lambda: doc["created"] >= params["created__date__gte"],
            "created__date__lte": lambda: doc["created"] <= params["created__date__lte"],
            "created__date__gt": lambda: doc["created"] > params["created__date__gt"],
            "created__date__lt": lambda: doc["created"] < params["created__date__lt"],
            "added__date__gte": lambda: doc["added"][:10] >= params["added__date__gte"],
            "added__date__lte": lambda: doc["added"][:10] <= params["added__date__lte"],
            "custom_field_query": lambda: self._field_query(
                doc, json.loads(params["custom_field_query"])
            ),
        }
        return all(
            check()
            for name, check in checks.items()
            if name in params and name not in self.ignored_params
        )

    def _field_query(self, doc: dict[str, Any], expr: list[Any]) -> bool:
        head = expr[0]
        if head in ("AND", "OR"):
            results = [self._field_query(doc, e) for e in expr[1]]
            return all(results) if head == "AND" else any(results)
        if head == "NOT":
            return not self._field_query(doc, expr[1])
        ref, op, value = expr
        if isinstance(ref, str):
            ref = next(i for i, (n, _) in self.custom_fields.items() if n == ref)
        assert ref in self.custom_fields, f"no custom field {ref}"
        attached = {f["field"]: f["value"] for f in doc["custom_fields"]}
        present = ref in attached
        actual = attached.get(ref)
        if op == "exists":
            return present == value
        if op == "isnull":
            return (actual is None) == value
        if actual is None:
            return False
        if self.custom_fields[ref][1] == "monetary":
            actual = Decimal(re.sub(r"^[A-Za-z]{3}", "", actual))
            value = Decimal(str(value))
        if op == "exact":
            return bool(actual == value)
        if op == "iexact":
            return str(actual).lower() == str(value).lower()
        if op == "icontains":
            return str(value).lower() in str(actual).lower()
        if op in ("gt", "gte", "lt", "lte"):
            return bool(
                {
                    "gt": actual > value,
                    "gte": actual >= value,
                    "lt": actual < value,
                    "lte": actual <= value,
                }[op]
            )
        raise AssertionError(f"fake Paperless does not implement operator {op}")
