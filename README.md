# paperless-mcp

[![License: MIT](https://img.shields.io/badge/license-MIT-10B981)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/chaosbit-dev/paperless-mcp/build-push.yml?branch=main&label=CI)](https://github.com/chaosbit-dev/paperless-mcp/actions/workflows/build-push.yml)
[![Version](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Fchaosbit-dev%2Fpaperless-mcp%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&prefix=v)](pyproject.toml)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fchaosbit-dev%2Fpaperless-mcp%2Fmain%2Fpyproject.toml)](pyproject.toml)
[![Coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fchaosbit-dev.github.io%2Fpaperless-mcp%2Fcoverage.json)](.github/workflows/coverage.yml)

An MCP server for [Paperless-ngx](https://docs.paperless-ngx.com/). It lets a Claude session
find documents and read their extracted custom fields — amounts, dates, providers — without
returning document text, and, on a separate endpoint, file documents from the inbox and
correct their `created` dates and custom-field values.

- Each caller acts as their own Paperless user. The server can see only what that user can.
- Five read tools: `list_schema`, `search_documents`, `get_document`, `summarize_field`,
  `run_saved_view`.
- Five write-endpoint tools, offered only at `/mcp/write` to a caller with a `write` identity:
  `file_document` (set an inbox document's type and correspondent, leave a note, and swap its
  `inbox` tag for `claude-filed`), `add_correspondent` and `add_note`; and
  `propose_changes` / `apply_changes`, which correct `created` and custom-field values on up
  to 100 documents, filed or not. `propose_changes` changes nothing and returns a `plan` (each
  document's `modified` and the intended values) and a `diff`; `apply_changes` takes the plan
  back, reads and checks every document first, refuses the call if any document changed since
  the preview, then writes one document at a time and leaves a note naming the fields changed.
  The server refuses any write outside that: no private or excluded document, no untyped or
  sealed-type document for a correction, no correction of a document holding a document
  link (Related Documents) value (Paperless would re-write the link onto every linked
  document), no retype of a document already sent for extraction
  or of a sealed type, no `Extraction` or `Extraction Retries` change, and no tag but
  `inbox` and `claude-filed`.
- Documents tagged `private`, and documents with no type, are returned as metadata only.
  Configured document types are left out entirely.
- Served over streamable HTTP at `/mcp` (and `/mcp/write` while a write identity is
  configured), behind Cloudflare Access; the Access JWT is re-validated in-process.

## Design and specs

The design and the EARS specs are kept in a separate, private specification repository,
under the segment `document-access` (prefix `DACC`). Code and tests here cite those specs as
`@spec DACC-…`, so a citation is a pointer to the requirement a line implements even when the
spec itself isn't public.

## Configuration

Environment variables, all prefixed `PAPERLESS_MCP_`:

| Variable | Meaning |
|---|---|
| `PAPERLESS_URL` | Base URL the server calls Paperless on. |
| `PAPERLESS_UI_URL` | Base URL used to build the document links it returns. |
| `ACCESS_TEAM_DOMAIN` | Cloudflare Access team domain, e.g. `team.cloudflareaccess.com`. |
| `ACCESS_AUDIENCE` | The Access application's audience tag. |
| `IDENTITIES` | JSON list of `{"email", "token_env", "mode"}`. `token_env` names the environment variable holding that caller's Paperless token; `mode` is `read` (served at `/mcp`) or `write` (served at `/mcp/write`). An email may hold one identity of each mode. |
| `EXCLUDED_DOCUMENT_TYPES` | JSON list of document type names left out of every result. Default `["School Record"]`. |
| `SEALED_DOCUMENT_TYPES` | JSON list of document type names a write may give only to an untyped document, and never change. Default `["Credit Report"]`. |
| `ALLOWED_HOSTS` | JSON list of `Host` values the MCP endpoint answers to. |
| `HOST`, `PORT` | Listen address. Default `0.0.0.0:8000`. |

The server refuses to start, and exits non-zero, when the identity map is unusable, when a
`read` identity holds more than view permissions in Paperless (a `write` identity may also
hold `change_document`, `add_correspondent` and `add_note`, and nothing else), or when the
`private` tag or an excluded or sealed document type does not exist. With a `write`
identity, the `inbox` and `claude-filed` tags and the `Extraction` and `Extraction Retries`
custom fields must exist too. It re-checks permissions hourly and exits if they have grown.

Each tool call writes one JSON audit line to stdout: who called, which Paperless user it
acted as, the tool, the document ids returned. Never a value, a title, a search string or a
note's text. A write call's line also lists each change made (by name), the rule that refused
it, or the correspondent it created.
A call refused before a tool runs (an unknown tool, arguments that do not fit the schema) writes
the same line with the error class.

## Image

`build-push.yml` publishes `ghcr.io/chaosbit-dev/paperless-mcp` (a public package) on every
push to `main`, and only after `ci.yml` passes on that commit. It holds no stored secret: it
pushes with the run's own `GITHUB_TOKEN`, signs the image keyless with the run's GitHub OIDC
identity, and attests an SBOM and build provenance. A pull request only builds the image. The
`cosign verify` command is at the top of the workflow.

## Development

```sh
uv sync
uv run ruff check .
uv run mypy src
uv run pytest -q
```

## License

[MIT](LICENSE)
