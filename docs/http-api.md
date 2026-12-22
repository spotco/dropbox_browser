# HTTP API

The server is intended for a local browser UI, but its route contracts are also
used by the unit and Playwright tests. JSON responses use `Content-Type:
application/json` and no-store headers unless noted otherwise. Invalid routes,
paths, and parameters are returned as an HTML error page for normal browser
requests or a JSON error from the JSON endpoint handlers.

## Access and path rules

`LocalhostOnlyAccess` defaults to `true`. The server rejects non-loopback peers
even if it is bound with `--host 0.0.0.0`. To let a trusted machine on the
network open the app, set `LocalhostOnlyAccess` to `false` in
`config_local.json` and bind a reachable address, for example
`--host 0.0.0.0`. Do not change the default. The flag is not authentication
or TLS. A reachable server can write any file under the local Dropbox folder
through `POST /local-file` when the request also sends
`enable_write_dropbox=1`.

Remote-relative paths use `path_schema=2` for canonical values, or an explicit
`path_schema=1` only when migrating a legacy URL. Unversioned paths are
accepted only when v1 and v2 have the same interpretation; ambiguous legacy
percent and backslash spellings fail with HTTP 400. Newly generated links and
client requests send `path_schema=2`. The canonical spelling, percent rules,
and local/rclone boundaries are defined in
[Canonical paths](canonical-paths.md). Local paths are resolved with
`safe_join_local` and Windows name matching where needed.

## Page and file routes

| Method | Path | Purpose |
| --- | --- | --- |
| `GET`/`HEAD` | `/` | Render the page shell for the requested `path`; client-render mode fills the browse rows from the listing endpoint. |
| `GET`/`HEAD` | `/preview?path=&source=remote` | Durable media preview page for a supported remote image or video. The URL contains no HLS session id. |
| `GET`/`HEAD` | `/file?path=&source=` | Inline stream. `source=remote` uses rclone; `source=local` uses the safe local root. Supports ranges and `HEAD`. |
| `GET`/`HEAD` | `/download?path=&source=` | Same stream behavior with attachment disposition. |
| `GET`/`HEAD` | `/thumbnail?path=&source=` | Image PNG/JPEG poster, served via cloud thumbnails when available or ImageMagick fallback. |
| `POST` | `/thumbnails/prefetch` | Bounded JSON batch (`items`, max 25) that prefetches uncached Dropbox image thumbnails via `rclone backend thumbnails-batch`, coalescing with concurrent `GET /thumbnail` requests and respecting client disconnect cancellation. |
| `GET`/`HEAD` | `/video/endpoints/thumbnail?path=&source=` | Video JPEG poster, generated/cached by FFmpeg. |
| `GET` | `/logs?since=&since_upd=` | Incremental in-memory server log entries and in-place updates. |
| `GET` | `/sync-status?id=` | Current in-memory sync or batch-plan operation state. |

For full streams, `/file` and `/download` return `200` with
`Content-Length` and `Accept-Ranges: bytes`. Valid ranges return `206` with
`Content-Range`; invalid ranges return `416` with `Content-Range: bytes */size`.
Remote ranges use `rclone cat --offset N --count M -- remote:path`.

## Browse listing

`GET /browse/endpoints/listing` accepts:

| Parameter | Values | Meaning |
| --- | --- | --- |
| `path` | remote-relative path | Folder to list. |
| `path_schema` | `1` or `2` | Path interpretation; generated clients use `2`. |
| `sort` | `name`, `type`, `status`, `size`, `date` | Sort key for the snapshot. |
| `dir` | `asc`, `desc` | Sort direction. |
| `refresh` | `1` | Bypass direct listing caches and start fresh metadata work. |

The response contains `page`, `breadcrumbs`, `rows`, `pending_metadata_paths`,
`current_folder_info`, `sort`, `listing`, and `timings_ms`. Row objects include
remote/local presence, type, display values, status, copy-path information,
preview/download links, and permitted sync directions. The endpoint returns the
direct children only; recursive folder totals and statuses arrive through
`/folder-info`.

`GET /browse/endpoints/search` is the recursive cached search endpoint. It
requires recursive mode (`recursive=1`) and accepts `path`, `path_schema`, and
`query`. The UI
uses session mode for incremental results:

- Start: `?path=&query=&recursive=1&session=1&limit=100`.
- Poll: add `session_id=`.
- Cancel: add `session_id=&cancel=1`.
- `limit` is bounded to 1–5000.

Search results are cache-backed and can be partial while folder metadata is
missing. `status.complete` is true only when that scan finished and the folder
snapshot has no missing listings. `search_scan_complete` means the one-shot
pass finished; it does not by itself mean every descendant listing was present.
See [Browse UI](browse-ui.md) for client filtering and search behavior.

`GET /browse/endpoints/backends` returns safe public backend registry metadata
(`default_backend`, `local_backend`, `playlist_sync_backend`, and per-backend
`id`, `type`, `label`, `short_label`, `is_local`, `is_default`, `capabilities`)
without exposing filesystem paths, `RCloneConfig`, or raw rclone targets.

`GET /file`, `HEAD /file`, `/download`, and `/preview` accept optional
`backend=<id>`, `strict=1`, `pinned_backend=<id>`, and `pinned_version=<ver>`
alongside legacy `source=remote|local`. Unknown or malformed backend IDs return
`400`. Non-strict cloud reads prefer the requested backend and fall back only to
the configured local backend (never another cloud), preserving exact-first local
sibling reservation on both direct fallbacks and local fallback pins
(`backend=<cloud>&pinned_backend=local`). Requests with `strict=1`,
`backend=<cloud>&source=remote`, or `pinned_version=<ver>` never fall back;
conflicting `source` + `backend`/`pinned_backend` combinations return `400`,
and legacy `source=local` without a configured local root fails closed (`400`).

Pinned remote reads (`pinned_version=<ver>`) revalidate the leaf parent
directory live (`bypass_cache=True`, `publish_cache=True` via the
generation-guarded cache-publish path; ancestor segments use `ListingCache`
unless missing) so external remote metadata/ID/size/mtime changes reject version
drift with `409` before opening `rclone cat`, even while `ListingCache` is warm,
and refresh the cached leaf listing so subsequent unpinned `HEAD`/probe
re-resolution immediately sees the new version. Pinned HLS sessions carry their
resolved `backend`, `pinned_backend`, and `pinned_version` into session state,
probe cache scope, burn-in extraction URLs, and FFmpeg's internal `/file` input
URL; after live revalidation at session creation, FFmpeg's tagged internal
range reads validate `expected_pinned_version` through the tagged fast path
(returning `409` on mismatch and avoiding per-range `lsjson`). Honest
limitations: this reduces but cannot eliminate provider TOCTOU between the live
`lsjson` check and `rclone cat`, and cannot detect silent in-place overwrites
where a provider keeps the exact same size, `ModTime`, and `ID` without
exposing a content hash in `lsjson`.

Responses include `X-Requested-Backend`, `X-Resolved-Backend`,
`X-Source-Version`, and `X-Source-Fallback: 1` when local fallback was used.
`/preview` embeds the resolved backend/pin identity into its rendered HTML
attributes and generated download/media/poster URLs.

The backend registry governs all routes. In Phase 2/3, `GET /`, `HEAD /`,
`GET /browse/endpoints/listing`, `GET /folder-info`, and `POST /refresh-cache`
accept optional `backend=<id>` for any registered readable backend (including
`local`, `dropbox`, `gdrive`, and additional configured instances). When
`client_render` is enabled, `GET /` and `HEAD /` render the client-render shell
directly for the resolved backend with zero rclone I/O. `GET /browse/endpoints/listing`
also supports `active_only=1` (filtering to confirmed presence on the selected
backend, never local fallback) and returns `selection` metadata (`active_backend`,
`default_backend`, `local_backend`, `active_only`, `comparison_policy: "name_type_size"`,
`content_identity: false`, `backends`, `backend_states`, `pending_comparison_backends`),
route-bearing links preserving `backend`/`active_only`, and per-row `replicas`,
`comparison`, `metadata_source`, `readable_in_active_view`, `read_source`, and
`type_conflict`. Inactive-cloud-only rows have no ordinary read/download/preview
links, and legacy thumbnail links are suppressed for inactive-cloud-only rows and
non-default backends. `GET /folder-info` returns per-backend `replicas` and
recursive `comparison` progress/equality groups (including `direct_pending_backends`
so the client reconciles late inactive rows in place without polling forever on
failed/offline/missing backends, and requiring complete evidence before assigning
recursive equality groups). Unknown, malformed, or repeated `backend` parameters
fail with `400` before any I/O. Passing a non-default `backend=<id>` to Phase 4/5
routes (`/browse/endpoints/search`, `/thumbnail`, `/sync`, `/sync-batch-plan`,
`/photo-map/endpoints/cache`, `/video/endpoints/*`, `/music/endpoints/*`) still
fails explicitly with `501` rather than silently targeting the default backend.
When `DefaultBackend` is `local`, `GET /`, `HEAD /`, `/browse/endpoints/listing`,
`/folder-info`, `/refresh-cache`, `/file`, `/download`, `/preview`,
`/browse/endpoints/backends`, and utility routes remain available with zero
rclone I/O, while Phase 4/5 remote-backed routes and explicit legacy `source=remote`
file reads fail explicitly with `501` and zero rclone I/O. Legacy `source=local`
reads use local-only resolution with zero rclone I/O whenever the default backend
is local or unreadable. Backend capabilities (`Readable` and `Writable`) are
enforced with `403` across both explicit-backend and legacy default GET/HEAD/POST
routes before any rclone or local I/O; unreadable non-active backends in merged
comparisons are reported as `unsupported` with zero I/O.

`GET /file`, `HEAD /file`, and `/download` validate the remote file from a
fresh direct listing of its parent. A listing-cache hit is reused. The file
size comes from that unique sibling row. `rclone stat` runs only when the row
has no `Size`. Duplicate sibling names are 409. A ranged read still uses
`rclone cat --offset` and `--count`.

## Background polling

`GET /folder-info` accepts repeated `paths=` values, an optional `current=`
path, and one shared `path_schema=` value. It returns a `results` map. A result may be `calculating`, `partial`, or
`complete`, with display/sort values for size, count, date, diff status, and
direct file statuses. The handler queues missing work without blocking for the
recursive computation.

`GET /music/endpoints/library?path=` and `GET /video/endpoints/library?path=`
accept the shared `path_schema` path version and return recursive media-library
payloads built from folder-cache records. Both
can be partial and are intended to be polled by their clients. Music also has
`GET /music/endpoints/status`, which reports its supported extensions and
endpoint root.

## Sync and cache-control routes

| Method | Path | Body/parameters | Result |
| --- | --- | --- | --- |
| `POST` | `/local-file` | Query `path`, `path_schema`, and `enable_write_dropbox=1`. The body is raw bytes, up to 8 MiB, with `Content-Length`. | `200` after an atomic replace under the local Dropbox folder. This does not call rclone. |
| `POST` | `/sync` | Legacy `direction=local_to_dropbox\|dropbox_to_local` or generalized `source_backend=<id>` + repeatable `dest_backend=<id>` (`dest_backends=<csv>`), `path`, `path_schema=2`, `kind=file`, per-destination write gates, optional bound `confirm_token`. | `202` with operation `id` (or `409` JSON with `code="overwrite_confirmation_required"`, `confirm_token`, and `plan`). |
| `POST` | `/sync-batch-plan` | Legacy `action` or generalized `action=copy_all`, `source_backend`, `dest_backend(s)`, `path`, `path_schema=2`, `recursive=0\|1`, optional `kind=folder\|file`, and per-destination write gates. | `202` with plan-operation `id`; poll `/sync-status`. |
| `POST` | `/sync-batch` | Same selection plus confirmed one-use `plan_token`. | `202` with operation `id` and `total`. |
| `POST` | `/sync-cancel` | Form `id=<op_id>`. | `200` JSON `{"id": ..., "cancelled": true\|false}`. |
| `POST` | `/local-only-delete-bat` | `path`, `path_schema`, optional `recursive=1`, and `enable_to_local=1` | Downloads a UTF-8-BOM `.bat`; the server does not execute it. |
| `POST` | `/refresh-cache` | `path`, `path_schema`, optional `recursive=1` | `202` with invalidated paths; the client reloads the listing. |
| `POST` | `/client-log` | Form fields including `subsystem`, `level`, `message`, and JSON `details` | `200` with whether the event was accepted. |

`POST /local-file` is a general local write, not a playlist endpoint and not
a Dropbox upload. `path` goes through `clean_rel_path` and `safe_join_local`.
A missing write gate is 403. A missing local folder, a missing
`Content-Length`, or a parent segment is 400. A body larger than 8 MiB is
413. The bytes are written to a temporary file in the destination directory
and then moved into place. A failed replace leaves the previous file in
place. A localhost caller who can send `enable_write_dropbox=1` can
overwrite any file under the local Dropbox folder.

Sync writes are gated in both the UI and handler. `local_to_dropbox` requires
`enable_write_dropbox=1`; `dropbox_to_local` requires `enable_to_local=1`.
Duplicate exact remote sibling names are displayed as ambiguous and return 409
for stat, stream, thumbnail, and sync requests before bytes are read or written.
`GET /file` reports 404 only when the remote file's absence is established.
A failed rclone stat that falls back to a local-only or stale listing stays
a remote error instead of becoming 404.
Batch planning builds an immutable, evidence-bound snapshot under a one-use
expiring `plan_token`, and `/sync-batch` live-revalidates affected remote and
local state (without polluting read caches) before enqueueing operations,
rejecting stale, ambiguous, or materially changed plans for replanning.

## Photo Map cache

| Method | Path | Body/parameters |
| --- | --- | --- |
| `GET` | `/photo-map/endpoints/cache?path=&path_schema=2` | Reads validated records for one relative folder. |
| `POST` | `/photo-map/endpoints/cache` | JSON `{ "path": "...", "path_schema": 2, "entries": [...] }`; batches are bounded and entries must be direct children of the folder. |

This cache is browser-owned metadata persistence, not a Dropbox upload. See
[Photo Map](photo-map.md).

## Video endpoints

Video routes are documented in [Video Player Architecture](video-player.md),
including probe, subtitle, session, progress, stop, HLS file, and cache-clear
contracts. The durable `/preview` page uses the same preview surface as Photo
Map and starts a video HLS session only when playback is requested.

## Static assets

`GET`/`HEAD /assets/...` serves only files under the constrained asset tree. The
Material Icon Theme and Leaflet/marker-cluster assets are vendored. Static
assets use one-hour public cache headers by default or no-store headers when
`CacheStaticAssets` is false.

## Phase 5A multi-backend media and search routes

The following routes now accept optional `backend=<id>` (including `local`, `dropbox`, `gdrive`, and any configured readable backend) and `path_schema=2`, resolving through the single read resolver (`read_resolver.py`) with active-then-unambiguous-Local fallback and strict capability/path checks (`400` unknown/conflicting backend, `403` unreadable backend, `409` pinned version drift):

- `GET /browse/endpoints/search` (`backend`, `active_only`; search sessions bind to their starting backend and reject cross-backend poll/cancel with `409`).
- `GET` / `HEAD /thumbnail` and `GET` / `HEAD /video/endpoints/thumbnail` (`backend`, `pinned_backend`, `pinned_version`, `strict`).
- `GET /music/endpoints/library` and `GET /video/endpoints/library` (`backend`, `active_only`).
- `GET /video/endpoints/probe`, `GET /video/endpoints/subtitles`, `GET /video/endpoints/subtitles/all`, `GET /video/endpoints/subtitles/window`, and `POST /video/endpoints/session` (`backend`, `pinned_backend`, `pinned_version`, `strict`).
- `GET` / `POST /photo-map/endpoints/cache` (`backend` query param on GET, JSON `backend` field on POST; isolated per backend namespace).
- Never combine `source=remote|local` with a conflicting `backend` or `pinned_backend` (`400`); legacy `source=remote` without `backend` under `DefaultBackend="local"` continues returning `501`.

## Phase 5B & Phase 6 additions

- `GET/HEAD /file`: emits `X-Content-Identity: <content_id>` when the resolved backend/version has a verified strong content identity (matching typed hash or verified copy provenance); omitted when identity is unknown.
- `POST /local-file`: accepts `enable_write_dropbox=1` (legacy), `enable_to_local=1`, `enable_write_local=1`, or `enable_write_<backend_id>=1` for any configured writable backend; enforces `local_root` path confinement, `Content-Length` <= 8 MiB, atomic replace, and invalidates `artifact_identity` for the written path.
- `POST /sync` (generalized single-file): accepts optional `force_overwrite=1` (still enforcing destination write gates, HTTP `409 overwrite_confirmation_required` with a bound one-time `confirm_token`, and per-attempt identity guards) so explicit same-size overwrites (such as reordered playlists) are not skipped.
- `GET/POST /photo-map/endpoints/cache`: resolves verified `content_id`s server-side for both local and remote backends to share validated GPS/capture metadata via `Cache/PhotoMap/by_content/`.
